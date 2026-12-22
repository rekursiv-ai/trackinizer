"""The caller's own sessions: which are listed, in what order, and what each says."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, cast
from unittest.mock import AsyncMock, Mock

import asyncio
import uuid

from treekle import from_plain, immutable

import pytest
import pytest_asyncio

from trackinizer.conftest import FakeEngine, RecordingPolicy
from trackinizer.sagent.journal.types import (
    AgentMessage,
    AssistantMessage,
    ContextState,
    ToolCall,
    UncategorizedRecord,
    UserMessage,
)
from trackinizer.server.access_policy import Principal
from trackinizer.server.api.session_test_support import attached_process
from trackinizer.server.audience import SessionReader
from trackinizer.server.notify import tx
from trackinizer.server.primitives import insert_inquiry
from trackinizer.server.session_relay import SessionRelay
from trackinizer.server.store.legacy_retype_runner import retype_session
from trackinizer.server.store.session_ir import PartFile, PartPrefix
from trackinizer.server.visuals import session_list
from trackinizer.server.visuals.session_lines import LINE_CHARS, LastLine, SessionLines
from trackinizer.server.visuals.session_list import (
    SessionList,
    _placed,
    _Places,
    list_own_sessions,
)
from trackinizer.types.session_records import SessionRecordRow
from trackinizer.wire import wire_science_chat


if TYPE_CHECKING:
    from collections.abc import Sequence

    from asyncpg import Record

    from trackinizer.lib.postgres import DatabaseEngine
    from trackinizer.sagent.journal.types import SessionRecord
    from trackinizer.server.store.core import Store


_USER: Final = uuid.UUID("11111111-1111-1111-1111-111111111111")
_EMAIL: Final = "ada@example.com"
_KEY: Final = uuid.UUID("22222222-2222-2222-2222-222222222222")
_OPEN: Final = SessionReader(audiences=frozenset({"open"}), email=_EMAIL)
_NOW: Final[datetime] = datetime.now(UTC)


@pytest_asyncio.fixture(loop_scope="session")
async def store(store: Store) -> Store:
    """Return a fresh store with the caller's user row."""
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, name, role, status) "
            "VALUES ($1, $2, 'Ada', 'writer', 'active')",
            _USER,
            _EMAIL,
        )
        # A chat is read by its starter: the account whose key opened its first session.
        await conn.execute(
            "INSERT INTO api_keys (id, user_id, name, secret_hash, prefix, role) "
            "VALUES ($1, $2, 'agent', 'test-hash', 'trax_222222', 'writer')",
            _KEY,
            _USER,
        )
    return store


async def _session(
    store: Store,
    *,
    account: str = _EMAIL,
    records: Sequence[SessionRecord] = (),
    live_records: int | None = None,
    created: datetime = _NOW,
    ended: bool = False,
    audience: str = "open",
    cli_session_id: str | None = None,
    labels: Sequence[str] = (),
) -> uuid.UUID:
    """Store a session holding ``records``; ``live_records`` bounds its manifest."""
    session_id = uuid.uuid4()
    async with store.engine.acquire() as conn:
        await insert_inquiry(
            conn,
            session_id,
            "AgentSession",
            values={
                "title": "claude session",
                "account": account,
                "labels": sorted(labels),
                "created": created,
                "agentsession_audience": audience,
                "agentsession_cli": "claude",
                "agentsession_cli_session_id": cli_session_id,
                "agentsession_opened_by_api_key_id": _KEY,
            },
        )
    if records:
        await store.append_session_records(
            session_id,
            [
                SessionRecordRow.of(
                    session_id=session_id,
                    part=0,
                    idx=idx,
                    record=record,
                )
                for idx, record in enumerate(records)
            ],
        )
        _ = await store.upsert_session_manifest(
            session_id,
            name="s.jsonl",
            metadata=immutable({}),
            ir_id=uuid.uuid4(),
            format="claude",
            records=len(records) if live_records is None else live_records,
        )
    if ended:
        async with store.engine.acquire() as conn:
            await conn.execute(
                "UPDATE inquiries SET status = 'complete', agentsession_ended = $2 "
                "WHERE id = $1",
                session_id,
                created,
            )
    return session_id


