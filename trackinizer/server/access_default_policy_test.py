"""The access-policy seam: today's rules by default, and every call it makes.

With no addon installed and no access setting, each write the policy guards
answers exactly as it did before the seam existed. A recording policy then shows
that each seam point is called once, inside the right request, about the right
resource.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, cast

import asyncio
import uuid

from treekle import from_plain, json_loads

import httpx2
import pytest
import pytest_asyncio

from trackinizer.addons.deployment import Deployment
from trackinizer.conftest import FakeEngine
from trackinizer.server.access_policy import (
    AccessDeniedError,
    ChangePings,
    DefaultPolicy,
    Principal,
    Resource,
)
from trackinizer.server.api.app import app
from trackinizer.server.api.conftest import (
    TEST_API_KEY_ID,
    TEST_USER_EMAIL,
    TEST_USER_ID,
    clear_identity_override,
    install_identity,
    make_test_identity,
    patch_state,
)
from trackinizer.server.api.session_identity import request_principal
from trackinizer.server.api.session_test_support import (
    OTHER_EMAIL,
    OTHER_USER_ID,
    seed_accounts,
)
from trackinizer.server.auth import (
    BOOTSTRAP_ADMIN_ENV,
    BOOTSTRAP_TOKEN_FILE_ENV,
    bootstrap_admin,
    seed_no_auth_user,
)
from trackinizer.server.notify import iter_sse_events
from trackinizer.server.store.core import Store
from trackinizer.types.errors import ConflictError
from trackinizer.wire.bodies import SubmitIssue


if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from fastapi import Request

    from trackinizer.lib.postgres import Conn, DatabaseEngine, PGliteEngine
    from trackinizer.server.access_policy import AccessPolicy, Action, ResourceKind
    from trackinizer.server.auth import Role


type _Client = tuple[httpx2.AsyncClient, Store]

pytestmark = [pytest.mark.db_pglite, pytest.mark.asyncio(loop_scope="session")]

ADA: Final = TEST_USER_EMAIL
BOB: Final = OTHER_EMAIL
VIEWER: Final = "viewer@example.com"
VIEWER_ID: Final = uuid.UUID("88888888-8888-8888-8888-888888888888")
VIEWER_KEY: Final = uuid.UUID("99999999-9999-9999-9999-999999999999")
ROOT: Final = "root@example.com"
ROOT_ID: Final = uuid.UUID("77777777-7777-7777-7777-777777777777")
GROUPS: Final = frozenset({"g1"})


@dataclass(slots=True, kw_only=True)
class _RecordingPolicy:
    """Allows everything a default policy allows, and records each call."""

    calls: list[tuple[str, object]] = field(default_factory=list)
    deny_writes: bool = False
    refuse_states: bool = False
    hide_reads: bool = False
    refuse_purges: bool = False
    refuse_rows: frozenset[str] = frozenset()
    """The resource ids ``check`` refuses, whatever ``deny_writes`` says."""

    note_transactions: bool = False
    """Whether ``check`` notes its transaction's id, which assigns it one."""

    checked_in: list[str] = field(default_factory=list)
    """The transaction id each ``check`` ran in, when it notes them."""

    async def groups(self, conn: Conn, principal: Principal) -> frozenset[str]:
        del conn
        self.calls.append(("groups", principal.email))
        return GROUPS

    def read_filter(
        self,
        kind: ResourceKind,
        alias: str,
        *,
        params: list[object],
        principal: Principal,
    ) -> str:
        del kind, alias, params, principal
        self.calls.append(("read_filter", None))
        return "FALSE" if self.hide_reads else "TRUE"

    async def check(
        self,
        conn: Conn,
        *,
        principal: Principal,
        resource: Resource,
        action: Action,
    ) -> None:
        self.calls.append(("check", (principal, resource, action)))
        if self.note_transactions:
            noted = await conn.fetchval("SELECT pg_current_xact_id()::text")
            self.checked_in.append(from_plain(noted, str))
        if self.deny_writes or resource.id in self.refuse_rows:
            raise AccessDeniedError("The row's write grant excludes the caller.")

    async def on_create(
        self,
        conn: Conn,
        *,
        principal: Principal | None,
        resource: Resource,
    ) -> None:
        del conn
        self.calls.append(("on_create", (principal, resource)))

    async def prepare_account_change(self, conn: Conn, *, resource: Resource) -> None:
        del conn
        self.calls.append(("prepare_account_change", resource))

    async def validate(self, conn: Conn, *, resource: Resource) -> None:
        del conn
        self.calls.append(("validate", resource))
        if self.refuse_states:
            raise ConflictError("The new account may not hold the row.")

    async def on_user(self, conn: Conn, *, email: str, role: Role) -> None:
        del conn
        self.calls.append(("on_user", (email, role)))

    async def prepare_audience_change(self, conn: Conn) -> None:
        del conn
        self.calls.append(("prepare_audience_change", None))

    async def on_audience(
        self,
        conn: Conn,
        *,
        principal: Principal | None,
        resource: Resource,
    ) -> None:
        del conn
        self.calls.append(("on_audience", (principal, resource)))

    async def on_purge(
        self,
        conn: Conn,
        *,
        resource: Resource,
        actor: str,
        api_key_id: uuid.UUID | None,
    ) -> None:
        # Asked inside the purge's transaction: the row is still there to forget.
        present = await conn.fetchval(
            "SELECT count(*) FROM inquiries WHERE id = $1",
            uuid.UUID(resource.id),
        )
        self.calls.append(("on_purge", (resource, actor, api_key_id, present)))
        if self.refuse_purges:
            raise ConflictError("The grants could not be forgotten.")

    def of(self, name: str) -> list[object]:
        """Return the recorded arguments of every call to ``name``, in order."""
        return [args for called, args in self.calls if called == name]

    def of_create(self) -> list[tuple[Principal | None, Resource]]:
        """Return who each ``on_create`` named, with the resource, in order."""
        return [
            cast("tuple[Principal | None, Resource]", args)
            for called, args in self.calls
            if called == "on_create"
        ]


