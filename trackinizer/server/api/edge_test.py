"""Tests for ``/api/edges/<from>/<kind>/<to>`` routes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Final, cast, override
from unittest.mock import AsyncMock

import asyncio
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.routing import APIRoute
from treekle import from_plain, json_loads

import asyncpg
import pytest

from trackinizer.conftest import (
    FakeEngine,
    RecordingPolicy,
    executed_sql,
    make_store,
    new_uuid,
    queue_field_rows,
    set_field_row,
)
from trackinizer.server.access_policy import (
    AccessDeniedError,
    DefaultPolicy,
    Principal,
    Resource,
)
from trackinizer.server.api import edge, query
from trackinizer.server.api.app import app
from trackinizer.server.api.conftest import TEST_USER_EMAIL, make_test_identity
from trackinizer.server.api.edge import _edge_response, _set_edge_annotation
from trackinizer.server.notify import tx
from trackinizer.types.errors import ConflictError
from trackinizer.wire.bodies import FieldMutation, FieldOp, FieldSet
from trackinizer.wire.edge_bodies import CreateEdge, CreateEdgeBatch, CreateEdgeItem
from trackinizer.wire.json_types import MutableJSON


_ADA: Final = "ada@example.com"
"""Who holds every source row the policy is asked about; not the caller."""

_IDENTITY: Final = make_test_identity()
_CALLER: Final = Principal(email=TEST_USER_EMAIL, role="writer")
"""The caller as the request has already found them, so no test asks for groups."""


def test_edge_response_names_the_change_and_whether_the_edge_was_made() -> None:
    change = uuid.uuid4()
    assert _edge_response(None) == {"change_id": None, "created": False}
    assert _edge_response(change, created=True) == {
        "change_id": str(change),
        "created": True,
    }


def test_set_edge_annotation_rejects_unknown_field() -> None:
    """An unknown annotation field raises, not a silent labels-fallthrough.

    Drift defense: the if/elif ladder maps each ``edge_field_routes`` column
    to one ``set_edge_annotation`` kwarg; a new column with no branch must
    fail loudly rather than be written as ``labels``.
    """
    store, _engine = make_store()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            _set_edge_annotation(
                store,
                "weight",
                0.5,
                from_id=new_uuid(),
                to_id=new_uuid(),
                edge_kind="narrows",
                api_key_id=None,
                actor="u",
            ),
        )
    assert exc.value.status_code == 500
    assert "edge-annotation setter" in exc.value.detail


@pytest.mark.parametrize(
    ("field", "value"),
    [("priority", 2), ("note", "why"), ("valence", -0.5), ("labels", ["context"])],
)
def test_set_edge_annotation_writes_only_the_named_column(
    field: str,
    value: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _engine = make_store()
    change = uuid.uuid4()
    setter = AsyncMock(return_value=change)
    monkeypatch.setattr(store, "set_edge_annotation", setter)
    from_id, to_id = new_uuid(), new_uuid()

    result = asyncio.run(
        _set_edge_annotation(
            store,
            field,
            value,
            from_id=from_id,
            to_id=to_id,
            edge_kind="narrows",
            reason="r",
            api_key_id=None,
            actor="u",
        ),
    )

    assert result == change
    setter.assert_awaited_once_with(
        from_id=from_id,
        to_id=to_id,
        edge_kind="narrows",
        reason="r",
        api_key_id=None,
        actor="u",
        **{field: value},
    )


if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastapi.testclient import TestClient

    from trackinizer.lib.postgres import Conn, DatabaseEngine
    from trackinizer.server.access_policy import Action
    from trackinizer.server.store.core import Store
    from trackinizer.types.edges import Edge
    from trackinizer.types.inquiries import Inquiry, Issue


# Mirrors the column set selected by ``get_edge`` and the ``FOR UPDATE`` SELECT in
# ``set_edge_annotation`` / ``remove_edge``; the union of those two column sets is a
# superset, so one shape serves every edge read the mock has to satisfy.
def _edge_row(
    *,
    from_id: uuid.UUID,
    to_id: uuid.UUID,
    priority: int | None = None,
    note: str | None = "",
    valence: float | None = None,
    labels: list[str] | None = None,
) -> dict[str, object]:
    """One ``edges`` row as ``conn.fetchrow`` would return it."""
    return {
        "from_id": from_id,
        "from_kind": "Issue",
        "to_id": to_id,
        "to_kind": "Issue",
        "edge_kind": "narrows",
        "priority": priority,
        "note": note,
        "valence": valence,
        "labels": labels,
    }


async def _non_session_authz(target_id: uuid.UUID) -> tuple[str, uuid.UUID | None]:
    """Partial-store stand-in: every endpoint is a shared (non-session) row."""
    del target_id
    return ("Issue", None)


class _StubEdgeStore:
    """Base of the partial stores: the engine and policy the write gate reads."""

    def __init__(self) -> None:
        self.engine = FakeEngine()
        self.access_policy = DefaultPolicy()


class _PartialEdgeStore(_StubEdgeStore):
    def __init__(self) -> None:
        super().__init__()
        self.calls: int = 0

    async def session_authz(self, target_id: uuid.UUID) -> tuple[str, uuid.UUID | None]:
        del self
        return await _non_session_authz(target_id)

    async def add_edge(
        self,
        *,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_kind: Edge.Kind,
        priority: Issue.Priority | None = None,
        note: str = "",
        valence: float | None = None,
        labels: Sequence[str] = (),
        reason: str = "",
        api_key_id: uuid.UUID | None = None,
        actor: Inquiry.Actor,
    ) -> tuple[uuid.UUID | None, bool]:
        del from_id, to_id, edge_kind, priority, note, valence, labels, reason
        del api_key_id, actor
        self.calls += 1
        async with self.engine.acquire() as conn, tx(cast("Conn", conn)):
            if self.calls == 2:
                raise RuntimeError("boom")
            return uuid.uuid4(), True


class _RefusingEdgeStore(_PartialEdgeStore):
    """Edge store whose second write the access policy refuses, inside its write."""

    @override
    async def add_edge(
        self,
        *,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_kind: Edge.Kind,
        priority: Issue.Priority | None = None,
        note: str = "",
        valence: float | None = None,
        labels: Sequence[str] = (),
        reason: str = "",
        api_key_id: uuid.UUID | None = None,
        actor: Inquiry.Actor,
    ) -> tuple[uuid.UUID | None, bool]:
        del from_id, to_id, edge_kind, priority, note, valence, labels, reason
        del api_key_id, actor
        self.calls += 1
        async with self.engine.acquire() as conn, tx(cast("Conn", conn)):
            if self.calls == 2:
                raise AccessDeniedError("The row's write grant excludes the caller.")
            return uuid.uuid4(), True


class _ConflictEdgeStore(_StubEdgeStore):
    """Edge store whose ``add_edge`` raises a client-safe ConflictError.

    Edge creation is an upsert, so a duplicate no longer errors; but a cycle /
    self-loop / bad target kind still raises a ``ConflictError`` whose
    author-written message must reach the batch caller verbatim.
    """

    async def session_authz(self, target_id: uuid.UUID) -> tuple[str, uuid.UUID | None]:
        del self
        return await _non_session_authz(target_id)

    async def add_edge(
        self,
        *,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_kind: Edge.Kind,
        priority: Issue.Priority | None = None,
        note: str = "",
        valence: float | None = None,
        labels: Sequence[str] = (),
        reason: str = "",
        api_key_id: uuid.UUID | None = None,
        actor: Inquiry.Actor,
    ) -> tuple[uuid.UUID | None, bool]:
        del from_id, to_id, priority, note, valence, labels, reason, api_key_id, actor
        raise ConflictError(f"{edge_kind} edge would close a cycle")


class _LeakyEdgeStore(_StubEdgeStore):
    """Edge store whose ``add_edge`` raises a raw asyncpg violation.

    The DETAIL carries internal constraint / column names that must never
    reach the wire.
    """

    async def session_authz(self, target_id: uuid.UUID) -> tuple[str, uuid.UUID | None]:
        del self
        return await _non_session_authz(target_id)

    async def add_edge(
        self,
        *,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_kind: Edge.Kind,
        priority: Issue.Priority | None = None,
        note: str = "",
        valence: float | None = None,
        labels: Sequence[str] = (),
        reason: str = "",
        api_key_id: uuid.UUID | None = None,
        actor: Inquiry.Actor,
    ) -> tuple[uuid.UUID | None, bool]:
        del from_id, to_id, edge_kind, priority, note, valence, labels, reason
        del api_key_id, actor
        err = asyncpg.ForeignKeyViolationError(
            'insert violates foreign key "secret_constraint" on column from_id',
        )
        raise err


class TestCreate:
    @pytest.mark.asyncio
    async def test_create_edge(self) -> None:
        store, engine = make_store()
        # The write gate finds no unreadable endpoint and the policy no source row
        # to ask about; then ``add_edge``: lookup_kind(from) + insert_edge[
        # lookup_kind(to), cycle-check, INSERT RETURNING]. A ``proves`` citation
        # (Paper -> Belief) is the only edge family that carries a ``valence``.
        engine.conn.fetchval.side_effect = [
            None,
            None,
            "Paper",
            "Belief",
            False,
            new_uuid(),
        ]
        body = await edge.create_edge_route(
            new_uuid(),
            "proves",
            new_uuid(),
            CreateEdge(actor="u", note="load-bearing", valence=0.5),
            _edge_request(store),
            identity=_IDENTITY,
        )
        assert body["change_id"] is not None

    @pytest.mark.asyncio
    async def test_create_edge_bare_body(self) -> None:
        store, engine = make_store()
        engine.conn.fetchval.side_effect = [
            None,
            None,
            "Issue",
            "Issue",
            False,
            new_uuid(),
        ]
        body = await edge.create_edge_route(
            new_uuid(),
            "narrows",
            new_uuid(),
            CreateEdge(),
            _edge_request(store),
            identity=_IDENTITY,
        )
        assert body["change_id"] is not None


class TestBatch:
    @pytest.mark.asyncio
    async def test_create_edge_batch(self) -> None:
        store, engine = make_store()
        # The write gate over every endpoint, the policy's lookup of each source,
        # then two edges, each in its own transaction: the policy's lookup of its
        # source, lookup_kind(from) + lookup_kind(to) + cycle + INSERT RETURNING.
        engine.conn.fetchval.side_effect = [
            None,
            None,
            None,
            None,
            "Issue",
            "Issue",
            False,
            new_uuid(),  # First edge.
            None,
            "Issue",
            "Issue",
            False,
            new_uuid(),  # Second edge.
        ]
        answer = await edge.create_edge_batch_route(
            _batch(new_uuid(), new_uuid(), to_id=new_uuid()),
            _edge_request(store),
            _IDENTITY,
        )
        assert answer == {"ok": True, "items": [{"ok": True}, {"ok": True}]}

    @pytest.mark.asyncio
    async def test_a_refused_item_stops_the_batch_rather_than_failing(self) -> None:
        """The app answers it 403; the items before it stay written."""
        store = _RefusingEdgeStore()
        with pytest.raises(AccessDeniedError):
            await edge.create_edge_batch_route(
                _batch(new_uuid(), new_uuid(), new_uuid(), to_id=new_uuid()),
                _edge_request(cast("Store", store)),
                _IDENTITY,
            )
        assert store.calls == 2

    def test_create_edge_batch_reports_partial_success(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        app.state.store = _PartialEdgeStore()
        r = client.post(
            "/api/edges/batch",
            json={
                "items": [
                    {
                        "from_id": str(new_uuid()),
                        "to_id": str(new_uuid()),
                        "edge_kind": "narrows",
                        "actor": "u",
                    },
                    {
                        "from_id": str(new_uuid()),
                        "to_id": str(new_uuid()),
                        "edge_kind": "narrows",
                        "actor": "u",
                    },
                    {
                        "from_id": str(new_uuid()),
                        "to_id": str(new_uuid()),
                        "edge_kind": "narrows",
                        "actor": "u",
                    },
                ],
            },
        )
        assert r.status_code == 200
        assert r.json() == {
            "ok": False,
            "items": [
                {"ok": True},
                # The raw exception message is replaced with a generic,
                # leak-free message (API-11): only ConflictError-family
                # carries an author-written, client-safe string.
                {"ok": False, "error": "edge could not be created", "index": 1},
                {"ok": False, "error": "skipped after earlier failure", "index": 2},
            ],
        }
        # Fail-stop: item[0] was attempted (and, on a real store, committed
        # in its own tx) before item[1] failed; item[2] was never attempted.
        store = app.state.store
        assert store.calls == 2

    def test_edge_batch_conflict_error_message_is_preserved(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        # A ConflictError (e.g. a cycle / self-loop) carries an author-written,
        # client-safe message, so it is surfaced verbatim rather than replaced
        # by the generic fallback.
        client, _store, _engine = route_client
        app.state.store = _ConflictEdgeStore()
        r = client.post(
            "/api/edges/batch",
            json={
                "items": [
                    {
                        "from_id": str(new_uuid()),
                        "to_id": str(new_uuid()),
                        "edge_kind": "narrows",
                        "actor": "u",
                    },
                ],
            },
        )
        assert r.status_code == 200
        body = from_plain(r.json(), dict[str, object])
        items = from_plain(body["items"], list[dict[str, object]])
        item = items[0]
        assert item["error"] == "narrows edge would close a cycle"

    def test_edge_batch_does_not_leak_db_detail(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        # A raw asyncpg violation carries DETAIL (column/constraint names);
        # the batch response must not echo it. The error is the generic,
        # leak-free message instead.
        client, _store, _engine = route_client
        app.state.store = _LeakyEdgeStore()
        r = client.post(
            "/api/edges/batch",
            json={
                "items": [
                    {
                        "from_id": str(new_uuid()),
                        "to_id": str(new_uuid()),
                        "edge_kind": "narrows",
                        "actor": "u",
                    },
                ],
            },
        )
        assert r.status_code == 200
        response = json_loads(r.content, dict[str, object])
        items = from_plain(response["items"], list[dict[str, object]])
        item = items[0]
        error = from_plain(item["error"], str)
        assert error == "edge could not be created"
        assert "secret_constraint" not in error
        assert "from_id" not in error


class TestRead:
    def test_get_edge(self, route_client: tuple[TestClient, Store, FakeEngine]) -> None:
        client, _store, engine = route_client
        from_id, to_id = new_uuid(), new_uuid()
        set_field_row(
            engine.conn,
            _edge_row(
                from_id=from_id,
                to_id=to_id,
                priority=3,
                note="blocks deploy",
                valence=0.5,
                labels=["context"],
            ),
        )
        r = client.get(f"/api/edges/{from_id}/narrows/{to_id}")
        assert r.status_code == 200
        assert r.json() == {
            "from_id": str(from_id),
            "from_kind": "Issue",
            "to_id": str(to_id),
            "to_kind": "Issue",
            "edge_kind": "narrows",
            "priority": 3,
            "note": "blocks deploy",
            "valence": 0.5,
            "labels": ["context"],
        }

    def test_get_edge_missing(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, None)
        r = client.get(f"/api/edges/{new_uuid()}/narrows/{new_uuid()}")
        assert r.status_code == 404


class TestDelete:
    def test_delete_edge(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        from_id, to_id = new_uuid(), new_uuid()
        # ``remove_edge``: FOR UPDATE SELECT (fetchrow) then captured-edge
        # walk (fetch) then DELETE.
        set_field_row(engine.conn, _edge_row(from_id=from_id, to_id=to_id))
        engine.conn.fetch.return_value = list[dict[str, object]]()
        r = client.request(
            "DELETE",
            f"/api/edges/{from_id}/narrows/{to_id}",
            json={"actor": "u"},
        )
        body = json_loads(r.content, dict[str, object])
        assert r.status_code == 200
        assert "change_id" in body
        assert body["change_id"] is not None


class TestAnnotate:
    def test_put_scalar_field(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        from_id, to_id = new_uuid(), new_uuid()
        # ``set_edge_annotation`` does one FOR UPDATE fetchrow.
        set_field_row(engine.conn, _edge_row(from_id=from_id, to_id=to_id))
        r = client.put(
            f"/api/edges/{from_id}/narrows/{to_id}/note",
            json={"value": "contextual note", "actor": "u"},
        )
        body = json_loads(r.content, dict[str, object])
        assert r.status_code == 200
        assert "change_id" in body
        assert body["change_id"] is not None

    def test_put_labels_field(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        from_id, to_id = new_uuid(), new_uuid()
        set_field_row(engine.conn, _edge_row(from_id=from_id, to_id=to_id))
        r = client.put(
            f"/api/edges/{from_id}/narrows/{to_id}/labels",
            json={"value": ["context"], "actor": "u"},
        )
        body = json_loads(r.content, dict[str, object])
        assert r.status_code == 200
        assert "change_id" in body
        assert body["change_id"] is not None

    def test_delete_field_clears(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        from_id, to_id = new_uuid(), new_uuid()
        set_field_row(engine.conn, _edge_row(from_id=from_id, to_id=to_id, note="old"))
        r = client.request(
            "DELETE",
            f"/api/edges/{from_id}/narrows/{to_id}/note",
            json={"actor": "u"},
        )
        body = json_loads(r.content, dict[str, object])
        assert r.status_code == 200
        assert "change_id" in body
        assert body["change_id"] is not None

    def test_patch_labels_add(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        from_id, to_id = new_uuid(), new_uuid()
        # ``add_edge_label`` -> get_edge (fetchrow) then
        # set_edge_annotation (FOR UPDATE fetchrow).
        queue_field_rows(
            engine.conn,
            _edge_row(from_id=from_id, to_id=to_id, labels=[]),
            _edge_row(from_id=from_id, to_id=to_id, labels=[]),
        )
        r = client.patch(
            f"/api/edges/{from_id}/narrows/{to_id}/labels",
            json={"op": "add", "value": "context", "actor": "u"},
        )
        body = json_loads(r.content, dict[str, object])
        assert r.status_code == 200
        assert "change_id" in body
        assert body["change_id"] is not None

    def test_patch_labels_sub(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        from_id, to_id = new_uuid(), new_uuid()
        queue_field_rows(
            engine.conn,
            _edge_row(from_id=from_id, to_id=to_id, labels=["context"]),
            _edge_row(from_id=from_id, to_id=to_id, labels=["context"]),
        )
        r = client.patch(
            f"/api/edges/{from_id}/narrows/{to_id}/labels",
            json={"op": "sub", "value": "context", "actor": "u"},
        )
        body = json_loads(r.content, dict[str, object])
        assert r.status_code == 200
        assert "change_id" in body
        assert body["change_id"] is not None

    def test_patch_scalar_field_rejected(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        r = client.patch(
            f"/api/edges/{new_uuid()}/narrows/{new_uuid()}/note",
            json={"op": "add", "value": "x", "actor": "u"},
        )
        assert r.status_code == 405

    def test_put_unknown_field_rejected(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        r = client.put(
            f"/api/edges/{new_uuid()}/narrows/{new_uuid()}/bogus",
            json={"value": 1, "actor": "u"},
        )
        assert r.status_code == 404


class TestCoverageRoutesAndCli:
    @pytest.mark.asyncio
    async def test_edge_routes_and_by_seq_missing(self) -> None:
        store, engine = make_store()
        request = _edge_request(store)
        source_id = new_uuid()
        target_id = new_uuid()
        queue_field_rows(
            engine.conn,
            # GET /api/inquiries/Issue/999 -> seq lookup, not found.
            None,
            # PUT .../note: set_edge_annotation FOR UPDATE fetchrow.
            _edge_row(from_id=source_id, to_id=target_id),
        )
        # Each write's gate finds no unreadable endpoint and the policy no source
        # row; the POST's add_edge reads the two kinds, the cycle check and the
        # INSERT.
        engine.conn.fetchval.side_effect = [
            None,
            None,
            "Issue",
            "Issue",
            False,
            new_uuid(),
            None,
            None,
            None,
            None,
        ]
        # A missing short-ref is 404 (API-08/24), consistent with get_edge.
        with pytest.raises(HTTPException) as missing:
            await query.by_seq_route("Issue", 999, request, _IDENTITY)
        made = await edge.create_edge_route(
            source_id,
            "narrows",
            target_id,
            CreateEdge(),
            request,
            identity=_IDENTITY,
        )
        noted = await _edge_handler("set_edge_note_route")(
            source_id,
            "narrows",
            target_id,
            FieldSet[str](value="contextual note", actor="u"),
            request,
            identity=_IDENTITY,
        )
        set_field_row(engine.conn, _edge_row(from_id=source_id, to_id=target_id))
        engine.conn.fetch.return_value = list[dict[str, object]]()
        removed = await edge.delete_edge_route(
            source_id,
            "narrows",
            target_id,
            FieldMutation(actor="u"),
            request,
            identity=_IDENTITY,
        )
        assert missing.value.status_code == 404
        assert None not in (made["change_id"], noted["change_id"], removed["change_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [("priority", 10), ("priority", None), ("valence", 0.5), ("valence", None)],
)
async def test_scalar_edge_annotation_dispatch_preserves_value_and_audit(
    field: str,
    value: float | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _engine = make_store()
    change = new_uuid()
    setter = AsyncMock(return_value=change)
    monkeypatch.setattr(store, "set_edge_annotation", setter)
    source, target, key = new_uuid(), new_uuid(), new_uuid()
    result = await _set_edge_annotation(
        store,
        field,
        value,
        from_id=source,
        to_id=target,
        edge_kind="proves",
        reason="correct weight",
        api_key_id=key,
        actor="auditor",
    )
    assert result == change
    setter.assert_awaited_once_with(
        from_id=source,
        to_id=target,
        edge_kind="proves",
        reason="correct weight",
        api_key_id=key,
        actor="auditor",
        **{field: value},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deny", [False, True], ids=["allowed", "refused"])
@pytest.mark.parametrize("route", ["create", "note", "labels", "unset-note", "delete"])
async def test_each_edge_write_asks_the_policy_about_its_source_inside_its_write(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    deny: bool,
) -> None:
    """Of the source, first in the write's transaction, so a refusal writes nothing."""
    write = _EDGE_WRITES[route]
    store, engine = make_store()
    policy = RecordingPolicy(deny_writes=deny)
    store.access_policy = policy
    engine.conn.fetchval.return_value = _ADA
    written = AsyncMock(side_effect=partial(_written, store.engine, write.result))
    monkeypatch.setattr(edge, "require_writable", AsyncMock())
    monkeypatch.setattr(store, write.store_method, written)
    source, target = new_uuid(), new_uuid()

    if deny:
        with pytest.raises(AccessDeniedError):
            await write.call(_edge_request(store), source, target)
    else:
        await write.call(_edge_request(store), source, target)

    engine.conn.fetchval.assert_awaited_once_with(
        "SELECT account FROM inquiries WHERE id = $1",
        source,
    )
    assert policy.of("check") == [
        (_CALLER, Resource(kind="inquiry", id=str(source), account=_ADA), "write"),
    ]
    assert policy.sent == [["BEGIN"]]
    assert executed_sql(engine.conn) == (
        ["BEGIN", "ROLLBACK"] if deny else ["BEGIN", "UPDATE written", "COMMIT"]
    )


