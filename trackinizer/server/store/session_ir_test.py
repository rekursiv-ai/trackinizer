"""Storing and reading a captured session as IR records.

Every test runs against real Postgres, because the properties under test are
the database's: the derived ``idx`` making a re-append idempotent, ciphertext
landing in its own table, and the generated tsvector never seeing it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast
from uuid import UUID, uuid4

import asyncio
import re

from asyncpg import CheckViolationError, ForeignKeyViolationError
from treekle import from_plain, immutable, json_loads

import pytest

from trackinizer.conftest import (
    BEGIN,
    COMMIT,
    ROLLBACK,
    ExchangeEngine,
    Says,
    executed_sql,
    make_store,
    set_field_row,
)
from trackinizer.lib import zstd_compat
from trackinizer.sagent.journal.types import (
    AgentMessage,
    AssistantMessage,
    BackgroundTaskResult,
    BashResult,
    SessionContext,
    SessionRecord,
    SystemMessage,
    Thinking,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from trackinizer.server.auth import create_api_key, process_key_name
from trackinizer.server.store import session_ir
from trackinizer.server.store.session_bodies import STUB_PAYLOAD
from trackinizer.server.store.session_ir import (
    AppendedPart,
    PartFile,
    SlashCommandRow,
    StalePartError,
)
from trackinizer.types.errors import ConflictError, NotFoundError
from trackinizer.types.session_records import SessionRecordRow


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from treekle import PlainTree

    from trackinizer.lib.postgres import Conn
    from trackinizer.server.store.core import Store
    from trackinizer.wire.wire_session_ir import HistoryOf


_CIPHERTEXT = "gAAAAABqPBiCY9-vjMraAiiOTNS8xKmaodTJ4D2l6XR2pMszVFyz"


@pytest.fixture
def store(integ_store: Store) -> Store:
    """Return the store on the shared Postgres database, freshly bootstrapped."""
    return integ_store


async def _session(store: Store) -> UUID:
    """Return an AgentSession row the records can hang off."""
    session_id = uuid4()
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "agentsession_audience) "
            "VALUES ($1, 'AgentSession', nextval('seq_agentsession'), 'active', "
            "'tester@example.com', 'ir test', 'open')",
            session_id,
        )
    return session_id


def _rows(
    session_id: UUID,
    records: Sequence[SessionRecord],
    *,
    part: int = 0,
) -> list[SessionRecordRow]:
    """Rows for ``records``, numbered by their stream position."""
    return [
        SessionRecordRow.of(session_id=session_id, part=part, idx=idx, record=record)
        for idx, record in enumerate(records)
    ]


# Records are readable only up to their manifest's ``records`` (the live prefix bound),
# and production never writes one without the other -- the append body rejects records
# that name no file, and the route upserts the manifest first. A fixture that stored
# records alone would exercise a state the wire cannot produce, and read back nothing.
async def _bounded(
    store: Store,
    session_id: UUID,
    records: Sequence[SessionRecord],
    *,
    part: int = 0,
    name: str = "s.jsonl",
) -> list[SessionRecordRow]:
    """Rows for ``records``, with the manifest that bounds their part."""
    _ = await store.upsert_session_manifest(
        session_id,
        name=name,
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=len(records),
    )
    return _rows(session_id, records, part=part)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_appended_records_read_back_in_order(store: Store) -> None:
    """Records return in ``idx`` order, which is stream order."""
    session_id = await _session(store)
    records: list[SessionRecord] = [
        UserMessage(content="first"),
        ToolCall(call_id="c1", name="Read", arguments={"path": "x"}),
        UserMessage(content="third"),
    ]

    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, records),
    )
    read = await store.read_session_records(session_id, part=0)

    assert [row.record() for row in read] == records


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_recent_turns_cross_parts_and_ignore_tool_bursts(store: Store) -> None:
    """The latest messages remain visible after hundreds of tool records."""
    session_id = await _session(store)
    first = [UserMessage(content="earlier direction")]
    second: list[SessionRecord] = [
        UserMessage(content="latest question"),
        *[
            ToolCall(call_id=f"c{index}", name="Read", arguments={"path": "x"})
            for index in range(350)
        ],
        UserMessage(content="trailing question"),
    ]
    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, first, name="first.jsonl"),
    )
    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, second, part=1, name="second.jsonl"),
    )

    turns = await store.read_recent_session_turns(session_id, limit=20)

    assert [(turn.part, turn.idx, turn.kind, turn.content) for turn in turns] == [
        (0, 0, "UserMessage", "earlier direction"),
        (1, 0, "UserMessage", "latest question"),
        (1, 351, "UserMessage", "trailing question"),
    ]
    _ = await store.upsert_session_manifest(
        session_id,
        name="second.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=1,
    )
    live = await store.read_recent_session_turns(session_id, limit=20)
    assert [turn.content for turn in live] == ["earlier direction", "latest question"]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_history_of_lines_pages_back_across_parts(store: Store) -> None:
    """Each page holds the newest lines before its cursor, the newest part's first."""
    session_id = await _session(store)
    first: list[SessionRecord] = [
        UserMessage(content="a"),
        ToolCall(call_id="c0", name="Read", arguments={"path": "x"}),
        AssistantMessage(content="b"),
    ]
    second: list[SessionRecord] = [
        AgentMessage(sender="ada@example.com", content="c"),
        *[
            ToolCall(call_id=f"c{index}", name="Read", arguments={"path": "x"})
            for index in range(1, 4)
        ],
        UserMessage(content="d"),
        # Past the part's bound below: a rewrite left it, and no read serves it.
        UserMessage(content="stale"),
    ]
    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, first, name="first.jsonl"),
    )
    rows = await _bounded(store, session_id, second, part=1, name="second.jsonl")
    await store.append_session_records(session_id, rows)
    _ = await store.upsert_session_manifest(
        session_id,
        name="second.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="sagent",
        records=len(second) - 1,
    )

    newest = await store.read_session_history(session_id, of="lines", limit=2)
    older = await store.read_session_history(
        session_id,
        of="lines",
        before=newest.before,
        limit=2,
    )
    oldest = await store.read_session_history(
        session_id,
        of="lines",
        before=older.before,
        limit=2,
    )

    assert [(row.part, row.idx) for row in newest.rows] == [(1, 0), (1, 4)]
    assert newest.before == (1, 0)
    assert [(row.part, row.idx) for row in older.rows] == [(0, 0), (0, 2)]
    assert [row.record() for row in older.rows] == [first[0], first[2]]
    assert older.before == (0, 0)
    assert (oldest.rows, oldest.before) == ((), None)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_history_of_tasks_holds_each_task_with_its_call_and_end(
    store: Store,
) -> None:
    """A page holds each task's call, its stub, its waits and what ended it, in order.

    The tasks are the calls a stub answered, newest first; a wait's own stub is no
    task. A task ends at its result, under its own id, under ``<id>:detached`` or
    under a wait for it; the walk stops there, so a record of its id after that is
    not read.
    """
    session_id = await _session(store)
    records: list[SessionRecord] = [
        ToolCall(call_id="t1", name="Bash", arguments={"background": True}),
        ToolMessage(call_id="t1", state="pending"),
        ToolCall(
            call_id="f1",
            name="BackgroundTask",
            arguments={"operation": "foreground", "id": "t1"},
        ),
        ToolMessage(call_id="f1", state="pending"),
        UserMessage(content="meanwhile"),
        ToolCall(
            call_id="t1:detached",
            name="BackgroundTask",
            arguments={"operation": "foreground", "id": "t1"},
        ),
        ToolMessage(
            call_id="t1:detached",
            state="done",
            result=BashResult(exit_code=0),
        ),
        ToolCall(call_id="t2", name="Bash", arguments={"background": True}),
        ToolMessage(call_id="t2", state="pending"),
        ToolCall(call_id="x", name="Bash", arguments={"command": "ls"}),
        ToolMessage(call_id="x", state="done", result=BashResult(exit_code=0)),
        ToolMessage(call_id="t2", state="done", result=BashResult(exit_code=0)),
        ToolMessage(call_id="t2", state="done", result=BashResult(exit_code=1)),
        ToolCall(call_id="t3", name="Read", arguments={"file_path": "/a"}),
        ToolMessage(call_id="t3", state="pending"),
    ]
    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, records),
    )

    whole = await store.read_session_history(session_id, of="tasks", limit=30)
    newest = await store.read_session_history(session_id, of="tasks", limit=2)
    older = await store.read_session_history(
        session_id,
        of="tasks",
        before=newest.before,
        limit=2,
    )

    assert [row.idx for row in whole.rows] == [0, 1, 2, 3, 5, 6, 7, 8, 11, 13, 14]
    assert whole.before is None
    assert [row.idx for row in newest.rows] == [7, 8, 11, 13, 14]
    assert newest.before == (0, 8)
    assert [row.idx for row in older.rows] == [0, 1, 2, 3, 5, 6]
    assert [row.record() for row in older.rows] == [
        records[idx] for idx in (0, 1, 2, 3, 5, 6)
    ]
    assert older.before is None


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_history_of_tasks_follows_each_task_by_its_own_records(
    store: Store,
) -> None:
    """Each task is its own call's, once, and its walk takes only its own records.

    Two calls in one reply: each stub's call is the one of its id. A stub stored
    under the former kind ``ToolResult`` is a task. A call that woke is one task,
    at its first stub. An old journal's wake note, which says no state, ends
    nothing. A ``BackgroundTask`` call is a wait only as a ``foreground`` of this
    job, and a wait's answer from ``BackgroundTask`` itself ends nothing. The walk
    stops at the part's bound.
    """
    session_id = await _session(store)
    bash = {"background": True}
    records: list[SessionRecord] = [
        ToolCall(call_id="a", name="Bash", arguments=bash),
        ToolCall(call_id="b", name="Bash", arguments=bash),
        ToolMessage(call_id="a", state="pending"),
        ToolMessage(call_id="b", state="pending"),
        ToolMessage(call_id="a", state="pending", stdout=("still going",)),
        SystemMessage(subtype="wake", call_id="b", content="b woke"),
        ToolCall(
            call_id="w1",
            name="BackgroundTask",
            arguments={"operation": "list", "id": "b"},
        ),
        ToolMessage(call_id="w1", state="done", result=BackgroundTaskResult()),
        ToolCall(
            call_id="w2",
            name="BackgroundTask",
            arguments={"operation": "foreground", "id": "other"},
        ),
        ToolMessage(call_id="w2", state="done", result=BashResult(exit_code=0)),
        ToolCall(
            call_id="f",
            name="BackgroundTask",
            arguments={"operation": "foreground", "id": "b"},
        ),
        ToolMessage(call_id="f", state="done", result=BackgroundTaskResult()),
        ToolMessage(call_id="b", state="done", result=BashResult(exit_code=0)),
        ToolMessage(call_id="a", state="done", result=BashResult(exit_code=0)),
        ToolMessage(call_id="a", state="done", result=BashResult(exit_code=1)),
        ToolCall(call_id="c", name="Bash", arguments=bash),
        ToolMessage(call_id="c", state="pending"),
        # Past the part's bound below: no read serves it.
        ToolMessage(call_id="c", state="done", result=BashResult(exit_code=0)),
    ]
    rows = await _bounded(store, session_id, records)
    rows[3] = replace(rows[3], kind="ToolResult")
    await store.append_session_records(session_id, rows)
    _ = await store.upsert_session_manifest(
        session_id,
        name="s.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="sagent",
        records=len(records) - 1,
    )

    whole = await store.read_session_history(session_id, of="tasks", limit=30)
    newest = await store.read_session_history(session_id, of="tasks", limit=2)
    older = await store.read_session_history(
        session_id,
        of="tasks",
        before=newest.before,
        limit=2,
    )

    assert [row.idx for row in whole.rows] == [0, 1, 2, 3, 4, 5, 10, 11, 12, 13, 15, 16]
    assert whole.rows[3].kind == "ToolResult"
    assert newest.before == (0, 3)
    assert [row.idx for row in older.rows] == [0, 2, 4, 13]
    assert older.before is None


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_history_holds_no_turn_backfilled_from_the_event_log(
    store: Store,
) -> None:
    """Part -1, turns backfilled from the retired event log, is no part a chat holds."""
    session_id = await _session(store)
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_manifests "
            "(session_id, part, name, metadata, ir_id, format, records) "
            "VALUES ($1, -1, 'legacy', '{}'::json, $1, '', 1)",
            session_id,
        )
    await store.append_session_records(
        session_id,
        [
            *_rows(session_id, [UserMessage(content="backfilled")], part=-1),
            *await _bounded(store, session_id, [UserMessage(content="said")]),
        ],
    )

    history = await store.read_session_history(session_id, of="lines", limit=5)

    assert [(row.part, row.idx) for row in history.rows] == [(0, 0)]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_part_longer_than_one_page_needs_paging(store: Store) -> None:
    """One store read is ONE page; a whole part is the caller's loop.

    ``MAX_LIST_LIMIT`` (1000) is the ceiling the route enforces, and a real
    transcript exceeds it. ``Client.read_session_records`` pages until an
    empty page for exactly this reason: a replay handed a truncated part
    writes a file the provider rejects, or worse, accepts as a shorter
    conversation than the one that happened.

    Pinned so the bound stays visible: a future default that silently
    returned everything would make the client's loop look redundant, and
    deleting it would reintroduce the truncation.
    """
    session_id = await _session(store)
    total = 1200
    records = [UserMessage(content=f"r{i}") for i in range(total)]
    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, records),
    )

    page = await store.read_session_records(session_id, part=0, limit=1000)
    rest = await store.read_session_records(
        session_id,
        part=0,
        after_idx=page[-1].idx,
        limit=1000,
    )

    assert len(page) == 1000
    assert [row.idx for row in rest] == list(range(1000, total))


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_shrunk_part_reads_only_its_live_prefix(store: Store) -> None:
    """A file that shrank leaves its tail INERT, not readable.

    ``session_manifests.records`` is the live prefix bound, and a compaction
    is what produces one: claude rewrote the transcript shorter, while the old
    rows past its new length stay on disk. Nothing deletes them, so the bound is
    the only thing separating the current file from the one it replaced.

    A reader that ignores it returns a transcript that never existed: the new
    prefix followed by the old suffix. ``resume`` rebuilds the native file
    from exactly these rows, so the stale tail would be handed back to the
    CLI as conversation.
    """
    session_id = await _session(store)
    part = await store.upsert_session_manifest(
        session_id,
        name="s.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=5,
    )
    await store.append_session_records(
        session_id,
        _rows(session_id, [UserMessage(content=f"before-{i}") for i in range(5)]),
    )

    # The compaction: rewritten shorter, so the manifest bounds it at 2.
    _ = await store.upsert_session_manifest(
        session_id,
        name="s.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=2,
    )

    read = await store.read_session_records(session_id, part=part)

    assert [row.text for row in read] == ["before-0", "before-1"]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_part_with_no_manifest_reads_nothing(store: Store) -> None:
    """No manifest is a bound of zero, not an unbounded read.

    The manifest is upserted BEFORE its records precisely so a part always
    has one; rows without it are a torn write, and serving them would expose
    exactly the half-written state the ordering exists to prevent.
    """
    session_id = await _session(store)
    await store.append_session_records(
        session_id,
        _rows(session_id, [UserMessage(content="orphan")]),
    )

    assert not await store.read_session_records(session_id, part=0)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_an_ended_session_refuses_new_records(store: Store) -> None:
    """A closed session takes no more capture (#465's zombie guard).

    ``ended`` is what ``resolve_live_sessions`` reads to decide a session is
    gone. A record accepted afterwards lands in a transcript nothing is
    watching and, worse, silently reopens the question of whether the session
    is live: the row says ended, the records say otherwise. The retired
    per-turn append enforced this under a row lock; the record append must
    too, or the guard was lost in the migration rather than retired.

    Under a row lock rather than a plain read, so a concurrent ``end`` cannot
    slip between the check and the insert.
    """
    session_id = await _session(store)
    async with store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE inquiries SET agentsession_ended = now(), status = 'complete' "
            "WHERE id = $1",
            session_id,
        )

    with pytest.raises(ConflictError, match="has ended"):
        _ = await store.append_session_records(
            session_id,
            _rows(session_id, [UserMessage(content="zombie")]),
        )

    assert not await store.read_session_records(session_id, part=0)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_missing_session_is_not_found(store: Store) -> None:
    """A purged session is a 404, never a leaked constraint name."""
    with pytest.raises(NotFoundError):
        _ = await store.append_session_records(
            uuid4(),
            _rows(uuid4(), [UserMessage(content="orphan")]),
        )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_re_appending_the_same_records_writes_nothing(store: Store) -> None:
    """A re-fed file is idempotent, because ``idx`` is derived.

    The runner re-reads a claude session file whenever the CLI compacts it, so
    the same records arrive twice. A counter-assigned key would append a second
    copy of every retained record; a derived one lands each back on the key it
    already holds.
    """
    session_id = await _session(store)
    rows = await _bounded(
        store,
        session_id,
        [UserMessage(content="a"), UserMessage(content="b")],
    )

    first = await store.append_session_records(session_id, rows)
    second = await store.append_session_records(session_id, rows)

    assert first == (2, 0)
    assert second == (0, 2)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_parts_stay_separate(store: Store) -> None:
    """Two files are two parts; ``idx`` restarts within each."""
    session_id = await _session(store)
    # Two FILES, so two manifests: the server resolves a part from the
    # basename, and one name can only ever resolve to one part.
    await store.append_session_records(
        session_id,
        await _bounded(
            store,
            session_id,
            [UserMessage(content="p0")],
            part=0,
            name="a.jsonl",
        ),
    )
    await store.append_session_records(
        session_id,
        await _bounded(
            store,
            session_id,
            [UserMessage(content="p1")],
            part=1,
            name="b.jsonl",
        ),
    )

    first = await store.read_session_records(session_id, part=0)
    second = await store.read_session_records(session_id, part=1)

    assert [row.record() for row in first] == [UserMessage(content="p0")]
    assert [row.record() for row in second] == [UserMessage(content="p1")]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_ciphertext_lands_in_its_own_table(store: Store) -> None:
    """``Thinking.encrypted`` is stored apart and spliced back on read."""
    session_id = await _session(store)
    record = Thinking(content="visible", encrypted=_CIPHERTEXT)

    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, [record]),
    )
    read = await store.read_session_records(session_id, part=0)

    assert read[0].record() == Thinking(content="visible", encrypted="")
    assert read[0].ciphertext == _CIPHERTEXT


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_dropping_ciphertext_leaves_the_record_searchable(store: Store) -> None:
    """The retention lever: DELETE the bytes, keep the record.

    This is why ciphertext is a separate table at all. After the delete the
    plaintext still matches a search and the record still reads -- only the
    encrypted half is gone.
    """
    session_id = await _session(store)
    await store.append_session_records(
        session_id,
        await _bounded(
            store,
            session_id,
            [Thinking(content="findable", encrypted=_CIPHERTEXT)],
        ),
    )

    async with store.engine.acquire() as conn:
        await conn.execute(
            "DELETE FROM session_ciphertext WHERE session_id = $1",
            session_id,
        )
    read = await store.read_session_records(session_id, part=0)

    assert read[0].ciphertext is None
    assert "findable" in read[0].text


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_search_never_indexes_ciphertext(store: Store) -> None:
    """The generated tsvector holds plaintext and not the encrypted bytes.

    Asserted against the COLUMN, not the projection: the projection is unit
    tested, but this is the property that would leak if the column were ever
    generated from a different expression.
    """
    session_id = await _session(store)
    await store.append_session_records(
        session_id,
        await _bounded(
            store,
            session_id,
            [Thinking(content="plaintext", encrypted=_CIPHERTEXT)],
        ),
    )

    async with store.engine.acquire() as conn:
        vector = await conn.fetchval(
            "SELECT search::text FROM session_records WHERE session_id = $1",
            session_id,
        )

    assert isinstance(vector, str)
    assert "plaintext" in vector
    assert _CIPHERTEXT.lower() not in vector.lower()


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_manifest_upserts_per_batch(store: Store) -> None:
    """The manifest is re-written as the file grows, not once at the end.

    ``metadata`` is only correct for the prefix consumed -- claude's escaped
    lines keep arriving -- so every batch re-upserts it.
    """
    session_id = await _session(store)
    await store.upsert_session_manifest(
        session_id,
        name="a.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=1,
    )

    part = await store.upsert_session_manifest(
        session_id,
        name="a.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=9,
    )
    manifests = await store.read_session_manifests(session_id)

    assert part == 0
    assert [(m.name, m.records) for m in manifests] == [("a.jsonl", 9)]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_second_file_gets_the_next_part(store: Store) -> None:
    """``part`` is assigned server-side from the file's basename.

    The client never sends one: it names the file, and the server resolves it,
    so a restarted or resumed client cannot invent a conflicting number.
    """
    session_id = await _session(store)
    first = await store.upsert_session_manifest(
        session_id,
        name="a.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=1,
    )

    second = await store.upsert_session_manifest(
        session_id,
        name="b.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=1,
    )

    assert (first, second) == (0, 1)