@pytest_asyncio.fixture(loop_scope="session")
async def served(
    pglite_db: PGliteEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Client]:
    """Serve the whole app over a fresh store built as a site with no addon is."""
    async for client in _serve(
        pglite_db,
        monkeypatch,
        policy=Deployment.Config().make().access_policy,
    ):
        yield client


@pytest_asyncio.fixture(loop_scope="session")
async def recorded(
    pglite_db: PGliteEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[httpx2.AsyncClient, Store, _RecordingPolicy]]:
    """Serve the whole app over a fresh store whose policy records each call."""
    policy = _RecordingPolicy()
    async for client, store in _serve(pglite_db, monkeypatch, policy=policy):
        yield client, store, policy


# -- Parity: no addon, no env, every case answers as it did before the seam. ---


async def test_a_site_with_no_addon_asks_the_default_policy(served: _Client) -> None:
    _, store = served
    assert store.access_policy == DefaultPolicy()


async def test_a_writer_edits_another_writers_row(served: _Client) -> None:
    client, _ = served
    _as(ADA)
    row = await _issue(client, "Ada's row")

    _as(BOB, user_id=OTHER_USER_ID)
    edited = await client.put(
        f"/api/inquiries/{row}/description",
        json={"value": "Bob was here."},
    )

    assert edited.status_code == 200, edited.text


async def test_an_admin_edits_a_viewers_session(served: _Client) -> None:
    client, _ = served
    session = await _viewer_session(client)

    _as(ROOT, user_id=ROOT_ID, role="admin")
    edited = await client.put(
        f"/api/inquiries/{session}/title",
        json={"value": "Renamed by an admin"},
    )

    assert edited.status_code == 200, edited.text


