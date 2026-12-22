"""Tests for ``POST /api/inquiries/{kind}`` and ``/api/inquiries/batch`` routes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import uuid

from treekle import from_plain

import asyncpg
import pytest

from trackinizer.conftest import executed_sql
from trackinizer.server.api.conftest import install_identity, make_test_identity
from trackinizer.server.auth import ProcessKey
from trackinizer.wire.bodies import SubmitBase


if TYPE_CHECKING:
    from fastapi.testclient import TestClient

    from trackinizer.conftest import FakeEngine
    from trackinizer.server.store.core import Store


def _is_uuid(value: str) -> bool:
    """Report whether ``value`` parses as a UUID."""
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


class TestRoutes:
    def test_submit_issue(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        r = client.post("/api/inquiries/issue", json={"title": "t"})
        assert r.status_code == 201
        body = from_plain(r.json(), dict[str, object])
        assert "id" in body

    def test_an_unknown_kind_token_is_404(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        r = client.post("/api/inquiries/widget", json={"title": "t"})
        assert r.status_code == 404
        assert from_plain(r.json(), dict[str, str])["detail"] == (
            "unknown inquiry kind 'widget'"
        )

    def test_a_session_opens_into_the_audience_the_caller_is_granted(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, store, _engine = route_client
        submit = AsyncMock(return_value=uuid.uuid4())
        monkeypatch.setattr(store, "submit", submit)
        r = client.post("/api/inquiries/agentsession", json={"title": "run"})
        issue = client.post("/api/inquiries/issue", json={"title": "t"})
        assert (r.status_code, issue.status_code) == (201, 201), r.text
        assert [c.kwargs["session_audience"] for c in submit.await_args_list] == [
            "open",
            None,
        ]

    def test_submit_codechange_allows_unset_sha(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        r = client.post("/api/inquiries/codechange", json={"title": "c"})
        assert r.status_code == 201

    def test_submit_batch_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        first_key = "11111111-1111-1111-1111-111111111111"
        second_key = "22222222-2222-2222-2222-222222222222"
        r = client.post(
            "/api/inquiries/batch",
            json={
                "items": [
                    {"kind": "Issue", "title": "i1", "idempotency_key": first_key},
                    {"kind": "Artifact", "title": "a1", "idempotency_key": second_key},
                ],
            },
        )
        assert r.status_code == 200
        body = from_plain(r.json(), dict[str, object])
        # Inquiry ids are server-minted; assert structure, not equality
        # against the sent idempotency_keys.
        assert list(body) == ["ids"]
        ids = from_plain(body["ids"], list[str])
        assert len(ids) == 2
        assert all(_is_uuid(s) for s in ids)

    def test_process_batch_links_only_fresh_rows(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, store, engine = route_client
        prior, replay_key, session = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        install_identity(
            replace(
                make_test_identity(),
                process=ProcessKey(
                    process_id=uuid.uuid4(),
                    session_id=session,
                    host_id=uuid.uuid4(),
                ),
            ),
        )
        monkeypatch.setattr(
            store,
            "_lookup_existing_by_change",
            AsyncMock(side_effect=[None, prior]),
        )
        edge = AsyncMock(return_value=(None, True))
        monkeypatch.setattr(store, "_add_edge_on_conn", edge)
        r = client.post(
            "/api/inquiries/batch",
            json={
                "items": [
                    {
                        "kind": "Issue",
                        "title": "new",
                        "idempotency_key": str(uuid.uuid4()),
                    },
                    {
                        "kind": "Issue",
                        "title": "old",
                        "idempotency_key": str(replay_key),
                    },
                ],
                "edges": [
                    {"from_index": 0, "to_id": str(prior), "edge_kind": "narrows"},
                ],
            },
        )
        assert r.status_code == 200, r.text
        made, retried = from_plain(r.json(), dict[str, list[uuid.UUID]])["ids"]
        assert retried == prior
        assert all(c.args == (engine.conn,) for c in edge.await_args_list)
        assert {
            (c.kwargs["from_id"], c.kwargs["edge_kind"], c.kwargs["to_id"])
            for c in edge.await_args_list
        } == {(made, "narrows", prior), (made, "produced_by", session)}

    def test_submit_batch_forwards_per_item_actor(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The batch route must forward each item's ``actor`` intact (the
        # store applies ``item.actor or <fallback>`` per item), so a
        # per-item actor is honored exactly as single-submit honors it
        # (API-23). The route must not flatten every item to the caller's
        # email.
        client, store, _engine = route_client
        captured = AsyncMock(return_value=[uuid.uuid4(), uuid.uuid4()])
        monkeypatch.setattr(store, "submit_batch", captured)
        r = client.post(
            "/api/inquiries/batch",
            json={
                "items": [
                    {
                        "kind": "Issue",
                        "title": "i1",
                        "actor": "alice",
                        "idempotency_key": "11111111-1111-1111-1111-111111111111",
                    },
                    {
                        "kind": "Artifact",
                        "title": "a1",
                        "idempotency_key": "22222222-2222-2222-2222-222222222222",
                    },
                ],
            },
        )
        assert r.status_code == 200, r.text
        forwarded_items = cast(object, captured.call_args.args[0])
        assert isinstance(forwarded_items, list)
        assert isinstance(forwarded_items[0], SubmitBase)
        assert isinstance(forwarded_items[1], SubmitBase)
        # item[0] keeps its explicit actor; item[1] (no actor) falls back.
        assert forwarded_items[0].actor == "alice"
        assert not forwarded_items[1].actor

    def test_submit_batch_validates_each_distinct_account_once(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Many items sharing one account must validate that account once, not
        # per item -- a per-item probe is a needless N-connection fan-out.
        client, store, engine = route_client
        monkeypatch.setattr(
            store,
            "submit_batch",
            AsyncMock(return_value=[uuid.uuid4()] * 20),
        )
        probe_calls = 0
        base = cast(Callable[..., Awaitable[object]], engine.conn.fetchval)

        async def fetchval(sql: str, *args: object) -> object:
            nonlocal probe_calls
            if "FROM users" in sql and "status = 'active'" in sql:
                probe_calls += 1
                return 1
            return await base(sql, *args)

        engine.conn.fetchval = AsyncMock(side_effect=fetchval)
        items = [
            {
                "kind": "Issue",
                "title": f"i{n}",
                "account": "shared@example.com",
                "idempotency_key": str(uuid.uuid4()),
            }
            for n in range(20)
        ]
        r = client.post("/api/inquiries/batch", json={"items": items})
        assert r.status_code == 200, r.text
        # One distinct account -> exactly one active-user probe.
        assert probe_calls == 1

    def test_a_writer_cannot_file_a_row_as_a_service_account(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        body = {
            "title": "forged",
            "account": "campaign@service.invalid",
            "idempotency_key": str(uuid.uuid4()),
        }

        single = client.post("/api/inquiries/artifact", json=body)
        batch = client.post(
            "/api/inquiries/batch",
            json={"items": [{"kind": "Artifact", **body}]},
        )

        assert (single.status_code, batch.status_code) == (403, 403)

    def test_a_writer_cannot_set_modified(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Refused, never silently dropped: a dropped time would store a row the
        # importer believes is backdated. The store is never reached. A writer's
        # ``created`` alone is a backfill, which the session backfill tests cover.
        client, store, _engine = route_client
        submit = AsyncMock(return_value=uuid.uuid4())
        submit_batch = AsyncMock(return_value=[uuid.uuid4()])
        monkeypatch.setattr(store, "submit", submit)
        monkeypatch.setattr(store, "submit_batch", submit_batch)
        times = {
            "created": "2024-03-01T12:00:00+00:00",
            "modified": "2024-03-02T12:00:00+00:00",
        }

        single = client.post("/api/inquiries/issue", json={"title": "t", **times})
        batch = client.post(
            "/api/inquiries/batch",
            json={
                "items": [
                    {
                        "kind": "Issue",
                        "title": "plain",
                        "idempotency_key": str(uuid.uuid4()),
                    },
                    {
                        "kind": "Issue",
                        "title": "t",
                        "idempotency_key": str(uuid.uuid4()),
                        **times,
                    },
                ],
            },
        )

        assert (single.status_code, batch.status_code) == (403, 403)
        for response in (single, batch):
            detail = from_plain(response.json(), dict[str, object])["detail"]
            assert "admin" in from_plain(detail, str)
        assert (submit.await_count, submit_batch.await_count) == (0, 0)

    def test_modified_before_created_is_a_422(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        r = client.post(
            "/api/inquiries/issue",
            json={
                "title": "t",
                "created": "2024-03-02T12:00:00+00:00",
                "modified": "2024-03-01T12:00:00+00:00",
            },
        )
        assert r.status_code == 422
        assert "modified must not precede created" in r.text

    def test_submit_batch_route_validates_discriminator(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        r = client.post(
            "/api/inquiries/batch",
            json={"items": [{"kind": "Bogus", "title": "x"}]},
        )
        assert r.status_code == 422

    def test_submit_batch_rolls_back_whole_batch_on_failure(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        """An item failure rolls the whole batch back: one BEGIN, one ROLLBACK.

        The shared connection fails on the second item's inquiry INSERT.
        Atomicity means the batch runs in ONE transaction (a single
        ``BEGIN``) that ``ROLLBACK``s without ``COMMIT`` -- no earlier item
        is left committed.
        """
        client, _store, engine = route_client
        conn = engine.conn
        inserts = {"n": 0}
        real_execute = cast(
            Callable[..., Awaitable[object]] | None,
            conn.execute.side_effect,
        )

        async def execute(sql: str, *args: object) -> object:
            if "INSERT INTO inquiries" in sql:
                inserts["n"] += 1
                if inserts["n"] == 2:
                    raise RuntimeError("boom")
            if real_execute is not None:
                return await real_execute(sql, *args)
            return "OK"

        conn.execute.side_effect = execute
        # TestClient re-raises an unhandled server exception; the contract
        # under test is the transaction shape, asserted on the conn below.
        with pytest.raises(RuntimeError, match="boom"):
            client.post(
                "/api/inquiries/batch",
                json={
                    "items": [
                        {
                            "kind": "Issue",
                            "title": "i1",
                            "idempotency_key": "11111111-1111-1111-1111-111111111111",
                        },
                        {
                            "kind": "Artifact",
                            "title": "a1",
                            "idempotency_key": "22222222-2222-2222-2222-222222222222",
                        },
                    ],
                },
            )
        verbs = [s for s in executed_sql(conn) if s in ("BEGIN", "COMMIT", "ROLLBACK")]
        assert verbs.count("BEGIN") == 1
        assert verbs.count("ROLLBACK") == 1
        assert "COMMIT" not in verbs

    def test_submit_batch_requires_per_item_idempotency(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, _engine = route_client
        r = client.post(
            "/api/inquiries/batch",
            json={"items": [{"kind": "Issue", "title": "i1"}]},
        )
        assert r.status_code == 422
        assert "idempotency_key" in r.text

    def test_submit_batch_commits_once_for_all_items(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        """A successful multi-kind batch commits in exactly one transaction."""
        client, _store, engine = route_client
        conn = engine.conn
        item_keys = [f"11111111-1111-1111-1111-{i:012d}" for i in range(8)]
        kinds = [
            {"kind": "Issue", "title": "i"},
            {"kind": "Artifact", "title": "a"},
            {"kind": "Experiment", "title": "e"},
            {"kind": "Paper", "title": "p", "source": "https://x"},
            {"kind": "Belief", "title": "c"},
            {"kind": "CodeChange", "title": "cc", "sha": "abc"},
            {"kind": "WebResult", "title": "w", "url": "https://x"},
            {"kind": "WebSearch", "title": "ws", "query": "q"},
        ]
        items = [
            {**body, "idempotency_key": item_keys[i]} for i, body in enumerate(kinds)
        ]
        r = client.post("/api/inquiries/batch", json={"items": items})
        assert r.status_code == 200
        body = from_plain(r.json(), dict[str, object])
        ids = from_plain(body["ids"], list[str])
        assert len(ids) == len(item_keys)
        assert all(_is_uuid(s) for s in ids)
        verbs = [s for s in executed_sql(conn) if s in ("BEGIN", "COMMIT", "ROLLBACK")]
        assert verbs.count("BEGIN") == 1
        assert verbs.count("COMMIT") == 1
        assert "ROLLBACK" not in verbs

    def test_submit_batch_unique_violation_rolls_back_whole_batch(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        """A change_log PK collision mid-batch rolls the whole batch back.

        A concurrent racer can take an item's idempotency_key after its
        probe said it was free, so the insert raises UniqueViolation. In a
        batch this must propagate and roll every item back -- never recover
        one item on the now-poisoned shared transaction.
        """
        client, _store, engine = route_client
        conn = engine.conn
        inserts = {"n": 0}
        real_execute = cast(
            Callable[..., Awaitable[object]] | None,
            conn.execute.side_effect,
        )

        async def execute(sql: str, *args: object) -> object:
            if "INSERT INTO change_log" in sql:
                inserts["n"] += 1
                if inserts["n"] == 2:
                    raise asyncpg.UniqueViolationError("dup change_log.id")
            if real_execute is not None:
                return await real_execute(sql, *args)
            return "OK"

        conn.execute.side_effect = execute
        r = client.post(
            "/api/inquiries/batch",
            json={
                "items": [
                    {
                        "kind": "Issue",
                        "title": "i1",
                        "idempotency_key": "11111111-1111-1111-1111-111111111111",
                    },
                    {
                        "kind": "Artifact",
                        "title": "a1",
                        "idempotency_key": "22222222-2222-2222-2222-222222222222",
                    },
                ],
            },
        )
        # The app maps a UniqueViolation to 409; the batch's single tx rolls
        # back first, so nothing committed.
        assert r.status_code == 409
        verbs = [s for s in executed_sql(conn) if s in ("BEGIN", "COMMIT", "ROLLBACK")]
        assert verbs.count("BEGIN") == 1
        assert verbs.count("ROLLBACK") == 1
        assert "COMMIT" not in verbs

    def test_submit_batch_retry_returns_existing_ids_without_reinserting(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        """Re-running a committed batch returns original ids, inserts nothing.

        Each item's idempotency probe finds its prior ``created`` change and
        short-circuits, so a retried batch is duplicate-free.
        """
        client, _store, engine = route_client
        conn = engine.conn
        existing = {
            "11111111-1111-1111-1111-111111111111": uuid.uuid4(),
            "22222222-2222-2222-2222-222222222222": uuid.uuid4(),
        }
        real_fetchrow = cast(
            Callable[..., Awaitable[object]] | None,
            conn.fetchrow.side_effect,
        )

        async def fetchrow(sql: str, *args: object) -> object:
            if "FROM change_log c WHERE c.id" in sql:
                row_id = existing.get(str(args[0]))
                if row_id is not None:
                    return {
                        "subject_id": row_id,
                        "change_kind": "created",
                        "subject_kind": "Issue"
                        if str(args[0]).startswith("1")
                        else "Artifact",
                    }
            if real_fetchrow is not None:
                return await real_fetchrow(sql, *args)
            return None

        conn.fetchrow.side_effect = fetchrow
        r = client.post(
            "/api/inquiries/batch",
            json={
                "items": [
                    {
                        "kind": "Issue",
                        "title": "i1",
                        "idempotency_key": "11111111-1111-1111-1111-111111111111",
                    },
                    {
                        "kind": "Artifact",
                        "title": "a1",
                        "idempotency_key": "22222222-2222-2222-2222-222222222222",
                    },
                ],
            },
        )
        assert r.status_code == 200
        body = from_plain(r.json(), dict[str, object])
        assert body["ids"] == [str(v) for v in existing.values()]
        inserts = [
            c
            for c in conn.execute.call_args_list
            if c.args
            and isinstance(c.args[0], str)
            and "INSERT INTO inquiries" in c.args[0]
        ]
        assert inserts == []


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