@pytest.mark.asyncio
async def test_a_batch_asks_of_every_source_first_then_inside_each_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first transaction only asks; each edge's own asks again before it writes."""
    store, engine = make_store()
    policy = RecordingPolicy()
    store.access_policy = policy
    engine.conn.fetchval.return_value = _ADA
    monkeypatch.setattr(edge, "require_writable", AsyncMock())
    monkeypatch.setattr(
        store,
        "add_edge",
        AsyncMock(side_effect=partial(_written, store.engine, (new_uuid(), True))),
    )
    first, second = new_uuid(), new_uuid()

    answer = await edge.create_edge_batch_route(
        _batch(first, second, to_id=new_uuid()),
        _edge_request(store),
        _IDENTITY,
    )

    assert answer == {"ok": True, "items": [{"ok": True}, {"ok": True}]}
    assert _asked(policy) == [first, second, first, second]
    assert policy.sent == [
        ["BEGIN"],
        ["BEGIN"],
        ["BEGIN", "COMMIT", "BEGIN"],
        ["BEGIN", "COMMIT", "BEGIN", "UPDATE written", "COMMIT", "BEGIN"],
    ]


@pytest.mark.asyncio
async def test_a_batch_with_one_refused_source_writes_no_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every source is asked before the first edge, so no edge is written."""
    first, second = new_uuid(), new_uuid()
    store, engine = make_store()
    policy = _RefusingRows(refused=frozenset({str(second)}))
    store.access_policy = policy
    engine.conn.fetchval.return_value = _ADA
    add = AsyncMock(side_effect=partial(_written, store.engine, (new_uuid(), True)))
    monkeypatch.setattr(edge, "require_writable", AsyncMock())
    monkeypatch.setattr(store, "add_edge", add)

    with pytest.raises(AccessDeniedError):
        await edge.create_edge_batch_route(
            _batch(first, second, to_id=new_uuid()),
            _edge_request(store),
            _IDENTITY,
        )

    add.assert_not_awaited()
    assert _asked(policy) == [first, second]
    assert executed_sql(engine.conn) == ["BEGIN", "ROLLBACK"]


@dataclass(slots=True, kw_only=True)
class _RefusingRows(RecordingPolicy):
    """Records every call, and refuses a write to each row ``refused`` names."""

    refused: frozenset[str] = frozenset()

    @override
    async def check(
        self,
        conn: Conn,
        *,
        principal: Principal,
        resource: Resource,
        action: Action,
    ) -> None:
        await super(_RefusingRows, self).check(
            conn,
            principal=principal,
            resource=resource,
            action=action,
        )
        if resource.id in self.refused:
            raise AccessDeniedError("The row's write grant excludes the caller.")


@dataclass(frozen=True, slots=True, kw_only=True)
class _EdgeWrite:
    """One edge route, called by source and target, and the store write it makes."""

    store_method: str
    result: object
    call: Callable[[Request, uuid.UUID, uuid.UUID], Awaitable[MutableJSON]]


def _edge_request(store: Store) -> Request:
    """Return a request serving ``store`` to a caller the request already found."""
    served = FastAPI()
    served.state.store = store
    request = Request({"type": "http", "app": served})
    request.state.access_principal = _CALLER
    return request


def _edge_handler(name: str) -> Callable[..., Awaitable[MutableJSON]]:
    """Return the edge router's handler ``name``, as its factory built it."""
    [found] = [
        route.endpoint
        for route in edge.router.routes
        if isinstance(route, APIRoute) and route.name == name
    ]
    return cast("Callable[..., Awaitable[MutableJSON]]", found)