async def test_a_viewer_starts_a_session(served: _Client) -> None:
    client, _ = served
    _as(VIEWER, user_id=VIEWER_ID, api_key_id=VIEWER_KEY, role="viewer")

    started = await client.post("/api/sessions/start", json={"cli": "codex"})

    assert started.status_code == 201, started.text


async def test_a_writer_reassigns_a_rows_account_to_a_viewer(served: _Client) -> None:
    client, _ = served
    _as(ADA)
    row = await _issue(client, "Ada's row")

    moved = await client.put(f"/api/inquiries/{row}/account", json={"value": VIEWER})
    read = await client.get(f"/api/inquiries/{row}")

    assert moved.status_code == 200, moved.text
    assert json_loads(read.content, dict[str, object])["account"] == VIEWER


async def test_a_writer_links_measures_and_files_code_on_another_writers_rows(
    served: _Client,
) -> None:
    client, _ = served
    _as(ADA)
    rows = _Rows(
        source=await _issue(client, "Ada's source"),
        target=await _issue(client, "Ada's target"),
        experiment=await _experiment(client, "Ada's run"),
    )

    _as(BOB, user_id=OTHER_USER_ID)
    answers = await _row_writes(client, rows, owner=BOB)

    assert [answer.status_code for answer in answers] == [200] * 9, [
        answer.text for answer in answers
    ]


# -- Seam calls: each guarded point asks the policy once, about the right row. ---