@pytest.mark.db_postgres
@pytest.mark.asyncio(loop_scope="session")
async def test_concurrent_new_files_keep_distinct_parts(store: Store) -> None:
    session_id = await _session(store)
    tasks: list[asyncio.Task[int]] = []
    async with store.engine.acquire() as conn:
        await conn.execute("BEGIN")
        try:
            # Before the fix both allocators read zero, then their INSERTs wait on
            # this row's FK lock. Allocation itself must wait on the session instead.
            _ = await conn.fetchval(
                "SELECT id FROM inquiries WHERE id = $1 FOR UPDATE",
                session_id,
            )
            tasks = [
                asyncio.create_task(
                    _upsert(store, session_id, name=name, key=None, records=records),
                )
                for name, records in (("first.jsonl", 2), ("second.jsonl", 3))
            ]
            async with asyncio.timeout(5):
                while True:
                    await conn.execute("SELECT pg_stat_clear_snapshot()")
                    blocked = await conn.fetchval(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()",
                    )
                    assert isinstance(blocked, int)
                    if blocked == 2:
                        break
                    # Lock waits live in Postgres; only pg_stat_activity and pg_locks report them.
                    await asyncio.sleep(0.001)  # house-ignore[sleep] -- No lock event.
        finally:
            await conn.execute("COMMIT")
            parts = await asyncio.gather(*tasks)
    assert len(set(parts)) == 2
    manifests = await store.read_session_manifests(session_id)
    assert {m.name: m.records for m in manifests} == {
        "first.jsonl": 2,
        "second.jsonl": 3,
    }


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_purging_the_session_cascades_every_table(store: Store) -> None:
    """All four tables hang off ``inquiries`` and go with it."""
    session_id = await _session(store)
    await store.append_session_records(
        session_id,
        _rows(session_id, [Thinking(content="x", encrypted=_CIPHERTEXT)]),
    )
    await store.upsert_session_manifest(
        session_id,
        name="a.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=1,
    )

    async with store.engine.acquire() as conn:
        await conn.execute("DELETE FROM inquiries WHERE id = $1", session_id)
        counts = await conn.fetchrow(
            "SELECT (SELECT count(*) FROM session_records WHERE session_id = $1) "
            "AS records, "
            "(SELECT count(*) FROM session_manifests WHERE session_id = $1) "
            "AS manifests, "
            "(SELECT count(*) FROM session_ciphertext WHERE session_id = $1) "
            "AS ciphertext",
            session_id,
        )

    assert counts is not None
    assert [counts["records"], counts["manifests"], counts["ciphertext"]] == [0, 0, 0]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_context_naming_itself_is_accepted(store: Store) -> None:
    """A claude ``SessionContext`` sits at its own ``idx`` and names it."""
    session_id = await _session(store)
    record = SessionContext(context_id=0, model="opus")

    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, [record]),
    )
    read = await store.read_session_records(session_id, part=0)

    assert read[0].context_id == 0


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_killed_run_leaves_a_valid_prefix(store: Store) -> None:
    """A run that died mid-file stores what it got, readable as a prefix.

    Capture is incremental, so the alternative to a partial transcript is no
    transcript: nothing about the schema requires a session to be complete,
    and the manifest's ``records`` bounds readers at the prefix that exists.
    """
    session_id = await _session(store)
    # The manifest FIRST, as the route writes it: it assigns the part the
    # records are keyed by and bounds every reader.
    part = await store.upsert_session_manifest(
        session_id,
        name="killed.jsonl",
        metadata=immutable({}),
        ir_id=uuid4(),
        format="claude",
        records=2,
    )
    await store.append_session_records(
        session_id,
        _rows(
            session_id,
            [UserMessage(content="a"), UserMessage(content="b")],
            part=part,
        ),
    )

    read = await store.read_session_records(session_id, part=part)
    manifests = await store.read_session_manifests(session_id)

    assert [row.idx for row in read] == [0, 1]
    assert manifests[0].records == 2


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_resumed_run_resolves_to_the_existing_part(store: Store) -> None:
    """The same basename resolves to the same part, across runs.

    This is what lets a resumed run APPEND to the file it materialized rather
    than forking a second part: the client names the file and the server
    resolves the number, so a restarted client cannot invent a conflicting one.
    """
    session_id = await _session(store)
    ir_id = uuid4()
    first = await store.upsert_session_manifest(
        session_id,
        name="s.jsonl",
        metadata=immutable({}),
        ir_id=ir_id,
        format="claude",
        records=1,
    )
    # A second run of the same session: fresh client, same file.
    second = await store.upsert_session_manifest(
        session_id,
        name="s.jsonl",
        metadata=immutable({}),
        ir_id=ir_id,
        format="claude",
        records=4,
    )

    assert first == second
    manifests = await store.read_session_manifests(session_id)
    assert len(manifests) == 1, "a resumed run forked a second part"
    assert manifests[0].records == 4, "the manifest did not grow with the file"