def _batch(*sources: uuid.UUID, to_id: uuid.UUID) -> CreateEdgeBatch:
    """Return a batch of one ``narrows`` edge from each source to ``to_id``."""
    return CreateEdgeBatch(
        items=[
            CreateEdgeItem(from_id=source, to_id=to_id, edge_kind="narrows")
            for source in sources
        ],
    )


def _asked(policy: RecordingPolicy) -> list[uuid.UUID]:
    """Return the row each ``check`` asked about, in order."""
    return [
        uuid.UUID(cast("tuple[Principal, Resource, str]", args)[1].id)
        for args in policy.of("check")
    ]


async def _written(
    engine: DatabaseEngine,
    result: object,
    *args: object,
    **kwargs: object,
) -> object:
    """Write once in a transaction on ``engine``, as the store write it stands for."""
    del args, kwargs
    async with engine.acquire() as conn, tx(conn):
        await conn.execute("UPDATE written")
    return result


async def _create(
    request: Request,
    source: uuid.UUID,
    target: uuid.UUID,
) -> MutableJSON:
    return await edge.create_edge_route(
        source,
        "narrows",
        target,
        CreateEdge(),
        request,
        identity=_IDENTITY,
    )


async def _set_note(
    request: Request,
    source: uuid.UUID,
    target: uuid.UUID,
) -> MutableJSON:
    return await _edge_handler("set_edge_note_route")(
        source,
        "narrows",
        target,
        FieldSet[str](value="n"),
        request,
        identity=_IDENTITY,
    )