async def test_each_guarded_write_asks_the_policy_once_about_its_row(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    client, _, policy = recorded
    _as(ADA)
    row = await _issue(client, "Ada's row")
    ada = Principal(email=ADA, role="writer", groups=GROUPS)
    resource = Resource(kind="inquiry", id=str(row), account=ADA)

    answers = [
        await client.put(f"/api/inquiries/{row}/description", json={"value": "d"}),
        await client.patch(
            f"/api/inquiries/{row}/labels",
            json={"op": "add", "value": "x"},
        ),
        await client.request("DELETE", f"/api/inquiries/{row}/description", json={}),
    ]
    _as(ROOT, user_id=ROOT_ID, role="admin")
    answers.append(
        await client.put(f"/api/admin/inquiries/{row}/lock", json={"locked": False}),
    )
    _as(ADA)
    answers.append(await client.request("DELETE", f"/api/inquiries/{row}", json={}))

    root = Principal(email=ROOT, role="admin", groups=GROUPS)
    assert [answer.status_code for answer in answers] == [200] * 5, [
        answer.text for answer in answers
    ]
    assert policy.of("on_create") == [(ada, resource)]
    assert policy.of("check") == [
        (ada, resource, "write"),
        (ada, resource, "write"),
        (ada, resource, "write"),
        (root, resource, "write"),
        (ada, resource, "write"),
    ]
    assert policy.of("groups") == [ADA, ADA, ADA, ADA, ROOT, ADA]
    assert policy.of("validate") == []
    # Each write's gate asks whether its row is readable, and a writer's lock check
    # asks again so that it names only a row the writer may read.
    assert policy.of("read_filter") == [None] * 9


async def test_a_refusal_is_a_403_and_writes_nothing(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    client, _, policy = recorded
    _as(ADA)
    row = await _issue(client, "Ada's row")
    policy.deny_writes = True

    refused = await client.put(
        f"/api/inquiries/{row}/description",
        json={"value": "denied"},
    )
    read = await client.get(f"/api/inquiries/{row}")

    assert refused.status_code == 403, refused.text
    assert json_loads(refused.content, dict[str, str]) == {
        "detail": "The row's write grant excludes the caller.",
    }
    assert json_loads(read.content, dict[str, object])["description"] is None


async def test_each_edge_metric_and_code_write_asks_the_policy_about_its_row(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    """An edge write asks about its source; a metric or code write about its record."""
    client, _, policy = recorded
    _as(ADA)
    rows = _Rows(
        source=await _issue(client, "Ada's source"),
        target=await _issue(client, "Ada's target"),
        experiment=await _experiment(client, "Ada's run"),
    )
    policy.calls.clear()

    answers = await _row_writes(client, rows, owner=ADA)

    ada = Principal(email=ADA, role="writer", groups=GROUPS)
    source, target, experiment = (
        Resource(kind="inquiry", id=str(row), account=ADA)
        for row in (rows.source, rows.target, rows.experiment)
    )
    assert [answer.status_code for answer in answers] == [200] * 9, [
        answer.text for answer in answers
    ]
    assert policy.of("check") == [
        *[(ada, source, "write")] * 5,
        # The batch asks of its source before any edge, then again in the edge's.
        *[(ada, target, "write")] * 2,
        *[(ada, experiment, "write")] * 2,
        (ada, source, "write"),
    ]


async def test_each_guarded_write_is_asked_inside_the_transaction_that_writes(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    """A check in a transaction of its own answers for a grant the write may outlive."""
    client, store, policy = recorded
    _as(ADA)
    rows = _Rows(
        source=await _issue(client, "Ada's source"),
        target=await _issue(client, "Ada's target"),
        experiment=await _experiment(client, "Ada's run"),
    )
    row = await _issue(client, "Ada's row")
    policy.note_transactions = True

    answers = [
        *await _row_writes(client, rows, owner=ADA),
        await client.put(f"/api/inquiries/{row}/description", json={"value": "d"}),
        await client.patch(
            f"/api/inquiries/{row}/labels",
            json={"op": "add", "value": "x"},
        ),
        await client.request("DELETE", f"/api/inquiries/{row}/description", json={}),
        await client.request("DELETE", f"/api/inquiries/{row}", json={}),
    ]

    assert [answer.status_code for answer in answers] == [200] * 13, [
        answer.text for answer in answers
    ]
    async with store.engine.acquire() as conn:
        wrote = [
            from_plain(
                await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM change_log WHERE xmin::text = $1) "
                    "OR EXISTS (SELECT 1 FROM experiment_metrics WHERE xmin::text = $1) "
                    "OR EXISTS (SELECT 1 FROM code_snapshots WHERE xmin::text = $1)",
                    checked,
                ),
                bool,
            )
            for checked in policy.checked_in
        ]
    # The batch's check of every source, before any edge, writes nothing itself.
    assert wrote == [True] * 5 + [False] + [True] * 8


async def test_a_batch_with_one_refused_source_writes_no_edge(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    """Every source is asked before the first edge, as each edge's write asks again."""
    client, store, policy = recorded
    _as(ADA)
    allowed, refused, target = [
        await _issue(client, title) for title in ("allowed", "refused", "target")
    ]
    policy.refuse_rows = frozenset({str(refused)})

    answer = await client.post(
        "/api/edges/batch",
        json={
            "items": [
                {"from_id": str(source), "to_id": str(target), "edge_kind": "narrows"}
                for source in (allowed, refused)
            ],
        },
    )

    assert answer.status_code == 403, answer.text
    async with store.engine.acquire() as conn:
        written = await conn.fetchval(
            "SELECT count(*) FROM edges WHERE from_id = ANY($1)",
            [allowed, refused],
        )
    assert written == 0


async def test_a_refused_edge_metric_or_code_write_is_a_403_and_writes_nothing(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    client, store, policy = recorded
    _as(ADA)
    rows = _Rows(
        source=await _issue(client, "Ada's source"),
        target=await _issue(client, "Ada's target"),
        experiment=await _experiment(client, "Ada's run"),
    )
    policy.deny_writes = True

    answers = await _row_writes(client, rows, owner=ADA)

    assert [answer.status_code for answer in answers] == [403] * 9, [
        answer.text for answer in answers
    ]
    async with store.engine.acquire() as conn:
        written = await conn.fetchrow(
            "SELECT (SELECT count(*) FROM edges WHERE from_id = ANY($1)) AS edges, "
            "(SELECT count(*) FROM experiment_metrics WHERE experiment_id = $2) "
            "AS metrics, (SELECT count(*) FROM code_snapshots WHERE record_id = $3) "
            "AS snapshots",
            [rows.source, rows.target],
            rows.experiment,
            rows.source,
        )
    assert written is not None
    assert dict(written) == {"edges": 0, "metrics": 0, "snapshots": 0}


async def test_a_viewer_hears_of_a_change_only_to_a_row_they_read(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    """A purged row is heard of by everyone: no grant is left to ask, and a page
    showing it must drop it.
    """
    client, store, policy = recorded
    _as(ADA)
    row = await _issue(client, "Ada's row")
    gone = uuid.uuid4()
    ada = Principal(email=ADA, role="writer", groups=GROUPS)

    shown = [await _hears(store, policy, ada, subject) for subject in (row, gone)]
    policy.hide_reads = True
    hidden = [await _hears(store, policy, ada, subject) for subject in (row, gone)]

    assert (shown, hidden) == ([True, True], [False, True])


async def test_a_site_with_no_addon_hears_of_every_change(served: _Client) -> None:
    client, store = served
    _as(ADA)
    row = await _issue(client, "Ada's row")

    heard = await _hears(
        store,
        store.access_policy,
        Principal(email=BOB, role="writer"),
        row,
    )

    assert heard


async def test_with_no_addon_a_stream_hears_of_a_row_from_no_chat_unasked(
    served: _Client,
) -> None:
    """Its ping says no chat filed it, so the stream asks the database nothing."""
    client, store = served
    asked = FakeEngine()
    asked.conn.fetchval.return_value = True
    stream = iter_sse_events(
        store.engine,
        hears=ChangePings(
            engine=cast("DatabaseEngine", asked),
            policy=store.access_policy,
            principal=Principal(email=BOB, role="writer"),
            transcripts=_no_transcript,
        ).hears,
    )
    try:
        assert await anext(stream) == b": open\n\n"
        _as(ADA)
        row = await _issue(client, "Ada's row")
        async with asyncio.timeout(10):
            frame = await anext(stream)
    finally:
        await stream.aclose()

    assert frame == f'data: {{"id": "{row}"}}\n\n'.encode()
    assert asked.conn.fetchval.await_count == 0


async def test_a_purge_tells_the_policy_inside_its_transaction(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    """A refusal there rolls the purge back with it."""
    client, _, policy = recorded
    _as(ADA)
    kept = await _issue(client, "Ada's kept row")
    purged = await _issue(client, "Ada's purged row")

    policy.refuse_purges = True
    refused = await client.request("DELETE", f"/api/inquiries/{kept}", json={})
    still = await client.get(f"/api/inquiries/{kept}")
    policy.refuse_purges = False
    done = await client.request("DELETE", f"/api/inquiries/{purged}", json={})
    gone = await client.get(f"/api/inquiries/{purged}")

    assert (refused.status_code, still.status_code) == (409, 200), refused.text
    assert (done.status_code, gone.status_code) == (200, 404), done.text
    assert policy.of("on_purge") == [
        (Resource(kind="inquiry", id=str(row)), ADA, None, 1) for row in (kept, purged)
    ]


async def test_a_hidden_row_reads_by_seq_as_an_absent_one(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    client, store, policy = recorded
    _as(ADA)
    row = await store.get_inquiry(await _issue(client, "Ada's row"))
    assert row is not None
    policy.hide_reads = True

    hidden = await client.get(f"/api/inquiries/Issue/{row.seq}")
    absent = await client.get(f"/api/inquiries/Issue/{row.seq + 1}")

    assert (hidden.status_code, absent.status_code) == (404, 404), hidden.text
    assert json_loads(hidden.content, dict[str, str]) == {
        "detail": f"Issue#{row.seq} not found",
    }
    assert json_loads(absent.content, dict[str, str]) == {
        "detail": f"Issue#{row.seq + 1} not found",
    }


async def test_an_account_move_is_validated_in_its_transaction(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    client, _, policy = recorded
    _as(ADA)
    row = await _issue(client, "Ada's row")

    policy.refuse_states = True
    refused = await client.put(f"/api/inquiries/{row}/account", json={"value": VIEWER})
    kept = await client.get(f"/api/inquiries/{row}")
    policy.refuse_states = False
    moved = await client.put(f"/api/inquiries/{row}/account", json={"value": BOB})
    read = await client.get(f"/api/inquiries/{row}")

    assert (refused.status_code, moved.status_code) == (409, 200), refused.text
    expected = [
        Resource(kind="inquiry", id=str(row), account=VIEWER),
        Resource(kind="inquiry", id=str(row), account=BOB),
    ]
    assert policy.of("prepare_account_change") == expected
    assert policy.of("validate") == expected
    assert json_loads(kept.content, dict[str, object])["account"] == ADA
    assert json_loads(read.content, dict[str, object])["account"] == BOB


async def test_every_new_row_is_created_with_the_policy(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    """A route's create names its caller; the system's names no one."""
    client, store, policy = recorded
    _as(ADA)
    batch = await client.post(
        "/api/inquiries/batch",
        json={
            "items": [
                {"kind": "Issue", "title": title, "idempotency_key": str(uuid.uuid4())}
                for title in ("one", "two")
            ],
        },
    )
    _as(VIEWER, user_id=VIEWER_ID, api_key_id=VIEWER_KEY, role="viewer")
    started = await client.post("/api/sessions/start", json={"cli": "codex"})
    system = await store.submit_issue(SubmitIssue(title="system", account=ADA))

    ids = json_loads(batch.content, dict[str, list[str]])["ids"]
    session = _created_id(started)
    ada = Principal(email=ADA, role="writer", groups=GROUPS)
    viewer = Principal(
        email=VIEWER,
        role="viewer",
        groups=GROUPS,
        api_key_id=VIEWER_KEY,
    )
    assert policy.of("on_create") == [
        (ada, Resource(kind="inquiry", id=ids[0], account=ADA)),
        (ada, Resource(kind="inquiry", id=ids[1], account=ADA)),
        (viewer, Resource(kind="inquiry", id=session, account=VIEWER)),
        (None, Resource(kind="inquiry", id=str(system), account=ADA)),
    ]


async def test_a_workspace_a_default_and_a_chat_are_created_by_their_caller(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    """A browser's workspace, the default a new canvas files into, and a chat's
    session each name the browser's person; none is the system's.
    """
    client, _, policy = recorded
    _as(ADA)
    made = await client.post("/api/workspaces", json={"title": "Lab"})
    canvas = await client.post("/api/canvases/new", json={})
    canvas_id = json_loads(canvas.content, dict[str, object])["id"]
    chat = await client.post(
        "/api/chats",
        json={"canvas_id": canvas_id},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )

    assert [made.status_code, canvas.status_code, chat.status_code] == [200] * 3, [
        made.text,
        canvas.text,
        chat.text,
    ]
    creators = [principal for principal, _ in policy.of_create()]
    assert creators == [Principal(email=ADA, role="writer", groups=GROUPS)] * 3


async def test_every_audience_move_tells_the_policy_who_made_it(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    """A hide, a show and a private resume each tell it once; asking again moves none.

    Each lets the policy lock first, before core locks the session.
    """
    client, _, policy = recorded
    _as(VIEWER, user_id=VIEWER_ID, api_key_id=VIEWER_KEY, role="viewer")
    run = {"cli": "codex", "cli_session_id": "run-1"}
    started = await client.post("/api/sessions/start", json=run)
    session = _created_id(started)
    path = f"/api/sessions/{session}/audience"

    answers = [
        await client.post(path, json={"audience": "private"}),
        await client.post(path, json={"audience": "private"}),
        await client.post(path, json={"audience": "open"}),
        await client.post("/api/sessions/start", json={**run, "private": True}),
    ]

    viewer = Principal(
        email=VIEWER,
        role="viewer",
        groups=GROUPS,
        api_key_id=VIEWER_KEY,
    )
    assert started.status_code == 201, started.text
    assert [answer.status_code for answer in answers] == [200, 200, 200, 201], [
        answer.text for answer in answers
    ]
    assert (
        policy.of("on_audience")
        == [(viewer, Resource(kind="session", id=session, account=VIEWER))] * 3
    )
    prepare, hear = "prepare_audience_change", "on_audience"
    assert [name for name, _ in policy.calls if name in {prepare, hear}] == [
        *(prepare, hear),
        prepare,
        *(prepare, hear),
        *(prepare, hear),
    ]


async def test_every_users_insert_and_role_change_tells_the_policy(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, store, policy = recorded
    _as(ROOT, user_id=ROOT_ID, role="admin")
    promoted = await client.put(
        f"/api/admin/users/{VIEWER_ID}/role",
        json={"role": "writer"},
    )
    created = await client.post(
        "/api/admin/service-accounts",
        json={"name": "indexer", "role": "viewer"},
    )
    async with store.engine.acquire() as conn:
        await seed_no_auth_user(conn, policy=policy)
        await seed_no_auth_user(conn, policy=policy)
        # The bootstrap seeds its admin only into a database with no user.
        await conn.execute("TRUNCATE users CASCADE")
    monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "first@example.com")
    monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(tmp_path / "token"))
    await store.bootstrap()
    async with store.engine.acquire() as conn:
        await bootstrap_admin(conn, policy=policy)

    assert (promoted.status_code, created.status_code) == (200, 201), created.text
    assert policy.of("on_user") == [
        (VIEWER, "writer"),
        ("indexer@service.invalid", "viewer"),
        ("no-auth@localhost", "admin"),
        ("first@example.com", "admin"),
    ]


async def test_a_request_asks_the_policy_for_its_groups_once(
    recorded: tuple[httpx2.AsyncClient, Store, _RecordingPolicy],
) -> None:
    _, store, policy = recorded
    request = cast(
        "Request",
        SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(store=store)),
            state=SimpleNamespace(),
        ),
    )
    identity = make_test_identity(email="Ada@Example.com")

    first = await request_principal(request, identity)
    second = await request_principal(request, identity)

    assert first is second
    assert first == Principal(
        email="ada@example.com",
        role="writer",
        groups=GROUPS,
        api_key_id=TEST_API_KEY_ID,
    )
    assert policy.of("groups") == ["ada@example.com"]


async def _serve(
    engine: PGliteEngine,
    monkeypatch: pytest.MonkeyPatch,
    *,
    policy: AccessPolicy,
) -> AsyncIterator[_Client]:
    """Serve the app over a fresh store asking ``policy``, with everyone seeded."""
    store = Store(engine, access_policy=policy)
    await _seed_people(store)
    for name, value in (("engine", engine), ("store", store)):
        patch_state(monkeypatch, name, value)
    transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx2.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            yield client, store
    finally:
        clear_identity_override()


async def _seed_people(store: Store) -> None:
    """Seed Ada, Bob and the assistant as writers, a viewer with a key, and an admin."""
    await seed_accounts(store)
    async with store.engine.acquire() as conn:
        for user_id, email, role in (
            (VIEWER_ID, VIEWER, "viewer"),
            (ROOT_ID, ROOT, "admin"),
        ):
            await conn.execute(
                "INSERT INTO users (id, email, name, role, status) "
                "VALUES ($1, $2, 'Test', $3, 'active')",
                user_id,
                email,
                role,
            )
        await conn.execute(
            "INSERT INTO api_keys (id, user_id, name, secret_hash, prefix, role) "
            "VALUES ($1, $2, 'agent', 'test-hash', 'trax_viewer', 'viewer')",
            VIEWER_KEY,
            VIEWER_ID,
        )


def _as(
    email: str,
    *,
    user_id: uuid.UUID = TEST_USER_ID,
    api_key_id: uuid.UUID | None = None,
    role: Role = "writer",
) -> None:
    """Act as ``email``: a signed-in browser, or its key when one is named."""
    install_identity(
        make_test_identity(
            user_id=user_id,
            api_key_id=api_key_id,
            email=email,
            role=role,
        ),
    )


async def _issue(client: httpx2.AsyncClient, title: str) -> uuid.UUID:
    """File an Issue as the installed caller; return its id."""
    made = await client.post("/api/inquiries/issue", json={"title": title})
    assert made.status_code == 201, made.text
    return uuid.UUID(json_loads(made.content, dict[str, str])["id"])


async def _viewer_session(client: httpx2.AsyncClient) -> str:
    """Open a session with the viewer's own key; return its id."""
    _as(VIEWER, user_id=VIEWER_ID, api_key_id=VIEWER_KEY, role="viewer")
    started = await client.post("/api/sessions/start", json={"cli": "codex"})
    assert started.status_code == 201, started.text
    return _created_id(started)


def _created_id(response: httpx2.Response) -> str:
    """Read the ``id`` a create's response names."""
    return from_plain(json_loads(response.content, dict[str, object])["id"], str)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Rows:
    """Two Issues an edge joins, and an Experiment metrics are logged to."""

    source: uuid.UUID
    target: uuid.UUID
    experiment: uuid.UUID


async def _hears(
    store: Store,
    policy: AccessPolicy,
    principal: Principal,
    subject: uuid.UUID,
) -> bool:
    """Ask the database afresh whether ``principal`` hears of a change to ``subject``."""
    return await ChangePings(
        engine=store.engine,
        policy=policy,
        principal=principal,
        transcripts=_no_transcript,
    ).hears(subject, None, True)


async def _no_transcript(session_id: uuid.UUID, audience: str) -> bool:
    """Hear no transcript: these tests ask of rows alone."""
    del session_id, audience
    return False


async def _experiment(client: httpx2.AsyncClient, title: str) -> uuid.UUID:
    """File an Experiment as the installed caller; return its id."""
    made = await client.post("/api/inquiries/experiment", json={"title": title})
    assert made.status_code == 201, made.text
    return uuid.UUID(json_loads(made.content, dict[str, str])["id"])


# Five edge writes from ``rows.source``, a batch edge from ``rows.target``, a metric log
# and a masked metric write to ``rows.experiment``, and a code snapshot of
# ``rows.source`` filed under ``owner``.
async def _row_writes(
    client: httpx2.AsyncClient,
    rows: _Rows,
    *,
    owner: str,
) -> list[httpx2.Response]:
    """Write every edge, metric and code route once, as the installed caller."""
    edge = f"/api/edges/{rows.source}/narrows/{rows.target}"
    metrics = f"/api/experiments/{rows.experiment}/metrics"
    return [
        await client.post(edge, json={}),
        await client.put(f"{edge}/note", json={"value": "n"}),
        await client.patch(f"{edge}/labels", json={"op": "add", "value": "x"}),
        await client.request("DELETE", f"{edge}/note", json={}),
        await client.request("DELETE", edge, json={}),
        await client.post(
            "/api/edges/batch",
            json={
                "items": [
                    {
                        "from_id": str(rows.target),
                        "to_id": str(rows.source),
                        "edge_kind": "narrows",
                    },
                ],
            },
        ),
        await client.post(
            metrics,
            json={"points": [{"key": "loss", "step": 0, "value": 1.0}]},
        ),
        await client.post(
            f"{metrics}/write",
            json={
                "masks": [
                    {"axis": "key", "op": "is", "value": "loss"},
                    {"axis": "step", "op": "is", "value": "1"},
                ],
                "write": 0.5,
            },
        ),
        await client.put(
            f"/api/code/records/{rows.source}/snapshot",
            json={
                "owner": owner,
                "private": False,
                "parent_record_id": None,
                "files": {},
            },
        ),
    ]


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