async def _upsert(
    store: Store,
    session_id: UUID,
    *,
    name: str,
    key: UUID | None,
    records: int = 1,
    format: str = "claude",
) -> int:
    """Upsert one part's manifest as ``key`` writes it."""
    return await store.upsert_session_manifest(
        session_id,
        name=name,
        metadata=immutable({}),
        ir_id=uuid4(),
        format=format,
        records=records,
        api_key_id=key,
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_part_keeps_the_key_whose_first_write_opened_it(store: Store) -> None:
    """A later batch, by any key, grows the part and leaves its opener as it was."""
    session_id = await _session(store)
    opener, later = uuid4(), uuid4()
    _ = await _upsert(store, session_id, name="a.jsonl", key=opener)
    _ = await _upsert(store, session_id, name="a.jsonl", key=later, records=3)
    _ = await _upsert(store, session_id, name="b.jsonl", key=None)

    first = await store.read_session_manifest(session_id, name="a.jsonl")
    listed = await store.read_session_manifests(session_id)

    assert first is not None
    assert (first.part, first.records, first.opened_by_api_key_id) == (0, 3, opener)
    assert [(m.name, m.opened_by_api_key_id) for m in listed] == [
        ("a.jsonl", opener),
        ("b.jsonl", None),
    ]
    assert await store.read_session_manifest(session_id, name="c.jsonl") is None


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_sagent_part_takes_writes_only_while_it_is_the_newest(
    store: Store,
) -> None:
    """Another process continued the session in a newer part: the older one is stale.

    The newest is the highest part of any format, and a new file is always a new part.
    A part of another format is the old runner's, which this does not touch.
    """
    session_id = await _session(store)
    _ = await _upsert(store, session_id, name="old.jsonl", key=None, format="claude")
    first = await _upsert(store, session_id, name="a.jsonl", key=None, format="sagent")
    assert await _upsert(
        store,
        session_id,
        name="a.jsonl",
        key=None,
        format="sagent",
    ) == (first)
    _ = await _upsert(store, session_id, name="b.jsonl", key=None, format="claude")

    with pytest.raises(StalePartError, match="not its newest") as stale:
        _ = await _upsert(
            store,
            session_id,
            name="a.jsonl",
            key=None,
            records=9,
            format="sagent",
        )
    assert stale.value.code == "stale_part"
    old = await _upsert(store, session_id, name="old.jsonl", key=None, records=4)
    newest = await _upsert(store, session_id, name="c.jsonl", key=None, format="sagent")

    assert (old, newest) == (0, 3)
    assert [m.records for m in await store.read_session_manifests(session_id)] == [
        4,
        1,
        1,
        1,
    ]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_stale_part_stores_none_of_its_records(store: Store) -> None:
    session_id = await _session(store)
    stale = _file("a.jsonl", records=2)
    _ = await store.append_session_part(
        session_id,
        file=stale,
        rows=_rows(session_id, [UserMessage(content="a")]),
    )
    _ = await store.append_session_part(
        session_id,
        file=_file("b.jsonl"),
        rows=_rows(session_id, [UserMessage(content="b")]),
    )

    with pytest.raises(StalePartError):
        _ = await store.append_session_part(
            session_id,
            file=stale,
            rows=_rows(
                session_id,
                [UserMessage(content="a"), UserMessage(content="x")],
            ),
        )

    assert [
        row.text for row in await store.read_session_records(session_id, part=0)
    ] == ["a"]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("newest", "refused"),
    [
        ("later", True),
        ("earlier", False),
        ("later-of-another-session", False),
        ("later-persons", False),
        ("none", False),
    ],
)
async def test_a_process_opens_no_part_after_one_a_later_process_opened(
    store: Store,
    newest: str,
    refused: bool,
) -> None:
    """Stopped as it restored, it would end the agent started in its place."""
    chat, written = await _session(store), await _session(store)
    earlier = await _process_key(store, session_id=chat)
    writer = await _process_key(store, session_id=chat)
    opener = {
        "later": await _process_key(store, session_id=chat),
        "earlier": earlier,
        "later-of-another-session": await _process_key(store, session_id=uuid4()),
        "later-persons": await _process_key(store, session_id=None),
        "none": None,
    }[newest]
    if opener is not None:
        for name, key in (("first", earlier), ("newest", opener)):
            _ = await _upsert(store, written, name=name, key=key, format="sagent")
    held = len(await store.read_session_manifests(written))

    attempt = store.append_session_part(
        written,
        file=_file("a.jsonl"),
        rows=_rows(written, [UserMessage(content="a")]),
        api_key_id=writer,
    )
    if refused:
        with pytest.raises(StalePartError, match="a later process continued it"):
            _ = await attempt
    else:
        assert (await attempt).part == held

    assert len(await store.read_session_manifests(written)) == held + (not refused)