async def _add_label(
    request: Request,
    source: uuid.UUID,
    target: uuid.UUID,
) -> MutableJSON:
    return await edge.patch_edge_labels_route(
        source,
        "narrows",
        target,
        FieldOp[str](op="add", value="x"),
        request,
        identity=_IDENTITY,
    )


async def _unset_note(
    request: Request,
    source: uuid.UUID,
    target: uuid.UUID,
) -> MutableJSON:
    return await _edge_handler("unset_edge_note_route")(
        source,
        "narrows",
        target,
        FieldMutation(),
        request,
        identity=_IDENTITY,
    )


async def _delete(
    request: Request,
    source: uuid.UUID,
    target: uuid.UUID,
) -> MutableJSON:
    return await edge.delete_edge_route(
        source,
        "narrows",
        target,
        FieldMutation(),
        request,
        identity=_IDENTITY,
    )


_EDGE_WRITES: Final = {
    "create": _EdgeWrite(store_method="add_edge", result=(None, True), call=_create),
    "note": _EdgeWrite(store_method="set_edge_annotation", result=None, call=_set_note),
    "labels": _EdgeWrite(store_method="add_edge_label", result=None, call=_add_label),
    "unset-note": _EdgeWrite(
        store_method="set_edge_annotation",
        result=None,
        call=_unset_note,
    ),
    "delete": _EdgeWrite(store_method="remove_edge", result=None, call=_delete),
}
"""Each single-edge write route, by the id its parametrized test names it."""


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