async def _issue(store: Store, *, title: str, labels: Sequence[str] = ()) -> uuid.UUID:
    """Store an Issue."""
    issue_id = uuid.uuid4()
    async with store.engine.acquire() as conn:
        await insert_inquiry(
            conn,
            issue_id,
            "Issue",
            values={"title": title, "account": _EMAIL, "labels": sorted(labels)},
        )
    return issue_id


async def _edge(
    store: Store,
    *,
    child: uuid.UUID,
    kind: str,
    parent: uuid.UUID,
) -> None:
    """Link two rows directly, as an edge write leaves them."""
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO edges (from_id, from_kind, to_id, to_kind, edge_kind) "
            "SELECT $1, f.kind, $2, t.kind, $3 FROM inquiries AS f, inquiries AS t "
            "WHERE f.id = $1 AND t.id = $2",
            child,
            parent,
            kind,
        )


async def _list(
    store: Store,
    *,
    relay: SessionRelay | None = None,
    reader: SessionReader = _OPEN,
    days: int = 14,
    limit: int = 500,
) -> SessionList:
    """List the caller's sessions."""
    return await list_own_sessions(
        store.engine,
        email=_EMAIL,
        reader=reader,
        relay=relay or SessionRelay(),
        days=days,
        limit=limit,
    )


def _turn(at: datetime) -> AssistantMessage:
    """One answer written at ``at``."""
    return AssistantMessage(content="Done.", timestamp=at)


def _tool() -> ToolCall:
    """One tool call, which is no turn."""
    return ToolCall(call_id="c1", name="Bash", arguments=immutable({"cmd": "ls"}))


async def _append(
    store: Store,
    session_id: uuid.UUID,
    *,
    name: str,
    at: int,
    records: Sequence[SessionRecord],
) -> None:
    """Append ``records`` to the part of file ``name`` from ``idx`` ``at``, as a run does."""
    _ = await store.append_session_part(
        session_id,
        file=PartFile(
            name=name,
            metadata=immutable({}),
            ir_id=uuid.uuid4(),
            format="claude",
            records=at + len(records),
        ),
        rows=[
            SessionRecordRow.of(
                session_id=session_id,
                part=0,
                idx=at + offset,
                record=record,
            )
            for offset, record in enumerate(records)
        ],
    )


async def _bound(store: Store, session_id: uuid.UUID, *, records: int) -> None:
    """Set how much of the session's ``s.jsonl`` part is live, as a compaction does."""
    _ = await store.upsert_session_manifest(
        session_id,
        name="s.jsonl",
        metadata=immutable({}),
        ir_id=uuid.uuid4(),
        format="claude",
        records=records,
    )


async def _last_turn(store: Store, session_id: uuid.UUID) -> datetime | None:
    """Read the session's stored last turn time."""
    async with store.engine.acquire() as conn:
        return from_plain(
            await conn.fetchval(
                "SELECT last_turn_at FROM inquiries WHERE id = $1",
                session_id,
            ),
            datetime,
            default=None,
        )