async def _process_key(store: Store, *, session_id: UUID | None) -> UUID:
    """Mint the key of a process started for ``session_id``; for none, a person's."""
    user_id = uuid4()
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, name, role, status) "
            "VALUES ($1, $2, 'n', 'writer', 'active')",
            user_id,
            f"{user_id}@x.y",
        )
        key_id, _, _, _ = await create_api_key(
            conn,
            user_id=user_id,
            name="k"
            if session_id is None
            else process_key_name(uuid4(), session_id=session_id),
            ceiling="writer",
            foreground=session_id is not None,
        )
    return key_id


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_part_and_its_records_are_stored_together_or_not_at_all(
    store: Store,
) -> None:
    """A record insert that fails leaves the part's ``records`` where it was."""
    session_id = await _session(store)
    _ = await store.append_session_part(
        session_id,
        file=_file("a.jsonl", records=1),
        rows=_rows(session_id, [UserMessage(content="a")]),
    )
    good = SessionRecordRow.of(
        session_id=session_id,
        part=0,
        idx=1,
        record=UserMessage(content="b"),
    )

    # A row naming a context after itself fails its CHECK, inside the transaction.
    with pytest.raises(CheckViolationError):
        _ = await store.append_session_part(
            session_id,
            file=_file("a.jsonl", records=2),
            rows=[replace(good, context_id=5)],
        )
    (manifest,) = await store.read_session_manifests(session_id)
    assert manifest.records == 1

    again = await store.append_session_part(
        session_id,
        file=_file("a.jsonl", records=2),
        rows=[good],
    )

    assert (again.part, len(again.written)) == (0, 1)
    assert [
        row.text for row in await store.read_session_records(session_id, part=0)
    ] == ["a", "b"]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_an_append_returns_the_key_of_each_record_it_wrote_once(
    store: Store,
) -> None:
    session_id = await _session(store)
    rows = _rows(
        session_id,
        [UserMessage(content="a\x00"), Thinking(content="t", encrypted=_CIPHERTEXT)],
        part=7,
    )

    first = await store.append_session_part(
        session_id,
        file=_file("a.jsonl", records=2),
        rows=rows,
        api_key_id=None,
    )
    second = await store.append_session_part(
        session_id,
        file=_file("a.jsonl", records=2),
        rows=rows,
    )

    assert first.part == 0
    assert first.written == tuple(
        row.idx for row in await store.read_session_records(session_id, part=0)
    )
    assert first.written == (0, 1)
    assert (len(second.written), second.skipped) == (0, 2)


