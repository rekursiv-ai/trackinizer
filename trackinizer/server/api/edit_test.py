"""Tests for ``PUT`` / ``PATCH`` / ``DELETE /api/inquiries/{id}/{field}`` routes."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Final, cast
from unittest.mock import AsyncMock, patch

import asyncio
import dataclasses

from fastapi import FastAPI, HTTPException, Request
from fastapi.routing import APIRoute
from treekle import from_plain

import pytest

from trackinizer.conftest import (
    RecordingPolicy,
    executed_sql,
    make_store,
    new_uuid,
    set_field_row,
)
from trackinizer.server.access_policy import AccessDeniedError, Principal, Resource
from trackinizer.server.api import edit
from trackinizer.server.api.conftest import TEST_USER_EMAIL, make_test_identity
from trackinizer.server.api.edit import _run_compare_and_set
from trackinizer.server.auth import AuthIdentity
from trackinizer.server.notify import tx
from trackinizer.wire.bodies import FieldMutation, FieldOp, FieldSet
from trackinizer.wire.routes import inquiry_field_path, inquiry_field_routes


def test_compare_and_set_rejects_unwired_column() -> None:
    """A CAS route whose column the Store has no transition for raises.

    Drift defense: a future ``compare_and_set=True`` column with no
    ``Store.transition_<column>`` must fail loudly, never write blind. Clones a
    real CAS route and renames its column to one with no transition.
    """
    cas_route = next(r for r in inquiry_field_routes() if r.compare_and_set)
    bogus = dataclasses.replace(cas_route, column="confidence")
    body: FieldSet[object] = FieldSet(value="x", mode="cas", expected="y")
    store, _engine = make_store()
    identity = AuthIdentity(
        user_id=new_uuid(),
        api_key_id=None,
        email="u@x",
        role="writer",
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_run_compare_and_set(bogus, new_uuid(), body, store, identity))
    assert exc.value.status_code == 500
    assert "compare-and-set" in exc.value.detail


def test_every_compare_and_set_column_has_its_store_transition() -> None:
    """Each CAS column dispatches by name, so each needs ``transition_<column>``."""
    store, _engine = make_store()
    unwired = [
        route.column
        for route in inquiry_field_routes()
        if route.compare_and_set and not hasattr(store, f"transition_{route.column}")
    ]
    assert unwired == []
    assert {r.column for r in inquiry_field_routes() if r.compare_and_set} == {
        "owner",
        "status",
        "description",
        "app",
        "judgement",
    }


def test_no_polymorphic_results_route_remains() -> None:
    """No field route has column ``results`` after WebSearch.results was dropped.

    The edit PATCH path used to special-case the polymorphic ``results`` column
    (a ``(uuid, kind)`` pair). That column is gone (findings are ``produces``
    edges now), so the special-case is dead; this pins that no such route can
    reappear and silently revive the two-arg contract.
    """
    assert not [r for r in inquiry_field_routes() if r.column == "results"]


def test_no_agentsession_ended_field_route() -> None:
    """``agentsession_ended`` has no generic field route.

    ``ended`` is stamped only by ``Store.end_session`` (together with
    ``status='complete'``); a standalone ``PUT .../ended`` would desync the
    AgentSession lifecycle CHECK, so the spec marks it ``route_editable=False``
    and no route is generated.
    """
    assert not [r for r in inquiry_field_routes() if r.column == "agentsession_ended"]


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi.testclient import TestClient

    from trackinizer.conftest import FakeEngine
    from trackinizer.lib.postgres import DatabaseEngine
    from trackinizer.server.store.core import Store
    from trackinizer.types.inquiries import Inquiry
    from trackinizer.wire.json_types import MutableJSON


class TestRoutes:
    def test_edit_status_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"status": "active", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/status",
            json={"value": "complete", "actor": "alice"},
        )
        assert r.status_code == 200

    def test_set_account_route_repoints_to_active_user(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"account": TEST_USER_EMAIL, "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/account",
            json={"value": "new@example.com", "actor": "alice"},
        )
        assert r.status_code == 200, r.text

    def test_set_account_route_refuses_moving_a_row_to_a_service_account(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"account": TEST_USER_EMAIL, "kind": "Issue"})

        r = client.put(
            f"/api/inquiries/{new_uuid()}/account",
            json={"value": "campaign@service.invalid", "actor": "alice"},
        )

        assert r.status_code == 403, r.text

    def test_set_account_route_refuses_a_writer_who_does_not_hold_the_row(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"account": "old@example.com", "kind": "Issue"})

        r = client.put(
            f"/api/inquiries/{new_uuid()}/account",
            json={"value": TEST_USER_EMAIL, "actor": "alice"},
        )

        assert r.status_code == 403, r.text
        assert not any(
            isinstance(call.args[0], str) and "change_log" in call.args[0]
            for call in engine.conn.execute.call_args_list
        )

    def test_set_account_route_rejects_inactive_user(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"account": TEST_USER_EMAIL, "kind": "Issue"})

        # Make the account-active probe answer "no active row"; the route's
        # gate must 422 before any field write.
        async def fetchval(sql: str, *args: object) -> object:
            del sql, args
            return None

        engine.conn.fetchval.side_effect = fetchval
        r = client.put(
            f"/api/inquiries/{new_uuid()}/account",
            json={"value": "ghost@example.com", "actor": "alice"},
        )
        assert r.status_code == 422, r.text
        body = from_plain(r.json(), dict[str, object])
        assert "not an active user" in str(body["detail"])

    def test_account_has_no_delete_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        """``account`` is required, so it exposes no clear-to-NULL DELETE."""
        client, _store, _engine = route_client
        r = client.delete(f"/api/inquiries/{new_uuid()}/account")
        assert r.status_code == 405

    def test_add_subscriber_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"subscribers": [], "kind": "Issue"})
        r = client.patch(
            f"/api/inquiries/{new_uuid()}/subscribers",
            json={"op": "add", "value": "bob", "actor": "alice"},
        )
        assert r.status_code == 200

    def test_remove_subscriber_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"subscribers": ["bob"], "kind": "Issue"})
        r = client.patch(
            f"/api/inquiries/{new_uuid()}/subscribers",
            json={"op": "sub", "value": "bob", "actor": "alice"},
        )
        assert r.status_code == 200

    def test_add_remove_label_routes(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"labels": [], "kind": "Issue"})
        target = new_uuid()
        r = client.patch(
            f"/api/inquiries/{target}/labels",
            json={"op": "add", "value": "x", "actor": "u"},
        )
        assert r.status_code == 200
        set_field_row(engine.conn, {"labels": ["x"], "kind": "Issue"})
        r = client.patch(
            f"/api/inquiries/{target}/labels",
            json={"op": "sub", "value": "x", "actor": "u"},
        )
        assert r.status_code == 200

    def test_add_label_empty_string(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"labels": [], "kind": "Issue"})
        r = client.patch(
            f"/api/inquiries/{new_uuid()}/labels",
            json={"op": "add", "value": "", "actor": "u"},
        )
        # ``FieldOp.value`` is generic JSON with no min_length, so the wire
        # layer accepts ``""``; emptiness is now enforced by the Store
        # (``_mutate_list_field`` normalizes and rejects the empty element),
        # which surfaces as a 409 ConflictError -- not the old Pydantic 422.
        assert r.status_code == 409
        body = from_plain(r.json(), dict[str, object])
        assert "must be non-empty" in str(body["detail"])

    def test_add_issue_kind_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"issue_kind": ["task"], "kind": "Issue"})
        r = client.patch(
            f"/api/issue/{new_uuid()}/issue_kind",
            json={"op": "add", "value": "bug", "actor": "u"},
        )
        assert r.status_code == 200

    def test_add_codechange_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        target = new_uuid()
        codechange = new_uuid()
        set_field_row(engine.conn, {"experiment_codechanges": [], "kind": "Experiment"})
        # The lock probe fetches first and finds no locked row. Then
        # ``add_codechange`` validates the target via lookup_kinds
        # (one fetch). After it, the emit_change cascade re-walks
        # ``edges`` -- side_effect lets the validator return the kind
        # row first, then the cascade walk returns no edges.
        engine.conn.fetch.side_effect = [
            list[dict[str, object]](),
            [{"id": codechange, "kind": "CodeChange"}],
            list[dict[str, object]](),
        ]
        r = client.patch(
            f"/api/experiment/{target}/codechanges",
            json={"op": "add", "value": str(codechange), "actor": "u"},
        )
        assert r.status_code == 200

    def test_remove_codechange_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        target = new_uuid()
        codechange = new_uuid()
        set_field_row(
            engine.conn,
            {"experiment_codechanges": [codechange], "kind": "Experiment"},
        )
        r = client.patch(
            f"/api/experiment/{target}/codechanges",
            json={"op": "sub", "value": str(codechange), "actor": "u"},
        )
        assert r.status_code == 200

    def test_add_cost_route_accepts_signed_delta(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client

        def found(sql: str, *args: object) -> str | None:
            """Find no unreadable row for the write gate, and an Issue for every read."""
            del args
            return None if "WHERE NOT EXISTS" in sql else "Issue"

        engine.conn.fetchval.side_effect = found
        # Negative delta -> op=sub with a positive value.
        r = client.patch(
            f"/api/inquiries/{new_uuid()}/marginal_cost_agent_usd",
            json={"op": "sub", "value": 0.5, "actor": "alice", "reason": "correction"},
        )
        assert r.status_code == 200

    def test_transition_status_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"status": "active", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/status",
            json={
                "value": "complete",
                "mode": "cas",
                "expected": "active",
                "actor": "alice",
                "reason": "ship it",
            },
        )
        assert r.status_code == 200

    def test_transition_status_rejects_stale_expectation(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"status": "complete", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/status",
            json={
                "value": "complete",
                "mode": "cas",
                "expected": "active",
                "actor": "alice",
            },
        )
        assert r.status_code == 409
        body = from_plain(r.json(), dict[str, object])
        assert "expected 'active'" in str(body["detail"])

    def test_transition_owner_route_accepts_null_expectation(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"owner": None, "kind": "Issue"})

        response = client.put(
            f"/api/inquiries/{new_uuid()}/owner",
            json={
                "value": "worker-1",
                "mode": "cas",
                "expected": None,
                "actor": "worker-1",
            },
        )

        assert response.status_code == 200

    def test_transition_owner_rejects_stale_expectation(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"owner": "worker-1", "kind": "Issue"})

        response = client.put(
            f"/api/inquiries/{new_uuid()}/owner",
            json={
                "value": "worker-2",
                "mode": "cas",
                "expected": None,
                "actor": "worker-2",
            },
        )

        assert response.status_code == 409
        body = from_plain(response.json(), dict[str, object])
        assert "expected None" in str(body["detail"])

    def test_misspelled_guard_field_is_422_not_blind_write(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        # A typo'd compare-and-set guard (``expected``) must 422, never
        # silently degrade to a blind overwrite of a stale value
        # (REV-OPUS-04). ``extra="forbid"`` rejects the unknown field.
        client, _store, engine = route_client
        set_field_row(engine.conn, {"status": "complete", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/status",
            json={
                "value": "complete",
                "expcted": "active",  # spellchecker:disable-line -- deliberate typo of 'expected'.
                "actor": "alice",
            },
        )
        assert r.status_code == 422
        # And no UPDATE was issued -- the typo never reached the store.
        sqls = [c.args[0] for c in engine.conn.execute.call_args_list]
        assert not any(
            isinstance(sql, str) and "UPDATE inquiries SET status" in sql
            for sql in sqls
        )

    @pytest.mark.parametrize(
        ("method", "field", "row", "body"),
        [
            ("PUT", "title", {"title": "old", "kind": "Issue"}, {"value": "new"}),
            (
                "PATCH",
                "labels",
                {"labels": [], "kind": "Issue"},
                {"op": "add", "value": "x"},
            ),
            (
                "PUT",
                "owner",
                {"owner": None, "kind": "Issue"},
                {"value": "w", "mode": "cas", "expected": None},
            ),
        ],
    )
    def test_reason_is_stored_on_every_field_write(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
        method: str,
        field: str,
        row: dict[str, object],
        body: dict[str, object],
    ) -> None:
        # ``reason`` is accepted on every field body, so every field write records it
        # on its ``change_log`` row rather than only status/judgement/confidence (R04).
        client, _store, engine = route_client
        set_field_row(engine.conn, row)
        r = client.request(
            method,
            f"/api/inquiries/{new_uuid()}/{field}",
            json={**body, "reason": "audit-why"},
        )
        assert r.status_code == 200, r.text
        inserts = [
            c.args
            for c in engine.conn.execute.call_args_list
            if isinstance(c.args[0], str) and "INSERT INTO change_log" in c.args[0]
        ]
        assert inserts
        assert "audit-why" in inserts[-1][1:]

    def test_cas_mode_without_expected_is_422(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"status": "active", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/status",
            json={"value": "complete", "mode": "cas", "actor": "alice"},
        )
        assert r.status_code == 422

    def test_expected_without_cas_mode_is_422(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        # A bare ``expected`` (no ``mode='cas'``) is rejected so the intent
        # can't be ambiguous -- the caller must opt into compare-and-set.
        client, _store, engine = route_client
        set_field_row(engine.conn, {"status": "active", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/status",
            json={"value": "complete", "expected": "active", "actor": "alice"},
        )
        assert r.status_code == 422

    def test_blind_set_still_works_without_mode(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        # The default mode is ``set``: a plain value PUT (no mode, no
        # expected) is a blind overwrite, unchanged.
        client, _store, engine = route_client
        set_field_row(engine.conn, {"status": "active", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/status",
            json={"value": "complete", "actor": "alice"},
        )
        assert r.status_code == 200

    def test_edit_venue_route(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"paper_venue": "NeurIPS", "kind": "Paper"})
        r = client.put(
            f"/api/paper/{new_uuid()}/venue",
            json={"value": "KDD", "actor": "u"},
        )
        assert r.status_code == 200

    def test_edit_publication_type_rejects_unknown(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        """A value outside the closed ``Paper.PublicationType`` set is a 422."""
        client, _store, engine = route_client
        set_field_row(engine.conn, {"paper_publication_type": "misc", "kind": "Paper"})
        r = client.put(
            f"/api/paper/{new_uuid()}/publication_type",
            json={"value": "PUNCHCARD", "actor": "u"},
        )
        assert r.status_code == 422

    def test_delete_description_clears_to_null(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        """DELETE on a string column clears to SQL NULL, not ``""``.

        Regression TAPI-007: ``set_description`` / ``set_owner`` coerced
        ``None`` -> ``""``, contradicting the wire contract
        (``wire/routes.py`` DELETE = "clear to NULL").
        """
        client, _store, engine = route_client
        set_field_row(engine.conn, {"description": "old", "kind": "Issue"})
        r = client.request(
            "DELETE",
            f"/api/inquiries/{new_uuid()}/description",
            json={"actor": "u"},
        )
        assert r.status_code == 200
        update = next(
            c
            for c in engine.conn.execute.call_args_list
            if isinstance(c.args[0], str)
            and "UPDATE inquiries SET description" in c.args[0]
        )
        assert update.args[1] is None

    def test_edit_venue_route_clears_null(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"paper_venue": "NeurIPS", "kind": "Paper"})
        r = client.request(
            "DELETE",
            f"/api/paper/{new_uuid()}/venue",
            json={"actor": "u"},
        )
        assert r.status_code == 200
        update = next(
            c
            for c in engine.conn.execute.call_args_list
            if isinstance(c.args[0], str)
            and "UPDATE inquiries SET paper_venue" in c.args[0]
        )
        assert update.args[1] is None

    @pytest.mark.parametrize("method", ["PUT", "DELETE"])
    def test_only_the_opening_key_changes_a_sessions_cli_session_id(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
        method: str,
    ) -> None:
        client, _store, engine = route_client
        set_field_row(
            engine.conn,
            {
                "kind": "AgentSession",
                "account": TEST_USER_EMAIL,
                "audience": "open",
                "opener": new_uuid(),
                "cli_session_id": "claude:abc",
            },
        )
        path = inquiry_field_path("cli_session_id").format(target_id=new_uuid())
        r = client.request(method, path, json={"value": "claude:def", "actor": "u"})
        assert r.status_code == 403, r.text
        assert from_plain(r.json(), dict[str, str])["detail"] == (
            "A session's cli_session_id is changed by the key that opened it"
        )

    @pytest.mark.asyncio
    async def test_put_and_delete_of_a_cost_axis_overwrite_it(self) -> None:
        store, _engine = make_store()
        request = _field_request(store)
        target = new_uuid()
        set_axis = AsyncMock(side_effect=partial(_written, store.engine, new_uuid()))
        with patch.object(store, "set_cost_axis", set_axis):
            await _field_handler("set_marginal_cost_agent_usd_route")(
                target,
                FieldSet[float](value=1.25, actor="u", reason="r"),
                request,
                _IDENTITY,
            )
            await _field_handler("unset_marginal_cost_agent_usd_route")(
                target,
                FieldMutation(actor="u"),
                request,
                _IDENTITY,
            )
        assert [c.args for c in set_axis.await_args_list] == [
            (target, "agent_usd", 1.25),
            (target, "agent_usd", 0.0),
        ]
        assert [c.kwargs["reason"] for c in set_axis.await_args_list] == ["r", ""]

    def test_cas_on_a_column_without_a_transition_is_400(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"title": "old", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/title",
            json={"value": "new", "mode": "cas", "expected": "old", "actor": "u"},
        )
        assert r.status_code == 400, r.text
        assert from_plain(r.json(), dict[str, str])["detail"] == (
            "expected is not valid for field 'title'"
        )

    def test_description_cas_refuses_a_stale_expectation_as_other_fields_do(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"description": "theirs", "kind": "Issue"})
        r = client.put(
            f"/api/inquiries/{new_uuid()}/description",
            json={"value": "mine", "mode": "cas", "expected": "began here"},
        )
        assert r.status_code == 409, r.text
        # The refusal names no text: a description runs to 147,275 characters.
        assert from_plain(r.json(), dict[str, str]) == {
            "detail": (
                "description transition rejected: "
                "the description changed since it was read"
            ),
            "code": "conflict",
        }
        assert not any(
            "UPDATE inquiries SET description" in sql
            for sql in executed_sql(engine.conn)
        )

    @pytest.mark.parametrize(
        ("stored", "body", "changed"),
        [
            ("old", {"value": "new", "expected": "old"}, True),
            (None, {"value": "new", "expected": None}, True),
            ("old", {"value": None, "expected": "old"}, True),
            ("same", {"value": "same", "expected": "same"}, False),
        ],
        ids=["replace", "set an unset one", "clear", "same text"],
    )
    def test_description_cas_writes_over_the_expected_text_and_no_ops_on_the_same(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
        stored: str | None,
        body: dict[str, str | None],
        *,
        changed: bool,
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"description": stored, "kind": "Issue"})
        target = new_uuid()
        r = client.put(
            f"/api/inquiries/{target}/description",
            json={**body, "mode": "cas"},
        )
        assert r.status_code == 200, r.text
        answer = from_plain(r.json(), dict[str, str | None])
        assert answer["id"] == str(target)
        assert (answer["change_id"] is not None) is changed
        updates = [
            c.args[1]
            for c in engine.conn.execute.call_args_list
            if "UPDATE inquiries SET description" in str(c.args[0])
        ]
        assert updates == ([body["value"]] if changed else [])

    def test_description_cas_tells_a_missing_expected_from_a_null_one(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        set_field_row(engine.conn, {"description": "theirs", "kind": "Issue"})
        path = f"/api/inquiries/{new_uuid()}/description"
        missing = client.put(path, json={"value": "mine", "mode": "cas"})
        # Null expects an unset description, which this one is not.
        null = client.put(path, json={"value": "mine", "mode": "cas", "expected": None})
        blind = client.put(path, json={"value": "mine"})
        assert (missing.status_code, null.status_code, blind.status_code) == (
            422,
            409,
            200,
        )

    @pytest.mark.asyncio
    async def test_transition_judgement_route(self) -> None:
        store, _engine = make_store()
        target = new_uuid()
        transition = AsyncMock(side_effect=partial(_written, store.engine, new_uuid()))
        with patch.object(store, "transition_judgement", transition):
            await _field_handler("set_judgement_route")(
                target,
                FieldSet[str](
                    value="proven",
                    mode="cas",
                    expected="unproven",
                    actor="u",
                ),
                _field_request(store),
                _IDENTITY,
            )
        assert transition.await_args is not None
        assert transition.await_args.args == (target,)
        assert transition.await_args.kwargs["expected_from"] == "unproven"
        assert transition.await_args.kwargs["to"] == "proven"


def test_every_list_patch_route_has_both_element_methods() -> None:
    """A PATCH on a non-cost field dispatches ``add``/``sub`` to a named Store method."""
    gaps = [
        route.column
        for route in inquiry_field_routes()
        if route.patch
        and route.cost_axis is None
        and None in (route.add_method, route.sub_method)
    ]
    assert gaps == []


class TestCoverageRoutesAndCli:
    def test_submit_and_edit_routes_more_kinds(
        self,
        route_client: tuple[TestClient, Store, FakeEngine],
    ) -> None:
        client, _store, engine = route_client
        submit_payloads: dict[str, dict[str, object]] = {
            "artifact": {"title": "a"},
            "experiment": {"title": "e", "codechanges": []},
            "paper": {"title": "p"},
            "belief": {"title": "c"},
            "issue": {"title": "i"},
            "webresult": {"title": "w", "url": "https://x"},
            "websearch": {"title": "s", "query": "q"},
        }
        for token, payload in submit_payloads.items():
            assert (
                client.post(f"/api/inquiries/{token}", json=payload).status_code == 201
            )
        # Field -> (column, old, new, expected_status); PUT overwrites.
        edit_values: dict[str, tuple[str, object, object, int]] = {
            "title": ("title", "old", "new", 200),
            "description": ("description", "old", "new", 200),
            "owner": ("owner", "old", "new", 200),
            "status": ("status", "active", "complete", 200),
            "judgement": ("belief_judgement", "unproven", "proven", 200),
            "confidence": ("belief_confidence", 0.5, 0.75, 200),
            "priority": ("issue_priority", 30, 10, 200),
            "outcome": ("experiment_outcome", "old", "new", 200),
            # Source is scheme-validated (<scheme>:<rest>), so use schemed values.
            "source": ("paper_source", "doi:10.1/old", "doi:10.1/new", 200),
            "query": ("websearch_query", "old", "new", 200),
            "provider": ("websearch_provider", "old", "new", 200),
            "sha": ("codechange_sha", "old", "new", 200),
            "url": ("webresult_url", "old", "new", 200),
        }
        # Each editable column has its allowed kinds; mock accordingly so
        # the kind-validation in _read_field doesn't reject the edit.
        kind_for_route: dict[str, Inquiry.InquiryKind] = {
            "title": "Issue",
            "description": "Issue",
            "owner": "Issue",
            "status": "Issue",
            "judgement": "Belief",
            "confidence": "Belief",
            "priority": "Issue",
            "outcome": "Experiment",
            "source": "Paper",
            "query": "WebSearch",
            "provider": "WebSearch",
            "sha": "CodeChange",
            "url": "WebResult",
        }
        for field, (column, old, new, expected_status) in edit_values.items():
            set_field_row(engine.conn, {column: old, "kind": kind_for_route[field]})
            path = inquiry_field_path(field).format(target_id=new_uuid())
            assert (
                client.put(path, json={"value": new, "actor": "u"}).status_code
                == expected_status
            )
        # List add via PATCH op=add for labels / subscribers.
        for field in ("labels", "subscribers"):
            set_field_row(engine.conn, {field: [], "kind": "Issue"})
            assert (
                client.patch(
                    f"/api/inquiries/{new_uuid()}/{field}",
                    json={"op": "add", "value": "x", "actor": "u"},
                ).status_code
                == 200
            )
        set_field_row(engine.conn, {"paper_source": "doi:10.1/old", "kind": "Paper"})
        # Source is scheme-validated (<scheme>:<rest>); a schemed value passes.
        assert (
            client.put(
                f"/api/paper/{new_uuid()}/source",
                json={"value": "doi:10.1/new", "actor": "u"},
            ).status_code
            == 200
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_app_compare_and_set_preserves_objects_audit_and_noop(
    monkeypatch: pytest.MonkeyPatch,
    *,
    changed: bool,
) -> None:
    route = next(route for route in inquiry_field_routes() if route.column == "app")
    previous = {"notes": {"text": "before"}}
    updated = {"notes": {"text": "after"}}
    body: FieldSet[object] = FieldSet(
        value=updated,
        expected=previous,
        mode="cas",
        actor="editor",
        reason="correct",
    )
    store, _engine = make_store()
    change = new_uuid() if changed else None
    transition = AsyncMock(return_value=change)
    monkeypatch.setattr(store, "transition_app", transition)
    target = new_uuid()
    identity = make_test_identity()
    assert await _run_compare_and_set(route, target, body, store, identity) == change
    transition.assert_awaited_once_with(
        target,
        expected_from=previous,
        to=updated,
        api_key_id=identity.api_key_id,
        actor="editor",
        reason="correct",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deny", [False, True], ids=["allowed", "refused"])
@pytest.mark.parametrize(
    ("handler", "column", "body"),
    [
        ("set_description_route", "description", FieldSet[str](value="d")),
        ("patch_labels_route", "labels", FieldOp[str](op="add", value="x")),
        ("unset_description_route", "description", FieldMutation()),
    ],
    ids=["put", "patch", "delete"],
)
async def test_each_field_write_asks_the_policy_about_its_row_inside_it(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    column: str,
    body: FieldMutation,
    deny: bool,
) -> None:
    """First in the write's transaction, so a refusal writes nothing."""
    store, engine = make_store()
    policy = RecordingPolicy(deny_writes=deny)
    store.access_policy = policy
    engine.conn.fetchval.return_value = _HOLDER
    route = next(route for route in inquiry_field_routes() if route.column == column)
    method = route.add_method if isinstance(body, FieldOp) else route.set_method
    assert isinstance(method, str)
    monkeypatch.setattr(edit, "require_writable", AsyncMock())
    monkeypatch.setattr(edit, "require_session_row_write", AsyncMock())
    monkeypatch.setattr(
        store,
        method,
        AsyncMock(side_effect=partial(_written, store.engine, new_uuid())),
    )
    target = new_uuid()
    write = partial(_field_handler(handler), target, body, _field_request(store))

    if deny:
        with pytest.raises(AccessDeniedError):
            await write(_IDENTITY)
    else:
        await write(_IDENTITY)

    engine.conn.fetchval.assert_awaited_once_with(
        "SELECT account FROM inquiries WHERE id = $1",
        target,
    )
    assert policy.of("check") == [
        (_CALLER, Resource(kind="inquiry", id=str(target), account=_HOLDER), "write"),
    ]
    assert policy.sent == [["BEGIN"]]
    assert executed_sql(engine.conn) == (
        ["BEGIN", "ROLLBACK"] if deny else ["BEGIN", "UPDATE written", "COMMIT"]
    )


def _field_request(store: Store) -> Request:
    """Return a request serving ``store`` to a caller the request already found."""
    served = FastAPI()
    served.state.store = store
    request = Request({"type": "http", "app": served})
    request.state.access_principal = _CALLER
    return request


def _field_handler(name: str) -> Callable[..., Awaitable[MutableJSON]]:
    """Return the field router's handler ``name``, as its factory built it."""
    [found] = [
        route.endpoint
        for route in edit.router.routes
        if isinstance(route, APIRoute) and route.name == name
    ]
    return cast("Callable[..., Awaitable[MutableJSON]]", found)


async def _written(
    engine: DatabaseEngine,
    result: object,
    *args: object,
    **kwargs: object,
) -> object:
    """Answer ``result`` from a transaction, as the store write it stands for does."""
    del args, kwargs
    async with engine.acquire() as conn, tx(conn):
        await conn.execute("UPDATE written")
        return result


_IDENTITY: Final = make_test_identity()
_CALLER: Final = Principal(email=TEST_USER_EMAIL, role="writer")
"""The caller as the request has already found them, so no test asks for groups."""

_HOLDER: Final = "ada@example.com"
"""Who holds the row the policy is asked about; not the caller."""


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