async def _row_version(store: Store, session_id: uuid.UUID) -> str:
    """Read the transaction that last wrote the session's row."""
    async with store.engine.acquire() as conn:
        return from_plain(
            await conn.fetchval(
                "SELECT xmin::text FROM inquiries WHERE id = $1",
                session_id,
            ),
            str,
        )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_recent_and_open_sessions_are_listed_by_last_turn_and_no_others(
    store: Store,
) -> None:
    month = _NOW - timedelta(days=30)
    recent = await _session(store, records=[_turn(_NOW - timedelta(hours=1))])
    stale_open = await _session(store, created=_NOW - timedelta(days=60))
    _ = await _session(store, records=[_turn(month)], created=month, ended=True)
    _ = await _session(store, account="grace@example.com", records=[_turn(_NOW)])
    old_but_active = await _session(
        store,
        created=_NOW - timedelta(days=90),
        ended=True,
        records=[_turn(_NOW - timedelta(minutes=5))],
    )

    listed = await _list(store)

    assert [each.id for each in listed.sessions] == [old_but_active, recent, stale_open]
    assert listed.sessions[1].last_activity == _NOW - timedelta(hours=1)
    assert listed.sessions[2].last_activity == _NOW - timedelta(days=60)
    assert not listed.more
    first = await _list(store, limit=1)
    assert ([each.id for each in first.sessions], first.more) == (
        [old_but_active],
        True,
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_records_before_their_manifest_have_no_turn_until_it_lands(
    store: Store,
) -> None:
    session = await _session(store)
    await store.append_session_records(
        session,
        [
            SessionRecordRow.of(
                session_id=session,
                part=0,
                idx=0,
                record=_turn(_NOW - timedelta(hours=3)),
            ),
        ],
    )
    unbounded = await _last_turn(store, session)

    await _bound(store, session, records=1)

    assert unbounded is None
    assert await _last_turn(store, session) == _NOW - timedelta(hours=3)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_shrink_below_the_first_turn_has_none_and_a_regrowth_has_it_back(
    store: Store,
) -> None:
    first, second = _NOW - timedelta(hours=2), _NOW - timedelta(hours=1)
    session = await _session(
        store,
        records=[UserMessage(content="Hi", timestamp=first), _turn(second), _tool()],
    )
    seen = [await _last_turn(store, session)]

    for records in (1, 0, 3):
        await _bound(store, session, records=records)
        seen.append(await _last_turn(store, session))

    assert seen == [second, first, None, second]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_last_turn_is_the_newest_parts_whatever_an_older_part_says_later(
    store: Store,
) -> None:
    early, late = _NOW - timedelta(hours=2), _NOW - timedelta(hours=1)
    session = await _session(store)
    await _append(store, session, name="old.jsonl", at=0, records=[_turn(early)])
    await _append(store, session, name="new.jsonl", at=0, records=[_tool()])
    # The newest part holds no turn, so an older part's newest turn is the last.
    await _append(store, session, name="old.jsonl", at=1, records=[_turn(late)])
    before_newest = await _last_turn(store, session)
    await _append(store, session, name="new.jsonl", at=1, records=[_turn(early)])

    await _append(store, session, name="old.jsonl", at=2, records=[_turn(_NOW)])

    assert before_newest == late
    assert await _last_turn(store, session) == early


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_fork_has_the_last_turn_of_the_prefix_it_copied(store: Store) -> None:
    early, late = _NOW - timedelta(hours=2), _NOW - timedelta(hours=1)
    source = await _session(store, records=[_turn(early), _turn(late)])
    fork = await _session(store)

    async with store.engine.acquire() as conn, tx(conn):
        await store.copy_session_parts(
            conn,
            source=source,
            target=fork,
            prefixes=[PartPrefix(part=0, records=1)],
            api_key_id=None,
        )

    assert (await _last_turn(store, source), await _last_turn(store, fork)) == (
        late,
        early,
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_retyped_legacy_part_takes_the_turn_it_now_holds(store: Store) -> None:
    said = _NOW - timedelta(days=3)
    session = await _session(store)
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_manifests (session_id, part, name, metadata, ir_id, "
            "format, records) VALUES ($1, -1, 'legacy', '{}', $2, '', 1)",
            session,
            uuid.uuid4(),
        )
    await store.append_session_records(
        session,
        [
            SessionRecordRow.of(
                session_id=session,
                part=-1,
                idx=0,
                record=UncategorizedRecord(
                    kind="legacy/UserMessage",
                    payload=immutable({"text": "deploy the thing"}),
                    timestamp=said,
                ),
            ),
        ],
    )
    legacy = await _last_turn(store, session)

    async with store.engine.acquire() as conn:
        stats = await retype_session(conn, session)

    assert (stats.rewritten, legacy) == (1, None)
    assert await _last_turn(store, session) == said


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_write_that_moves_no_turn_leaves_the_sessions_row_alone(
    store: Store,
) -> None:
    """A batch of tool calls, or a manifest written again as it was, writes no row."""
    session = await _session(store, records=[_turn(_NOW - timedelta(hours=1))])
    before = await _row_version(store, session)

    await _append(store, session, name="s.jsonl", at=1, records=[_tool(), _tool()])
    await _bound(store, session, records=3)

    assert await _row_version(store, session) == before
    assert await _last_turn(store, session) == _NOW - timedelta(hours=1)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_turn_with_no_stamp_is_dated_when_its_record_was_written(
    store: Store,
) -> None:
    stamped, written = _NOW - timedelta(hours=1), _NOW - timedelta(hours=5)
    session = await _session(
        store,
        created=_NOW - timedelta(days=1),
        records=[UserMessage(content="Hi", timestamp=stamped)],
    )
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_records (session_id, part, idx, kind, created, "
            "payload, text) VALUES ($1, 0, 1, 'AssistantMessage', $2, $3::json, $4)",
            session,
            written,
            '{"content": "Done."}',
            "Done.",
        )
    await _bound(store, session, records=2)

    listed = {each.id: each for each in (await _list(store)).sessions}[session]

    assert await _last_turn(store, session) == written
    assert listed.last_activity == written


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_stored_agent_to_agent_message_is_a_line_and_no_turn(
    store: Store,
) -> None:
    """A row kept under the class's former name is read as an agent's message is."""
    made = _NOW - timedelta(days=2)
    session = await _session(store, created=made)
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_records (session_id, part, idx, kind, timestamp, "
            "payload, text) VALUES ($1, 0, 0, 'AgentToAgentMessage', $2, $3::json, $4)",
            session,
            _NOW - timedelta(hours=1),
            '{"content": "Review the plan", "sender": "lead"}',
            "Review the plan",
        )
    await _bound(store, session, records=1)

    listed = {each.id: each for each in (await _list(store)).sessions}[session]

    assert (listed.first_line, listed.last_line) == (
        "Review the plan",
        LastLine(author="lead", text="Review the plan"),
    )
    assert await _last_turn(store, session) is None
    assert listed.last_activity == made


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_sessions_tied_at_the_cutoff_are_kept_in_id_order_within_the_limit(
    store: Store,
) -> None:
    cutoff = _NOW - timedelta(days=3)
    tied = [await _session(store, created=cutoff, ended=True) for _ in range(3)]
    _ = await _session(
        store,
        created=cutoff + timedelta(hours=1),
        ended=True,
        audience="staff",
    )
    before = await _session(
        store,
        created=cutoff - timedelta(microseconds=1),
        ended=True,
    )

    async with store.engine.acquire() as conn:
        found = await session_list._recent(
            conn,
            email=_EMAIL,
            since=cutoff,
            limit=10,
            reader=_OPEN,
        )
    whole, cut = await _list(store, limit=4), await _list(store, limit=3)

    assert [row["id"] for row in found] == sorted(tied, reverse=True)
    assert ([each.id for each in whole.sessions], whole.more) == (
        [*sorted(tied, reverse=True), before],
        False,
    )
    assert ([each.id for each in cut.sessions], cut.more) == (
        sorted(tied, reverse=True),
        True,
    )


@pytest.mark.db_postgres
@pytest.mark.asyncio(loop_scope="session")
async def test_a_writer_that_waits_on_a_session_reads_what_the_one_before_wrote(
    integ_store: Store,
) -> None:
    """Two writers that do not lock the session's row: the later reads the earlier.

    A adds a newer part with a turn and holds its transaction; B makes an older
    part's later turn live and waits on the row. Read before the wait, B's turn would
    be the older part's, and its update would overwrite A's. Real Postgres: PGlite
    holds one connection, so no writer ever waits there.
    """
    old, older_part, newer_part = (_NOW - timedelta(hours=h) for h in (3, 1, 2))
    session = uuid.uuid4()
    engine = integ_store.engine
    async with engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "agentsession_audience) VALUES ($1, 'AgentSession', "
            "nextval('seq_agentsession'), 'active', $2, 's', 'open')",
            session,
            _EMAIL,
        )
        await conn.execute(
            "INSERT INTO session_records (session_id, part, idx, kind, timestamp, "
            "payload) VALUES ($1, 0, 0, 'AssistantMessage', $2, '{}'), "
            "($1, 0, 1, 'AssistantMessage', $3, '{}')",
            session,
            old,
            older_part,
        )
        await conn.execute(
            "INSERT INTO session_manifests (session_id, part, name, metadata, ir_id, "
            "format, records) VALUES ($1, 0, 'a.jsonl', '{}', $2, 'claude', 1)",
            session,
            uuid.uuid4(),
        )
    async with engine.acquire() as first, tx(first):
        await first.execute(
            "INSERT INTO session_manifests (session_id, part, name, metadata, ir_id, "
            "format, records) VALUES ($1, 1, 'b.jsonl', '{}', $2, 'claude', 1)",
            session,
            uuid.uuid4(),
        )
        await first.execute(
            "INSERT INTO session_records (session_id, part, idx, kind, timestamp, "
            "payload) VALUES ($1, 1, 0, 'AssistantMessage', $2, '{}')",
            session,
            newer_part,
        )
        second = asyncio.create_task(_make_live(engine, session, part=0, records=2))
        await _until_waiting(engine, "UPDATE session_manifests SET records")

    await second

    assert await _last_turn(integ_store, session) == newer_part


async def _make_live(
    engine: DatabaseEngine,
    session_id: uuid.UUID,
    *,
    part: int,
    records: int,
) -> None:
    """Raise one part's live bound, as a writer that holds no lock on the session does."""
    async with engine.acquire() as conn:
        await conn.execute(
            "UPDATE session_manifests SET records = $3 "
            "WHERE session_id = $1 AND part = $2",
            session_id,
            part,
            records,
        )


async def _until_waiting(engine: DatabaseEngine, statement: str) -> None:
    """Return once a backend running ``statement`` waits on a lock, asking each time."""
    async with engine.acquire() as conn:
        for _ in range(20_000):
            if await conn.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND starts_with(query, $1)",
                statement,
            ):
                return
    raise AssertionError(f"no backend waited on a lock running {statement!r}")


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_session_the_caller_does_not_read_is_left_out(store: Store) -> None:
    hidden = await _session(store, audience="staff")

    assert (await _list(store)).sessions == []
    staff = SessionReader(audiences=frozenset({"open", "staff"}), email=_EMAIL)
    assert [each.id for each in (await _list(store, reader=staff)).sessions] == [hidden]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_live_run_says_its_host_and_a_lapsed_one_where_it_last_ran(
    store: Store,
) -> None:
    relay = SessionRelay()
    live = await _session(store, records=[_turn(_NOW)])
    lapsed = await _session(store, records=[_turn(_NOW - timedelta(hours=1))])
    never = await _session(store, records=[_turn(_NOW - timedelta(hours=2))])
    async with attached_process(relay, lapsed, host="build-box"):
        pass

    async with attached_process(relay, live, host="workstation"):
        sessions = {
            each.id: each for each in (await _list(store, relay=relay)).sessions
        }

    assert (sessions[live].live, sessions[live].host) == (True, "workstation")
    assert (sessions[lapsed].live, sessions[lapsed].host) == (False, "build-box")
    assert (sessions[never].live, sessions[never].host) == (False, None)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_goal_is_the_last_one_logged_and_the_first_line_a_persons(
    store: Store,
) -> None:
    stamp = {"$inbound": {"room": "chat-1", "source": "ada@example.com"}}
    delivered = "[chat-1] ada@example.com: Fix the CI hook\nTrackinizer context (verify with trax): Issue#1"
    claude_goal = {"attachment": {"sentinel": True, "condition": "CI is green"}}
    codex_goal = {"goal": {"status": "active", "objective": "Ship the console"}}
    session = await _session(
        store,
        live_records=6,
        records=[
            UserMessage(content="<command-name>/clear</command-name>"),
            UserMessage(content="# AGENTS.md instructions for /repo"),
            UserMessage(content=delivered, extra=immutable(stamp)),
            ContextState(kind="goal_status", extra=immutable(claude_goal)),
            UncategorizedRecord(
                kind="event_msg/thread_goal_updated",
                payload=immutable(codex_goal),
            ),
            UserMessage(content="Second line"),
            # Past the manifest's live prefix: a compaction dropped it.
            ContextState(
                kind="goal_status",
                extra=immutable({"attachment": {"condition": "gone"}}),
            ),
        ],
    )
    quiet = await _session(store, records=[_turn(_NOW)])

    sessions = {each.id: each for each in (await _list(store)).sessions}

    assert (sessions[session].goal, sessions[session].first_line) == (
        "Ship the console",
        "Fix the CI hook",
    )
    assert (sessions[quiet].goal, sessions[quiet].first_line) == (None, None)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_each_line_and_the_goal_come_from_the_part_that_holds_them(
    store: Store,
) -> None:
    """The first line is the oldest part's that has one; the last line and goal the newest's."""
    goal = {"attachment": {"condition": "Old goal"}}
    session = await _session(store)
    await _append(store, session, name="a.jsonl", at=0, records=[_tool()])
    await _append(
        store,
        session,
        name="b.jsonl",
        at=0,
        records=[
            UserMessage(content="First ask"),
            ContextState(kind="goal_status", extra=immutable(goal)),
            AssistantMessage(content="Answer b"),
        ],
    )
    await _append(
        store,
        session,
        name="c.jsonl",
        at=0,
        records=[UserMessage(content="Later ask"), _tool()],
    )

    listed = {each.id: each for each in (await _list(store)).sessions}[session]

    assert (listed.goal, listed.first_line, listed.last_line) == (
        "Old goal",
        "First ask",
        LastLine(author=_EMAIL, text="Later ask"),
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_goal_is_the_newest_part_that_holds_one(store: Store) -> None:
    session = await _session(store)
    for name, condition in (("a.jsonl", "First goal"), ("b.jsonl", "Second goal")):
        await _append(
            store,
            session,
            name=name,
            at=0,
            records=[
                ContextState(
                    kind="goal_status",
                    extra=immutable({"attachment": {"condition": condition}}),
                ),
            ],
        )
    await _append(store, session, name="c.jsonl", at=0, records=[_tool()])

    listed = {each.id: each for each in (await _list(store)).sessions}[session]

    assert listed.goal == "Second goal"


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_last_line_is_the_last_said_on_one_line_by_whom_and_no_tool_output(
    store: Store,
) -> None:
    stamp = {"$inbound": {"room": "chat-1", "source": "grace@example.com"}}
    delivered = (
        "[chat-1] grace@example.com: Ship   it\n"
        "Trackinizer context (verify with trax): Issue#1"
    )
    answered = await _session(
        store,
        records=[
            UserMessage(content="Fix the hook"),
            AssistantMessage(content="Done:\n  two  files\n\nchanged."),
            ToolCall(call_id="c1", name="Bash", arguments=immutable({"cmd": "ls"})),
            AssistantMessage(content=""),
            ContextState(kind="goal_status", extra=immutable({"attachment": {}})),
        ],
    )
    typed = await _session(
        store,
        live_records=3,
        records=[
            AssistantMessage(content="Hello."),
            UserMessage(content="Run the suite"),
            UserMessage(content="<command-name>/clear</command-name>"),
            # Past the manifest's live prefix: a compaction dropped it.
            AssistantMessage(content="gone"),
        ],
    )
    shared = await _session(
        store,
        records=[
            AssistantMessage(content="Ready."),
            UserMessage(content=delivered, extra=immutable(stamp)),
        ],
    )
    asked = await _session(
        store,
        records=[AgentMessage(content="x" * 300, sender=_EMAIL)],
    )
    quiet = await _session(store)

    sessions = {each.id: each.last_line for each in (await _list(store)).sessions}

    assert sessions[answered] == LastLine(author=None, text="Done: two files changed.")
    assert sessions[typed] == LastLine(author=_EMAIL, text="Run the suite")
    assert sessions[shared] == LastLine(author="grace@example.com", text="Ship it")
    assert sessions[asked] == LastLine(author=_EMAIL, text="x" * LINE_CHARS)
    assert sessions[quiet] is None


def test_a_placed_session_sits_on_the_first_of_the_callers_canvases_it_names() -> None:
    mine, other = uuid.uuid4(), uuid.uuid4()
    places = _Places(workspace={mine: None})

    def placed(*labels: str) -> uuid.UUID | None:
        return _placed(cast("Record", {"labels": list(labels)}), places=places)

    assert placed("git:o@main", "canvas:not-a-uuid", f"canvas:{other}") is None
    assert placed(f"canvas:{other}", "canvas:bad", f"canvas:{mine}") == mine
    assert _placed(cast("Record", {"labels": None}), places=places) is None


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_campaign_sessions_name_their_issues_and_each_issue_its_parents(
    store: Store,
) -> None:
    workspace = await _issue(store, title="ARC3", labels=["workspace"])
    meta = await _issue(store, title="meta-013")
    campaign = await _issue(store, title="meta-013 E1")
    await _edge(store, child=campaign, kind="narrows", parent=meta)
    await _edge(store, child=campaign, kind="produced_by", parent=meta)
    await _edge(store, child=campaign, kind="produced_by", parent=workspace)
    lead = await _session(store)
    worker = await _session(store)
    await _edge(store, child=lead, kind="produced_by", parent=meta)
    await _edge(store, child=worker, kind="produced_by", parent=campaign)
    await _edge(store, child=worker, kind="produced_by", parent=workspace)

    listed = await _list(store)

    produced = {each.id: each.produced_by for each in listed.sessions}
    assert (produced[lead], produced[worker]) == ([meta], [campaign])
    assert [(each.id, each.parent_ids) for each in listed.issues] == [
        (meta, []),
        (campaign, [meta]),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("predicate", ["TRUE", "FALSE"])
async def test_own_session_listing_joins_places_issues_and_liveness_without_a_database(
    monkeypatch: pytest.MonkeyPatch,
    predicate: str,
) -> None:
    chat, placed, foreign, overflow = (uuid.uuid4() for _ in range(4))
    conversation, placed_canvas, issue, parent = (uuid.uuid4() for _ in range(4))
    engine = FakeEngine()
    rows = [
        _listing_row(chat, chat=wire_science_chat.chat_session_id(conversation)),
        _listing_row(
            placed,
            labels=[
                "git:main",
                "canvas:invalid",
                f"canvas:{uuid.uuid4()}",
                f"canvas:{placed_canvas}",
            ],
        ),
        _listing_row(foreign, labels=["canvas:invalid", f"canvas:{uuid.uuid4()}"]),
        _listing_row(overflow),
    ]
    engine.conn.fetch.side_effect = [
        rows,
        [{"from_id": chat, "to_id": issue}, {"from_id": placed, "to_id": issue}],
        [
            {
                "id": parent,
                "seq": 1,
                "title": "Meta",
                "status": "active",
                "parents": [],
            },
            {
                "id": issue,
                "seq": 2,
                "title": "Work",
                "status": "complete",
                "parents": [parent],
            },
        ],
    ]
    line = LastLine(author=None, text="Done")
    lines = AsyncMock(
        return_value={
            chat: SessionLines(goal="Ship", first_line="Please fix", last_line=line),
        },
    )
    monkeypatch.setattr(session_list, "session_lines", lines)
    policy = RecordingPolicy()
    monkeypatch.setattr(RecordingPolicy, "read_filter", Mock(return_value=predicate))
    relay = SessionRelay()
    async with attached_process(relay, placed, host="old-box"):
        pass
    before = datetime.now(UTC)

    async with attached_process(relay, chat, host="live-box"):
        listed = await list_own_sessions(
            cast("DatabaseEngine", engine),
            email=_EMAIL,
            reader=_OPEN,
            relay=relay,
            days=2,
            limit=3,
            policy=policy,
            principal=Principal(email=_EMAIL, role="viewer"),
        )

    assert listed.more
    assert [each.id for each in listed.sessions] == [chat, placed, foreign]
    first, second, third = listed.sessions
    assert first.conversation_id == conversation
    assert (first.goal, first.first_line, first.last_line) == (
        "Ship",
        "Please fix",
        line,
    )
    assert (first.live, first.host) == (True, "live-box")
    assert second.produced_by == [issue]
    assert (second.live, second.host) == (False, "old-box")
    assert (third.canvas_id, third.workspace_id, third.host) == (None, None, None)
    assert (third.goal, third.first_line, third.last_line, third.produced_by) == (
        None,
        None,
        None,
        [],
    )
    assert [(each.id, each.parent_ids) for each in listed.issues] == [
        (parent, []),
        (issue, [parent]),
    ]
    lines.assert_awaited_once_with(
        engine.conn,
        session_ids=[chat, placed, foreign],
        account=_EMAIL,
    )
    calls = engine.conn.fetch.await_args_list
    recent = calls[0]
    produced, issues = calls[-2:]
    assert recent.args[1] == _EMAIL
    since = recent.args[2]
    assert isinstance(since, datetime)
    assert before - timedelta(days=2) <= since <= datetime.now(UTC) - timedelta(days=2)
    assert recent.args[3] == 4
    assert str(recent.args[0]).endswith(" ORDER BY active DESC, s.id DESC LIMIT $3")
    # The audience test is the session row's, ``s``: no session the caller does not
    # read is listed.
    assert "s.agentsession_audience" in str(recent.args[0])
    assert "lower(s.account)" in str(recent.args[0])
    # The activity is the session row's own column: no session's records are read.
    assert "coalesce(s.last_turn_at, s.created) AS active" in str(recent.args[0])
    assert "session_records" not in str(recent.args[0])
    assert produced.args[1:] == ([chat, placed, foreign],)
    assert issues.args[1:] == ([issue],)
    for call in (produced, issues):
        assert (
            "EXISTS (SELECT 1 FROM inquiries readable_inquiry" in str(call.args[0])
        ) == (predicate == "FALSE")
        assert "ARRAY['workspace']" in str(call.args[0])


@pytest.mark.asyncio
async def test_no_matching_sessions_returns_empty_lists_without_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = FakeEngine()
    monkeypatch.setattr(session_list, "session_lines", AsyncMock(return_value={}))
    listed = await list_own_sessions(
        cast("DatabaseEngine", engine),
        email=_EMAIL,
        reader=_OPEN,
        relay=SessionRelay(),
        days=1,
        limit=1,
    )
    assert listed == SessionList(sessions=[], issues=[], more=False)


def _listing_row(
    session_id: uuid.UUID,
    *,
    chat: str | None = None,
    labels: Sequence[str] = (),
) -> dict[str, object]:
    return {
        "id": session_id,
        "seq": 1,
        "title": "Session",
        "status": "active",
        "cli": "claude",
        "created": _NOW,
        "ended": None,
        "active": _NOW,
        "chat": chat,
        "labels": list(labels),
    }


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