def _file(name: str, *, records: int = 1) -> PartFile:
    """Return the file a sagent journal's write names."""
    return PartFile(
        name=name,
        metadata=immutable({}),
        ir_id=uuid4(),
        format="sagent",
        records=records,
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_captured_nul_is_stored_as_a_replacement_character(
    store: Store,
) -> None:
    """A NUL in a record must not fail the append.

    Postgres text cannot hold NUL. A refused batch is re-sent by the capturing
    client forever, so the append stores U+FFFD in its place.
    """
    session_id = await _session(store)
    records: list[SessionRecord] = [
        UserMessage(content="a\x00b"),
        ToolCall(call_id="c1", name="Read", arguments={"pa\x00th": "x\x00"}),
    ]

    await store.append_session_records(
        session_id,
        await _bounded(store, session_id, records),
    )
    read = await store.read_session_records(session_id, part=0)
    turns = await store.read_recent_session_turns(session_id, limit=20)

    assert [row.record() for row in read] == [
        UserMessage(content="a\ufffdb"),
        ToolCall(call_id="c1", name="Read", arguments={"pa\ufffdth": "x\ufffd"}),
    ]
    assert read[0].text == "a\ufffdb"
    assert [turn.content for turn in turns] == ["a\ufffdb"]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_copy_takes_each_parts_prefix_into_the_next_part_of_a_new_session(
    store: Store,
) -> None:
    """Positions, stamps, ciphertext and bodies come along; the rest of a part stays."""
    source, target, key = await _session(store), await _session(store), uuid4()
    at = datetime(2026, 10, 20, 9, tzinfo=UTC)
    parts: list[list[SessionRecord]] = [
        [
            UserMessage(content="a0", timestamp=at),
            Thinking(content="why", encrypted=_CIPHERTEXT, timestamp=at),
            UserMessage(content="a2", timestamp=at),
        ],
        [UserMessage(content="b0")],
        [UserMessage(content="c0"), UserMessage(content="c1")],
    ]
    for part, (name, records) in enumerate(zip("abc", parts, strict=True)):
        _ = await store.upsert_session_manifest(
            source,
            name=f"{name}.jsonl",
            metadata=immutable({"newline_terminated": part == 2}),
            ir_id=uuid4(),
            format="assistant" if part == 2 else "claude",
            records=len(records),
        )
        _ = await store.append_session_records(
            source,
            _rows(source, records, part=part),
        )
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_bodies (session_id, part, idx, payload_zst, text_zst) "
            "SELECT $1, 0, idx, '\\x00', '\\x01' FROM unnest(ARRAY[0, 2]) AS idx",
            source,
        )
        await store.copy_session_parts(
            conn,
            source=source,
            target=target,
            prefixes=[
                session_ir.PartPrefix(part=0, records=2),
                session_ir.PartPrefix(part=2, records=1),
            ],
            api_key_id=key,
        )
        sealed = await conn.fetch(
            "SELECT part, idx FROM session_ciphertext WHERE session_id = $1",
            target,
        )
        bodies = await conn.fetch(
            "SELECT part, idx FROM session_bodies WHERE session_id = $1",
            target,
        )
        created = await conn.fetch(
            "SELECT created FROM session_records WHERE part = 0 AND idx < 2 "
            "AND session_id = ANY(ARRAY[$1, $2]::uuid[]) ORDER BY idx, session_id = $2",
            source,
            target,
        )

    copied = await store.read_session_manifests(target)
    sources = await store.read_session_manifests(source)
    assert [
        (m.part, m.name, m.format, m.records, m.opened_by_api_key_id, m.ir_id)
        for m in copied
    ] == [
        (0, "a.jsonl", "claude", 2, key, sources[0].ir_id),
        (1, "c.jsonl", "assistant", 1, key, sources[2].ir_id),
    ]
    assert copied[1].metadata == {"newline_terminated": True}
    assert [
        row.record()
        for part in (0, 1)
        for row in await store.read_session_records(
            target,
            part=part,
            plaintext_only=True,
        )
    ] == [parts[0][0], Thinking(content="why", encrypted="", timestamp=at), parts[2][0]]
    assert [(row["part"], row["idx"]) for row in sealed] == [(0, 1)]
    assert [(row["part"], row["idx"]) for row in bodies] == [(0, 0)]
    # Each copy keeps the moment its original was recorded at.
    moments = [row["created"] for row in created]
    assert moments[::2] == moments[1::2]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_row_of_another_session_is_not_found_not_a_leaked_constraint(
    store: Store,
) -> None:
    session_id = await _session(store)

    with pytest.raises(NotFoundError, match="not found"):
        _ = await store.append_session_records(
            session_id,
            _rows(uuid4(), [UserMessage(content="stray")]),
        )


@pytest.mark.asyncio
async def test_an_empty_append_touches_nothing() -> None:
    store, engine = make_store()

    assert await store.append_session_records(uuid4(), []) == (0, 0)
    assert engine.conn.mock_calls == []


@pytest.mark.asyncio
async def test_records_attach_only_to_a_session() -> None:
    store, engine = make_store()
    set_field_row(
        engine.conn,
        {"kind": "Issue", "agentsession_ended": None, "agentsession_audience": "open"},
    )
    session_id = uuid4()

    with pytest.raises(ConflictError, match="is not an AgentSession"):
        _ = await store.append_session_records(
            session_id,
            _rows(session_id, [UserMessage(content="hi")]),
        )

    assert not [sql for sql in executed_sql(engine.conn) if "session_records" in sql]


@pytest.mark.asyncio
async def test_a_manifest_for_no_session_is_not_found() -> None:
    store, engine = make_store()

    with pytest.raises(NotFoundError, match="not found"):
        _ = await store.upsert_session_manifest(
            uuid4(),
            name="s.jsonl",
            metadata=immutable({}),
            ir_id=uuid4(),
            format="claude",
            records=0,
        )

    assert not [sql for sql in executed_sql(engine.conn) if "session_manifests" in sql]


_CHAT = UUID(int=1)
_KEY = UUID(int=2)
_IR = UUID(int=3)
_LOCKED = Says(
    method="fetchval",
    sql="SELECT id FROM inquiries WHERE id = $1 FOR UPDATE",
    args=(_CHAT,),
    answer=_CHAT,
)


def _asks(sql: str, *args: object, answer: object) -> Says:
    """Return one value a write reads of the session's parts."""
    return Says(method="fetchval", sql=sql, args=args, answer=answer)


def _later(answer: object) -> Says:
    """Return the read of whether a later process opened the newest part."""
    return _asks(session_ir._LATER_OPENED, _CHAT, _KEY, answer=answer)


_NO_PART = _asks(
    "SELECT part FROM session_manifests WHERE session_id = $1 AND name = $2",
    _CHAT,
    "a.jsonl",
    answer=None,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("format", "asked"),
    [("sagent", (_later(None),)), ("claude", ())],
    ids=["none-later", "another-clis-file-asks-of-no-process"],
)
async def test_a_new_part_is_opened_when_no_later_process_opened_the_newest(
    format: str,
    asked: tuple[Says, ...],
) -> None:
    engine = ExchangeEngine(
        BEGIN,
        _LOCKED,
        _NO_PART,
        *asked,
        _asks(
            "SELECT coalesce(max(part) + 1, 0) FROM session_manifests "
            "WHERE session_id = $1",
            _CHAT,
            answer=2,
        ),
        Says(
            method="execute",
            sql="INSERT INTO session_manifests (session_id, part, name, "
            "metadata, ir_id, format, records, opened_by_api_key_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) "
            "ON CONFLICT (session_id, name) DO UPDATE SET "
            "metadata = EXCLUDED.metadata, ir_id = EXCLUDED.ir_id, "
            "format = EXCLUDED.format, records = EXCLUDED.records",
            args=(_CHAT, 2, "a.jsonl", "{}", _IR, format, 4, _KEY),
            answer="INSERT 0 1",
        ),
        COMMIT,
    )

    assert await _written(engine, format=format) == 2
    assert engine.done


@pytest.mark.asyncio
async def test_a_new_part_after_a_later_process_s_is_refused_and_nothing_written() -> (
    None
):
    engine = ExchangeEngine(BEGIN, _LOCKED, _NO_PART, _later(1), ROLLBACK)
    why = f"a.jsonl opens no part of session {_CHAT}: a later process continued it"

    with pytest.raises(StalePartError, match=f"^{re.escape(why)}$"):
        _ = await _written(engine, format="sagent")

    assert engine.done


async def _written(engine: ExchangeEngine, *, format: str) -> int:
    """Write ``a.jsonl``'s manifest as ``_KEY`` over ``engine``; return its part."""
    store, _ = make_store(engine.conn)
    return await store.upsert_session_manifest(
        _CHAT,
        name="a.jsonl",
        metadata=immutable({}),
        ir_id=_IR,
        format=format,
        records=4,
        api_key_id=_KEY,
    )


def _stored(**over: object) -> dict[str, object]:
    """Return one ``read_session_records`` result row, overridable per test."""
    return {
        "session_id": uuid4(),
        "part": 0,
        "idx": 0,
        "kind": "UserMessage",
        "context_id": None,
        "timestamp": None,
        "model": None,
        "payload": '{"content": "hi"}',
        "text": "hi",
        "bytes": None,
        "body_payload": None,
        "body_text": None,
    } | over


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("context_id", "0"),
        ("timestamp", "2026-11-06"),
        ("model", 7),
        ("bytes", "not bytes"),
        ("body_payload", "not bytes"),
        ("body_text", "not bytes"),
    ],
)
async def test_a_stored_row_of_the_wrong_type_is_refused(
    column: str,
    value: object,
) -> None:
    store, engine = make_store()
    engine.conn.fetch.return_value = [_stored(**{column: value})]

    with pytest.raises(ValueError, match=f"Expected {column}"):
        _ = await store.read_session_records(uuid4(), part=0)


@pytest.mark.asyncio
async def test_a_stored_row_reads_back_every_column() -> None:
    store, engine = make_store()
    session_id = uuid4()
    at = datetime(2026, 12, 9, tzinfo=UTC)
    engine.conn.fetch.return_value = [
        _stored(
            session_id=session_id,
            part=2,
            idx=7,
            kind="Thinking",
            context_id=3,
            timestamp=at,
            model="m",
            payload='{"content": "why"}',
            text="why",
            bytes=_CIPHERTEXT.encode(),
        ),
    ]

    assert await store.read_session_records(session_id, part=2) == [
        SessionRecordRow(
            session_id=session_id,
            part=2,
            idx=7,
            kind="Thinking",
            context_id=3,
            timestamp=at,
            model="m",
            payload=immutable({"content": "why"}),
            text="why",
            ciphertext=_CIPHERTEXT,
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("of", "before", "anchors", "older"),
    [
        ("lines", None, (True, True), (0, 4)),
        ("tasks", (1, 9), (True, False, True), (0, 4)),
        ("lines", (1, 9), (True, False, False), None),
    ],
)
async def test_a_history_page_names_where_the_page_before_it_ends(
    of: HistoryOf,
    before: tuple[int, int] | None,
    anchors: tuple[bool, ...],
    older: tuple[int, int] | None,
) -> None:
    """A full page's oldest anchor is where the next page ends; a short page is the last."""
    store, engine = make_store()
    session_id = uuid4()
    keys = [(0, 4), (0, 6), (1, 2)][: len(anchors)]
    engine.conn.fetch.return_value = [
        _stored(session_id=session_id, part=part, idx=idx) | {"anchor": anchor}
        for (part, idx), anchor in zip(keys, anchors, strict=True)
    ]

    history = await store.read_session_history(
        session_id,
        of=of,
        before=before,
        limit=2,
    )

    assert [(row.part, row.idx) for row in history.rows] == keys
    assert history.before == older
    assert engine.conn.fetch.await_args is not None
    sql, *args = engine.conn.fetch.await_args.args
    assert args == [session_id, *(before or (None, None)), 2]
    assert ("WITH RECURSIVE" in from_plain(sql, str)) == (of == "tasks")


@pytest.mark.asyncio
async def test_a_history_page_serves_an_offloaded_record_as_its_head() -> None:
    """A history read is a plaintext one: an offloaded body is not looked for."""
    store, engine = make_store()
    engine.conn.fetch.return_value = [
        _stored(payload=STUB_PAYLOAD, text="the who") | {"anchor": True},
    ]

    history = await store.read_session_history(uuid4(), of="lines", limit=30)

    assert [(row.payload, row.text) for row in history.rows] == [
        (json_loads(STUB_PAYLOAD), "the who"),
    ]


@pytest.mark.asyncio
async def test_a_replay_read_splices_an_offloaded_body_back_over_its_head() -> None:
    store, engine = make_store()
    whole = '{"content": "the whole body"}'
    engine.conn.fetch.return_value = [
        _stored(
            payload=STUB_PAYLOAD,
            text="the who",
            body_payload=zstd_compat.compress(whole.encode()),
            body_text=zstd_compat.compress(b"the whole body"),
        ),
    ]

    (row,) = await store.read_session_records(uuid4(), part=0)

    assert (row.payload, row.text) == ({"content": "the whole body"}, "the whole body")


@pytest.mark.asyncio
async def test_a_stored_payload_that_is_not_an_object_is_refused() -> None:
    store, engine = make_store()
    engine.conn.fetch.return_value = [_stored(payload="[1, 2]")]

    with pytest.raises(TypeError, match="not a JSON object"):
        _ = await store.read_session_records(uuid4(), part=0, plaintext_only=True)


def test_a_payload_nul_is_replaced_in_keys_and_nested_strings() -> None:
    r"""Only NUL changes: an escaped ``\u0000`` written as text stays as it was."""
    payload = immutable({"a\x00": ["x\x00", {"k": "\x00"}], "n": 1, "lit": "\\u0000"})

    encoded = session_ir._encoded_payload(payload)

    assert json_loads(encoded) == {
        "a\ufffd": ["x\ufffd", {"k": "\ufffd"}],
        "n": 1,
        "lit": "\\u0000",
    }


@pytest.mark.asyncio
async def test_append_stores_sanitized_records_and_ciphertext_and_skips_a_stored_key() -> (
    None
):
    store, engine = make_store()
    session_id = uuid4()
    set_field_row(
        engine.conn,
        {
            "kind": "AgentSession",
            "agentsession_ended": None,
            "agentsession_audience": "staff",
        },
    )
    row = SessionRecordRow(
        session_id=session_id,
        part=1,
        idx=2,
        kind="Thinking",
        model="m\x00",
        payload=immutable({"content": "a\x00"}),
        text="a\x00",
        ciphertext="sealed_+/=",
    )
    engine.conn.fetch.side_effect = [[_returned(row)]]

    assert await store.append_session_records(session_id, [row]) == (1, 0)

    record = engine.conn.fetch.await_args_list[0].args
    assert "ON CONFLICT (session_id, part, idx) DO NOTHING" in str(record[0])
    assert record[1:4] == ([session_id], [1], [2])
    assert record[7] == ["m\ufffd"]
    assert record[8] == ['{"content":"a\\ufffd"}']
    assert record[9] == ["a\ufffd"]
    encrypted = next(
        call
        for call in engine.conn.execute.await_args_list
        if "INSERT INTO session_ciphertext" in str(call.args[0])
    )
    assert encrypted.args[1:] == ([session_id], [1], [2], [b"sealed_+/="])
    assert engine.conn.fetch.await_count == 1
    assert len(engine.notify_calls) == 1
    assert json_loads(engine.notify_calls[0][1]) == {
        "id": str(session_id),
        "audience": "staff",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_append_refuses_missing_or_ended_sessions_before_record_writes(
    missing: bool,
) -> None:
    store, engine = make_store()
    if not missing:
        set_field_row(
            engine.conn,
            {
                "kind": "AgentSession",
                "agentsession_ended": datetime(2026, 1, 1, tzinfo=UTC),
            },
        )
    session_id = uuid4()
    with pytest.raises(NotFoundError if missing else ConflictError):
        await store.append_session_records(
            session_id,
            _rows(session_id, [UserMessage(content="hi")]),
        )
    assert engine.notify_calls == []
    assert not any(
        "INSERT INTO session_records" in sql for sql in executed_sql(engine.conn)
    )


@pytest.mark.asyncio
async def test_slash_and_recent_turn_readers_keep_stored_order_and_fields() -> None:
    store, engine = make_store()
    session_id = uuid4()
    at = datetime(2026, 6, 1, tzinfo=UTC)
    engine.conn.fetch.side_effect = [
        [{"timestamp": at, "command": "model", "args": "opus"}],
        [
            {"part": 1, "idx": 2, "kind": "AssistantMessage", "content": "new"},
            {"part": 0, "idx": 3, "kind": "UserMessage", "content": "old"},
        ],
    ]
    assert await store.read_session_slash_commands(session_id) == [
        SlashCommandRow(timestamp=at, command="model", args="opus"),
    ]
    assert await store.read_recent_session_turns(session_id, limit=2) == [
        session_ir.RecentSessionTurn(part=0, idx=3, kind="UserMessage", content="old"),
        session_ir.RecentSessionTurn(
            part=1,
            idx=2,
            kind="AssistantMessage",
            content="new",
        ),
    ]
    assert engine.conn.fetch.await_args_list[1].args[1:] == (session_id, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [None, 2])
async def test_manifest_reuses_its_part_or_allocates_the_next_for_any_key(
    existing: int | None,
) -> None:
    store, engine = make_store()
    session_id, ir_id, key = uuid4(), uuid4(), uuid4()
    part = 3 if existing is None else existing
    engine.conn.fetchval.side_effect = [
        session_id,
        existing,
        *([part] if existing is None else []),
    ]

    assert (
        await store.upsert_session_manifest(
            session_id,
            name="a.jsonl",
            metadata=immutable({}),
            ir_id=ir_id,
            format="claude",
            records=2,
            api_key_id=key,
        )
        == part
    )

    write = engine.conn.execute.await_args_list[-2].args
    assert "ON CONFLICT (session_id, name) DO UPDATE" in str(write[0])
    assert " WHERE " not in str(write[0])
    assert write[1:] == (session_id, part, "a.jsonl", "{}", ir_id, "claude", 2, key)


@pytest.mark.asyncio
async def test_a_manifest_for_a_session_that_is_gone_is_not_found() -> None:
    store, engine = make_store()
    engine.conn.fetchval.side_effect = [None]

    with pytest.raises(NotFoundError):
        _ = await _upsert(store, uuid4(), name="a.jsonl", key=None)


@pytest.mark.asyncio
async def test_an_append_that_names_nothing_writes_nothing() -> None:
    store, engine = make_store()

    appended = await store.append_session_part(uuid4(), file=None, rows=())

    assert appended == session_ir.AppendedPart(part=None, written=(), skipped=0)
    assert executed_sql(engine.conn) == []


@pytest.mark.asyncio
async def test_manifest_readers_decode_metadata_and_keep_the_opening_key() -> None:
    store, engine = make_store()
    session_id, ir_id, key = uuid4(), uuid4(), uuid4()
    row = {
        "part": 2,
        "name": "a.jsonl",
        "metadata": '{"newline_terminated":true}',
        "ir_id": ir_id,
        "format": "claude",
        "records": 3,
        "opened_by_api_key_id": key,
    }
    engine.conn.fetch.return_value = [row]
    set_field_row(engine.conn, row)
    expected = session_ir.SessionManifest(
        part=2,
        name="a.jsonl",
        metadata=immutable({"newline_terminated": True}),
        ir_id=ir_id,
        format="claude",
        records=3,
        opened_by_api_key_id=key,
    )
    assert await store.read_session_manifests(session_id) == [expected]
    assert await store.read_session_manifest(session_id, name="a.jsonl") == expected
    set_field_row(engine.conn, None)
    assert await store.read_session_manifest(session_id, name="missing") is None


@pytest.mark.asyncio
async def test_a_manifest_reads_its_ids_as_uuids_and_no_opening_key_as_none() -> None:
    """A part no key opened reads none; an id given as text still reads as a UUID."""
    store, engine = make_store()
    ir_id, key = uuid4(), uuid4()
    engine.conn.fetch.return_value = [
        {
            "part": part,
            "name": "a.jsonl",
            "metadata": "{}",
            "ir_id": str(ir_id),
            "format": "claude",
            "records": 1,
            "opened_by_api_key_id": opener,
        }
        for part, opener in enumerate([str(key), None])
    ]

    manifests = await store.read_session_manifests(uuid4())

    assert [(read.ir_id, read.opened_by_api_key_id) for read in manifests] == [
        (ir_id, key),
        (ir_id, None),
    ]


@pytest.mark.asyncio
async def test_copy_parts_remaps_each_table_with_the_same_prefix_bounds() -> None:
    store, engine = make_store()
    source, target, key = uuid4(), uuid4(), uuid4()
    await store.copy_session_parts(
        cast("Conn", engine.conn),
        source=source,
        target=target,
        prefixes=[session_ir.PartPrefix(part=3, records=2)],
        api_key_id=key,
    )
    writes = [call.args for call in engine.conn.execute.await_args_list]
    assert len(writes) == 4
    assert writes[0][1:] == (source, target, [3], [2], [0], key)
    assert all(write[1:] == (source, target, [3], [2], [0]) for write in writes[1:])
    copies = [_copied_columns(str(write[0])) for write in writes]
    assert [(table, bounded) for table, _, bounded in copies] == [
        ("session_manifests", False),
        ("session_records", True),
        ("session_ciphertext", True),
        ("session_bodies", True),
    ]


_COPY = re.compile(
    r"INSERT INTO (?P<table>\w+) \((?P<columns>[^)]*)\) SELECT (?P<values>.+) "
    r"FROM (?P=table) AS (?P<alias>\w+) JOIN "
    r"unnest\(\$3::int\[\], \$4::int\[\], \$5::int\[\]\) "
    r"AS copied\(part, records, into_part\) "
    r"ON copied\.part = (?P=alias)\.part WHERE (?P=alias)\.session_id = \$1"
    r"(?P<bound> AND (?P=alias)\.idx < copied\.records)?",
    re.IGNORECASE,
)

# What a copied row takes in place of the source's own column: the target session,
# the renumbered part, the prefix length, and the key that opened the copy.
_REMAPPED = {
    "session_id": "$2",
    "part": "copied.into_part",
    "records": "copied.records",
    "opened_by_api_key_id": "$6",
}


# The statement must copy rows of the source session from the same table, joined to the
# part mapping, each column from its own source column but the remapped ones.
def _copied_columns(sql: str) -> tuple[str, tuple[str, ...], bool]:
    """Return a copy statement's table, columns and whether it bounds by prefix."""
    matched = _COPY.fullmatch(sql)
    assert matched is not None, sql
    table = str(matched["table"])
    listed = str(matched["columns"])
    selected = str(matched["values"])
    alias = str(matched["alias"])
    columns = tuple(column.strip() for column in listed.split(","))
    values = [value.strip() for value in selected.split(",")]
    assert columns[:2] == ("session_id", "part")
    assert values == [_REMAPPED.get(column, f"{alias}.{column}") for column in columns]
    return table, columns, matched["bound"] is not None


@pytest.mark.asyncio
async def test_a_purge_during_record_insertion_is_not_found_and_rolls_back() -> None:
    store, engine = make_store()
    session_id = uuid4()
    set_field_row(
        engine.conn,
        {
            "kind": "AgentSession",
            "agentsession_ended": None,
            "agentsession_audience": "open",
        },
    )
    violation = ForeignKeyViolationError("session removed")
    engine.conn.fetch.side_effect = [violation, []]

    with pytest.raises(NotFoundError, match=str(session_id)) as caught:
        await store.append_session_records(
            session_id,
            _rows(session_id, [UserMessage(content="hi")]),
        )

    assert caught.value.__cause__ is violation
    assert engine.conn.fetch.await_args_list[-1].args == ("ROLLBACK",)
    engine.conn.execute.assert_awaited_once_with("BEGIN")
    assert engine.notify_calls == []


@pytest.mark.asyncio
async def test_a_record_append_writes_its_records_in_one_statement() -> None:
    store, engine = make_store()
    session_id = uuid4()
    set_field_row(
        engine.conn,
        {
            "kind": "AgentSession",
            "agentsession_ended": None,
            "agentsession_audience": "open",
        },
    )
    rows = _rows(session_id, [UserMessage(content="hi")])
    engine.conn.fetch.return_value = [_returned(rows[0])]

    assert await store.append_session_records(session_id, rows) == (1, 0)

    assert engine.conn.fetch.await_count == 1
    assert "INSERT INTO session_records" in str(
        engine.conn.fetch.await_args_list[0].args[0],
    )
    assert [call.args for call in engine.conn.execute.await_args_list] == [
        ("BEGIN",),
        ("COMMIT",),
    ]
    assert len(engine.notify_calls) == 1


@pytest.mark.asyncio
async def test_an_append_returns_the_key_of_each_row_it_inserted() -> None:
    """The insert returns keys alone: a caller that shows the records reads them."""
    store, engine = make_store()
    session_id = uuid4()
    set_field_row(
        engine.conn,
        {
            "kind": "AgentSession",
            "agentsession_ended": None,
            "agentsession_audience": "open",
        },
    )
    rows = _rows(session_id, [UserMessage(content="a"), UserMessage(content="b")])
    engine.conn.fetch.return_value = [{"idx": 1}]

    appended = await store.append_session_part(session_id, file=None, rows=rows)

    assert appended == AppendedPart(part=None, written=(1,), skipped=1)
    assert engine.conn.fetch.await_args is not None
    assert str(engine.conn.fetch.await_args.args[0]).endswith("RETURNING idx")


def test_a_payload_is_encoded_from_its_frozen_form_with_its_key_order() -> None:
    payload = immutable({"z": [1, {"b": None, "a": (2.5, "x")}], "a": {}})

    assert session_ir._encoded_payload(payload) == (
        '{"z":[1,{"b":null,"a":[2.5,"x"]}],"a":{}}'
    )
    with pytest.raises(TypeError, match=r"^set is not JSON"):
        _ = session_ir._encoded_payload(cast("Mapping[str, PlainTree]", {"s": {1}}))


def _returned(row: SessionRecordRow) -> dict[str, object]:
    """Return what the record insert returns for ``row``, as the database stores it."""
    return {
        "part": row.part,
        "idx": row.idx,
        "kind": row.kind,
        "context_id": row.context_id,
        "timestamp": row.timestamp,
        "model": row.model,
        "payload": session_ir._encoded_payload(row.payload),
        "text": row.text,
    }


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
