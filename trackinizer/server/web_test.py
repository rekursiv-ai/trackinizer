"""Tests for trackinizer web helpers and routes."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, cast, override
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import asyncio
import json
import os
import re
import struct
import time
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.datastructures import State


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    import asyncpg

    from trackinizer.mock_test_support import MockCall
    from trackinizer.server.store.core import Store
    from trackinizer.wire.bodies import SubmitBase
else:
    from wrapt import lazy_import

    asyncpg = lazy_import("asyncpg")

from treekle import from_plain, json_loads

import pytest

from trackinizer.conftest import FakeEngine, make_conn, make_store, new_uuid
from trackinizer.lib.postgres import Conn
from trackinizer.mock_test_support import AsyncMockProtocol
from trackinizer.sagent.journal.types import AgentMessage, stored_names
from trackinizer.server import auth, web
from trackinizer.server.access_policy import DefaultPolicy, Principal
from trackinizer.server.api import auth_routes
from trackinizer.server.api._deps import get_store
from trackinizer.server.api.query import get_inquiry_route
from trackinizer.server.audience import SessionReader
from trackinizer.server.auth import AuthIdentity, current_user
from trackinizer.server.config import Config
from trackinizer.server.host_changes import HostChanges
from trackinizer.server.route_iter import iter_routes, registered_paths
from trackinizer.server.store.search import SessionSearchHit
from trackinizer.server.store.session_feed import WHOLE_FEED, CanvasAgents, FeedScope
from trackinizer.types.columns import column_specs, storage_name
from trackinizer.types.inquiries import INQUIRY_CLASSES, KIND_TO_CLASS, Inquiry
from trackinizer.wire.bodies import (
    SubmitAgentSession,
    SubmitArtifact,
    SubmitBelief,
    SubmitCodeChange,
    SubmitExperiment,
    SubmitIssue,
    SubmitPaper,
    SubmitWebResult,
    SubmitWebSearch,
)
from trackinizer.wire.refs import SeqRef
from trackinizer.wire.wire_sessions import (
    FeedActorFacet,
    FeedBucket,
    FeedEvent,
    FeedFacetsResponse,
    FeedHistogramResponse,
    FeedKindFacet,
    WorkedOn,
)


_CWD: Final[Path] = Path(__file__).resolve().parent


# Tests in this module call the FastAPI route functions directly (not
# via TestClient), so the ``Depends(require_role(...))`` resolution does
# not run; the test must pass an :class:`AuthIdentity` explicitly to
# satisfy the parameter.
_TEST_IDENTITY = AuthIdentity(
    user_id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
    api_key_id=uuid.UUID("33333333-3333-3333-3333-333333333333"),
    email="webtest@example.com",
    role="viewer",
)
# How the transcript test reads ``_TEST_IDENTITY``'s listings on a server with no
# configuration, where each person is an organisation of one.
_TEST_READER = SessionReader(
    audiences=frozenset({"open", "private"}),
    email="webtest@example.com",
    hidden=False,
)

# The relations ``GET /api/inquiries/{id}`` projects onto the row. The web detail
# serves them as ``edges`` / ``backlinks`` instead, with each peer's title and status.
_EDGE_RELATIONS: Final = frozenset(
    {
        "supersedes",
        "superseded_by",
        "produces",
        "produced_by",
        "narrows",
        "narrowed_by",
        "requires",
        "required_by",
        "proves",
        "proved_by",
        "favors",
        "favored_by",
        "cites",
        "cited_by",
    },
)


@dataclass(slots=True, kw_only=True)
class _FeedStore:
    engine: FakeEngine = field(default_factory=FakeEngine)
    access_policy: DefaultPolicy = field(default_factory=DefaultPolicy)
    read_feed: AsyncMockProtocol[list[FeedEvent]] = field(
        default_factory=lambda: cast(AsyncMockProtocol[list[FeedEvent]], AsyncMock()),
    )
    read_feed_facets: AsyncMockProtocol[FeedFacetsResponse] = field(
        default_factory=lambda: cast(
            AsyncMockProtocol[FeedFacetsResponse],
            AsyncMock(),
        ),
    )
    read_feed_histogram: AsyncMockProtocol[FeedHistogramResponse] = field(
        default_factory=lambda: cast(
            AsyncMockProtocol[FeedHistogramResponse],
            AsyncMock(),
        ),
    )


@dataclass(slots=True, kw_only=True)
class _State:
    store: object
    engine: object
    host_changes: HostChanges = field(default_factory=HostChanges)


@dataclass(slots=True, kw_only=True)
class _App:
    state: _State


@dataclass(slots=True, kw_only=True)
class _Request:
    app: _App
    state: State


def _request(store: object, engine: object) -> _Request:
    return _Request(app=_App(state=_State(store=store, engine=engine)), state=State())


def _store(engine: FakeEngine) -> Store:
    store, _ = make_store(engine.conn)
    return store


def _inquiry_row(**overrides: object) -> dict[str, object]:
    now = datetime(2026, 5, 18, tzinfo=UTC)
    row: dict[str, object] = {
        "id": new_uuid(),
        "kind": "Issue",
        "seq": 1,
        "owner": "alice",
        "account": "alice@example.com",
        "status": "active",
        "title": "title",
        "description": "description",
        "labels": ["x"],
        "subscribers": ["bob"],
        "marginal_cost_agent_usd": 1.5,
        "marginal_cost_resource_usd": 2.5,
        "locked": False,
        "created": now,
        "modified": now,
        "belief_judgement": None,
        "issue_priority": "high",
        "experiment_outcome": None,
        "paper_abstract": None,
        "paper_authors": None,
        "paper_publication_type": None,
        "paper_venue": None,
        "paper_subvenue": None,
        "paper_publish_date": None,
        "paper_source": None,
        "paper_google_scholar_cluster_id": None,
        "paper_google_scholar_cites_id": None,
        "codechange_sha": None,
        "webresult_url": None,
        "websearch_query": None,
        "websearch_provider": None,
        "experiment_codechanges": None,
    }
    row.update(overrides)
    return row


def _null_row(kind: Inquiry.InquiryKind) -> dict[str, object]:
    """Return a ``SELECT *`` row of ``kind`` with every nullable column NULL."""
    now = datetime(2026, 5, 18, tzinfo=UTC)
    row: dict[str, object] = {
        "id": new_uuid(),
        "kind": kind,
        "seq": 1,
        "account": "alice@example.com",
        "status": "active",
        "title": "title",
        "marginal_cost_agent_usd": 0.0,
        "marginal_cost_resource_usd": 0.0,
        "locked": False,
        "created": now,
        "modified": now,
    }
    for cls in INQUIRY_CLASSES:
        for name, spec in column_specs(cls).items():
            if spec.flatten is None:
                row.setdefault(storage_name(name, spec), None)
    return row


def _change_row(**overrides: object) -> dict[str, object]:
    now = datetime(2026, 5, 18, tzinfo=UTC)
    row: dict[str, object] = {
        "id": new_uuid(),
        "created": now,
        "actor": "alice",
        "api_key_id": None,
        "subject_id": new_uuid(),
        "subject_kind": "Issue",
        "kind": "title",
        "caused_by": None,
        "reason": "why",
    }
    for prefix in ("old_", "new_"):
        for name in web._SNAPSHOT_COLUMNS:
            if name == "marginal_cost":
                row[prefix + "marginal_cost_agent_usd"] = 0.0
                row[prefix + "marginal_cost_resource_usd"] = 0.0
            else:
                row[prefix + name] = None
    row.update(overrides)
    return row


class TestQueryHelpers:
    def test_parse_query_tokenizes_quotes_and_fields(self) -> None:
        assert web._parse_query('hello title:"exact phrase" :kept') == [
            (None, "hello"),
            ("title", "exact phrase"),
            (None, ":kept"),
        ]

    def test_parse_query_raises_on_unterminated_quote(self) -> None:
        with pytest.raises(ValueError, match="quot"):
            web._parse_query('"unterminated')

    def test_parse_query_keeps_regex_backslashes(self) -> None:
        # Shell escaping ate the backslash outside quotes, so ``title:\d+``
        # reached Postgres as ``d+`` (R30).
        assert web._parse_query(r'title:\d+ description:"\bx\b" a\b') == [
            ("title", r"\d+"),
            ("description", r"\bx\b"),
            (None, r"a\b"),
        ]

    def test_parse_query_reads_apostrophes_and_hashes_literally(self) -> None:
        # An apostrophe opened a shell quote that never closed, so ``don't``
        # was a 400 (R30). Only ``"`` groups a phrase.
        assert web._parse_query("""don't title:"it's here" Issue#12""") == [
            (None, "don't"),
            ("title", "it's here"),
            (None, "Issue#12"),
        ]

    def test_parse_query_rejects_empty_field_value(self) -> None:
        # ``title:`` with no pattern is almost certainly a user typo;
        # silently dropping the prefix and ILIKE-matching ``%title:%``
        # masks intent. Surface a ValueError so the route returns 400.
        with pytest.raises(ValueError, match="Enter a search term after 'title:'"):
            web._parse_query("title:")
        with pytest.raises(
            ValueError,
            match="Enter a search term after 'description:'",
        ):
            web._parse_query("description:")

    def test_parse_query_skips_an_empty_quoted_token(self) -> None:
        assert web._parse_query('"" hello') == [(None, "hello")]

    def test_a_snapshot_reads_only_the_columns_its_row_carries(self) -> None:
        row = {
            "new_marginal_cost_agent_usd": 1.5,
            "new_marginal_cost_resource_usd": 0.0,
            "new_title": "Kept",
            "new_owner": None,
        }
        assert web._snapshot_to_dict(cast("asyncpg.Record", row), prefix="new_") == {
            "marginal_cost": {"agent_usd": 1.5, "resource_usd": 0.0},
            "title": "Kept",
        }

    def test_build_term_clause(self) -> None:
        clause, params = web._build_term_clause(
            [(None, "hello"), ("description", "re.*")],
        )
        # Bare tokens ILIKE with an ESCAPE clause (so user ``%``/``_`` are
        # literal); field-qualified tokens use the regex operator unchanged.
        assert (
            clause == "(title ILIKE $1 ESCAPE '\\' OR description ILIKE $1 "
            "ESCAPE '\\') AND description ~* $2"
        )
        assert params == ["%hello%", "re.*"]

    def test_build_term_clause_rejects_invalid_regex(self) -> None:
        with pytest.raises(ValueError, match="Check the regular expression for title"):
            web._build_term_clause([("title", "[unclosed")])

    def test_bare_token_escapes_ilike_wildcards(self) -> None:
        # A bare token's ``%`` / ``_`` are ILIKE wildcards; without escaping,
        # ``q=%`` matches every row (TRK-SRV-001). The bound param must carry
        # the token's wildcards escaped, and the clause must declare ESCAPE.
        clause, params = web._build_term_clause([(None, "50% _x")])
        assert "ESCAPE" in clause
        # ``%`` and ``_`` in the user token are escaped to literals; the
        # surrounding ``%...%`` (the substring match) stays wild.
        assert params == [r"%50\% \_x%"]

    def test_bare_token_escapes_the_escape_char(self) -> None:
        # A literal backslash in the token must itself be escaped, or it
        # would consume the following char under ESCAPE semantics.
        _clause, params = web._build_term_clause([(None, r"a\b")])
        assert params == [r"%a\\b%"]


class TestSerialization:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", sorted(KIND_TO_CLASS))
    async def test_self_is_the_inquiry_route_less_its_edges(
        self,
        kind: Inquiry.InquiryKind,
    ) -> None:
        # ``/api/web/get`` hand-listed its columns, turned NULL owner and
        # description into ``""`` and NULL lists into ``[]``, and dropped unset
        # kind fields, so the two reads of one row disagreed (R17). ``self``
        # must be what ``GET /api/inquiries/{id}`` serves, less the relations
        # that ``edges`` and ``backlinks`` carry instead.
        row = _null_row(kind)
        target_id = cast(uuid.UUID, row["id"])
        store, engine = make_store()
        engine.conn.fetchrow = AsyncMock(return_value=row)
        engine.conn.fetch = AsyncMock(return_value=[])
        request = cast(Request, _request(store, engine))
        canonical = await get_inquiry_route(target_id, request, identity=_TEST_IDENTITY)
        detail = await web.web_get(target_id, request, identity=_TEST_IDENTITY)
        assert detail["self"] == {
            key: value for key, value in canonical.items() if key not in _EDGE_RELATIONS
        }

    def test_row_to_dict_includes_kind_specific_values(self) -> None:
        target_id = new_uuid()
        out = web._row_to_dict(
            cast(
                "asyncpg.Record",
                _inquiry_row(
                    id=target_id,
                    kind="WebSearch",
                    issue_priority=None,
                    websearch_query="q",
                    websearch_provider="google",
                ),
            ),
        )
        assert out["id"] == str(target_id)
        assert out["labels"] == ["x"]
        assert out["marginal_cost"] == {"agent_usd": 1.5, "resource_usd": 2.5}
        assert out["query"] == "q"
        assert out["provider"] == "google"
        assert "priority" not in out
        # ``account`` is a required base field; the detail/SPA view must
        # surface it like ``owner`` (regression: it was omitted, so the
        # ``trax issue <seq>`` detail rendered a blank account).
        assert out["account"] == "alice@example.com"
        assert out["owner"] == "alice"

    def test_row_to_dict_surfaces_paper_google_scholar_handles(self) -> None:
        # Regression: the Scholar handles were stored + emitted by the list-json
        # path but NOT by _row_to_dict, so the trax field-getter and the SPA
        # detail view rendered them empty despite being populated.
        out = web._row_to_dict(
            cast(
                "asyncpg.Record",
                _inquiry_row(
                    kind="Paper",
                    paper_google_scholar_cluster_id="vexaDfEelKEJ",
                    paper_google_scholar_cites_id="4727085927710188680",
                ),
            ),
        )
        assert out["google_scholar_cluster_id"] == "vexaDfEelKEJ"
        assert out["google_scholar_cites_id"] == "4727085927710188680"

    def test_row_to_dict_surfaces_experiment_config(self) -> None:
        cfg = {"lr": 3e-4, "batch": 32, "nested": {"warmup": 100}}
        out = web._row_to_dict(
            cast(
                "asyncpg.Record",
                _inquiry_row(kind="Experiment", experiment_config=cfg),
            ),
        )
        # JSONB is decoded to a dict by the codec; surfaced verbatim, not
        # ISO-formatted or stringified.
        assert out["config"] == cfg

    def test_row_to_dict_surfaces_any_rows_app(self) -> None:
        app = {"tracker": {"budget_usd": 20}}
        out = web._row_to_dict(
            cast("asyncpg.Record", _inquiry_row(kind="Issue", app=app)),
        )
        assert out["app"] == app

    def test_row_to_dict_surfaces_agentsession_fields(self) -> None:
        started = datetime(2026, 5, 18, 9, tzinfo=UTC)
        out = web._row_to_dict(
            cast(
                "asyncpg.Record",
                _inquiry_row(
                    kind="AgentSession",
                    agentsession_cli="claude",
                    agentsession_cli_session_id="abc-123",
                    agentsession_started=started,
                    agentsession_ended=None,
                    agentsession_rooms=["sear", "lab"],
                ),
            ),
        )
        assert out["cli"] == "claude"
        assert out["cli_session_id"] == "abc-123"
        # TIMESTAMPTZ columns are ISO-formatted, not raw datetimes.
        assert out["started"] == started.isoformat()
        # A live session has not ended: NULL, as ``/api/inquiries`` says it.
        assert out["ended"] is None
        # Rooms surface as a plain list for the SPA addressing UI.
        assert out["rooms"] == ["sear", "lab"]
        json.dumps(out)

    def test_change_to_dict_and_snapshot_conversion(self) -> None:
        peer_id = new_uuid()
        old_codechanges = new_uuid()
        api_key_id = new_uuid()
        row = _change_row(
            api_key_id=api_key_id,
            principal="api@example.com",
            caused_by=peer_id,
            old_labels=["a"],
            new_experiment_codechanges=[old_codechanges],
            new_peer_id=peer_id,
            new_marginal_cost_agent_usd=2,
            new_marginal_cost_resource_usd=3,
        )
        out = web._change_to_dict(cast("asyncpg.Record", row))
        assert out["api_key_id"] == str(api_key_id)
        assert out["principal"] == "api@example.com"
        assert out["caused_by"] == str(peer_id)
        assert cast(dict[str, object], out["old"])["labels"] == ["a"]
        assert cast(dict[str, object], out["new"])["experiment_codechanges"] == [
            str(old_codechanges),
        ]
        assert cast(dict[str, object], out["new"])["peer_id"] == str(peer_id)
        assert cast(dict[str, object], out["new"])["marginal_cost"] == {
            "agent_usd": 2.0,
            "resource_usd": 3.0,
        }

    def test_peer_ref_and_isoformat(self) -> None:
        peer_id = new_uuid()
        created = datetime(2026, 5, 18, tzinfo=UTC)
        row = {
            "peer_kind": "Belief",
            "peer_seq": 4,
            "peer_title": None,
            "peer_status": "active",
            "peer_judgement": "proven",
            "peer_created": created,
            "peer_priority": None,
            "peer_cli_session_id": None,
        }
        assert web._peer_ref(cast("asyncpg.Record", row), peer_id) == {
            "id": str(peer_id),
            "kind": "Belief",
            "seq": 4,
            "title": "",
            "status": "active",
            "judgement": "proven",
            "peer_created": created.isoformat(),
        }
        issue = {
            **row,
            "peer_kind": "Issue",
            "peer_judgement": None,
            "peer_priority": 0,
        }
        # Priority 0 is the most urgent, not an absent one.
        assert (
            web._peer_ref(cast("asyncpg.Record", issue), peer_id)["peer_priority"] == 0
        )
        # A session names the agent it holds as its parent's records do.
        session = {
            **row,
            "peer_kind": "AgentSession",
            "peer_judgement": None,
            "peer_cli_session_id": "agent-a4e92ea6a0f453a03",
        }
        assert (
            web._peer_ref(cast("asyncpg.Record", session), peer_id)["cli_session_id"]
            == "agent-a4e92ea6a0f453a03"
        )
        assert web._isoformat(datetime(2026, 5, 18, tzinfo=UTC)).startswith("2026")
        assert web._isoformat("x") == "x"


class TestEdgeHelpers:
    @pytest.mark.asyncio
    async def test_edges_and_backlinks_group_refs(self) -> None:
        target_id = new_uuid()
        peer_id = new_uuid()
        conn = make_conn()
        conn.fetch = AsyncMock(
            side_effect=[
                [
                    {
                        "to_id": peer_id,
                        "edge_kind": "narrows",
                        "priority": 10,
                        "note": "edge note",
                        "valence": 0.5,
                        "labels": ["edge-label"],
                        "peer_kind": "Issue",
                        "peer_seq": 2,
                        "peer_title": "peer",
                        "peer_status": "active",
                        "peer_judgement": None,
                        "peer_created": datetime(2026, 5, 18, tzinfo=UTC),
                        "peer_priority": 20,
                        "peer_cli_session_id": None,
                    },
                ],
                [
                    {
                        "from_id": peer_id,
                        "edge_kind": "requires",
                        "priority": None,
                        "note": "",
                        "valence": None,
                        "labels": [],
                        "peer_kind": "Issue",
                        "peer_seq": 3,
                        "peer_title": "back",
                        "peer_status": "complete",
                        "peer_judgement": None,
                        "peer_created": datetime(2026, 5, 19, tzinfo=UTC),
                        "peer_priority": None,
                        "peer_cli_session_id": None,
                    },
                ],
            ],
        )
        edges = await web._grouped_edges(
            cast(Conn, conn),
            target_id,
            direction="outbound",
        )
        backlinks = await web._grouped_edges(
            cast(Conn, conn),
            target_id,
            direction="inbound",
        )
        edge = cast(list[dict[str, object]], edges["narrows"])[0]
        # The edge's priority and the peer's own ride side by side.
        assert (edge["priority"], edge["peer_priority"]) == (10, 20)
        assert edge["note"] == "edge note"
        assert edge["valence"] == 0.5
        assert edge["labels"] == ["edge-label"]
        assert cast(list[dict[str, object]], backlinks["requires"])[0]["seq"] == 3


class TestRoutes:
    @pytest.mark.asyncio
    async def test_web_search_empty_and_with_kind(self) -> None:
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        assert (
            await web.web_search(
                cast(Request, request),
                q="   ",
                identity=_TEST_IDENTITY,
            )
            == []
        )

        engine.conn.fetch.return_value = [_inquiry_row()]
        rows = await web.web_search(
            cast(Request, request),
            q="hello",
            identity=_TEST_IDENTITY,
            kind="Issue",
            limit=3,
        )
        assert rows[0]["title"] == "title"
        assert engine.conn.fetch.await_args is not None
        sql, *params = engine.conn.fetch.await_args.args
        assert isinstance(sql, str)
        assert "kind = $2" in sql
        assert params == ["%hello%", "Issue", 3]

    @pytest.mark.asyncio
    async def test_web_search_bounds_db_cost_with_statement_timeout(self) -> None:
        # A field-scoped ``~*`` regex runs POSIX-side in Postgres, where a
        # pathological pattern can backtrack catastrophically and pin the
        # connection. Python ``re.compile`` only checks syntax, not DB cost.
        # The search must cap each query with ``SET LOCAL statement_timeout``
        # (which requires the query to run inside a transaction) so a viewer
        # cannot DoS the cluster with one expensive regex.
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        engine.conn.fetch = AsyncMock(return_value=[_inquiry_row()])
        await web.web_search(
            cast(Request, request),
            q="title:^(a+)+$",
            identity=_TEST_IDENTITY,
        )
        executed = [
            s
            for c in engine.conn.execute.call_args_list
            for s in c.args[:1]
            if isinstance(s, str)
        ]
        timeouts = [s for s in executed if "statement_timeout" in s.lower()]
        assert timeouts, (
            "search must SET LOCAL statement_timeout to bound per-query DB cost"
        )
        assert any("SET LOCAL" in s for s in timeouts), (
            "the timeout must be SET LOCAL so it is scoped to the search tx"
        )
        # SET LOCAL only takes effect inside a transaction, so the search must
        # open one (BEGIN ... COMMIT) around the bounded query.
        assert "BEGIN" in executed, "SET LOCAL requires the query to run in a tx"

    @pytest.mark.asyncio
    async def test_web_search_reports_an_invalid_pattern_as_400(self) -> None:
        # Postgres answers an invalid regex with SQLSTATE 2201B
        # (``InvalidRegularExpressionError``, a ``DataError``) -- NOT the
        # 42601 ``PostgresSyntaxError`` the phrase "syntax error" suggests.
        # The two classes are unrelated, so a guard written against the
        # plausible one never fires and the caller gets a 500.
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        # Only the SEARCH query fails. ``tx`` rolls back through ``fetch`` as
        # well, so a blanket ``side_effect`` would break the cleanup too and
        # bury the 400 under the rollback's own error.
        engine.conn.fetch = AsyncMock(
            side_effect=[
                asyncpg.InvalidRegularExpressionError(
                    "invalid regular expression: invalid embedded option",
                ),
                [],
            ],
        )
        with pytest.raises(HTTPException) as caught:
            await web.web_search(
                cast(Request, request),
                q="title:(?P<n>a)",
                identity=_TEST_IDENTITY,
            )
        assert caught.value.status_code == 400

    @pytest.mark.asyncio
    async def test_web_search_lets_a_server_fault_through(self) -> None:
        # A generated-SQL defect is our bug. Relabelling it 400 would hide a
        # server fault behind a client error.
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        engine.conn.fetch = AsyncMock(
            side_effect=[
                asyncpg.PostgresSyntaxError('syntax error at or near "FROM"'),
                [],
            ],
        )
        with pytest.raises(asyncpg.PostgresSyntaxError):
            await web.web_search(
                cast(Request, request),
                q="title:^a",
                identity=_TEST_IDENTITY,
            )

    def test_more_foci_than_a_read_takes_are_refused_before_it_runs(self) -> None:
        engine = FakeEngine()
        app = FastAPI()
        app.state.engine = engine
        app.state.store = _store(engine)
        web.attach(app)
        app.dependency_overrides[current_user] = _viewer
        client = TestClient(app)

        response = client.get(
            "/api/web/graph",
            params=tuple(("focus", "Issue/1") for _ in range(web.MOST_FOCI + 1)),
        )

        assert response.status_code == 422, response.text
        engine.conn.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_worked_on_reads_the_readers_own_changes_through_its_access(
        self,
    ) -> None:
        engine = FakeEngine()
        request = _request(_store(engine), engine)
        key_id = new_uuid()
        engine.conn.fetch.side_effect = [[{"id": key_id}], []]

        await web.web_worked_on(
            cast(Request, request),
            identity=_TEST_IDENTITY,
            limit=7,
        )

        assert engine.conn.fetch.await_count == 2
        key_call, work_call = engine.conn.fetch.await_args_list
        assert "FROM api_keys k" in str(key_call.args[0])
        assert key_call.args[1:] == (_TEST_IDENTITY.email,)
        sql = str(work_call.args[0])
        # Matches the partial index predicate with static literals and gates on
        # ``inquiry_read_filter`` after grouping by subject_id.
        assert f"AND c.kind NOT IN {web._NOT_WORK_SQL}" in sql
        assert "c.api_key_id = ANY($2::uuid[])" in sql
        assert "c.api_key_id IS NULL AND c.actor = $3" in sql
        assert "@> ARRAY['workspace']::text[] ORDER BY" in sql
        assert work_call.args[1:4] == (7, [key_id], _TEST_IDENTITY.email)
        executed = [str(c.args[0]) for c in engine.conn.execute.call_args_list]
        assert any("SET LOCAL statement_timeout" in s for s in executed)

    @pytest.mark.asyncio
    async def test_heavy_read_bulkhead_fails_fast_with_503_when_saturated(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        monkeypatch.setattr(web, "_HEAVY_READ_ACQUIRE_TIMEOUT_SEC", 0.01)
        store.heavy_read_semaphore = asyncio.Semaphore(0)

        with pytest.raises(HTTPException) as caught:
            await web.web_worked_on(
                cast(Request, request),
                identity=_TEST_IDENTITY,
                limit=5,
            )

        assert caught.value.status_code == 503
        assert caught.value.headers == {"Retry-After": "2"}
        engine.conn.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [0, 101])
    async def test_worked_on_refuses_a_limit_outside_1_to_100(self, limit: int) -> None:
        engine = FakeEngine()
        request = _request(_store(engine), engine)

        with pytest.raises(HTTPException) as caught:
            await web.web_worked_on(
                cast(Request, request),
                identity=_TEST_IDENTITY,
                limit=limit,
            )

        assert (caught.value.status_code, caught.value.detail) == (
            400,
            "limit must be in [1, 100]",
        )
        engine.conn.fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recent_lookup_and_get_routes(self) -> None:
        target_id = new_uuid()
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        engine.conn.fetch.return_value = [_change_row(principal="api@example.com")]
        recent = await web.web_recent_changes(
            cast(Request, request),
            identity=_TEST_IDENTITY,
            limit=1,
        )
        assert recent[0]["actor"] == "alice"
        assert recent[0]["principal"] == "api@example.com"
        assert engine.conn.fetch.call_args is not None
        sql = engine.conn.fetch.call_args.args[0]
        assert isinstance(sql, str)
        assert "LEFT JOIN api_keys" in sql

        engine.conn.fetchval = AsyncMock(return_value="Issue")
        assert await web.web_lookup(
            target_id,
            cast(Request, request),
            identity=_TEST_IDENTITY,
        ) == {"kind": "Issue", "id": str(target_id)}
        engine.conn.fetchval = AsyncMock(return_value=None)
        with pytest.raises(HTTPException):
            await web.web_lookup(
                target_id,
                cast(Request, request),
                identity=_TEST_IDENTITY,
            )

        engine.conn.fetchrow = AsyncMock(return_value=_inquiry_row(id=target_id))
        engine.conn.fetch = AsyncMock(side_effect=[[], [], [_change_row()]])
        detail = await web.web_get(
            target_id,
            cast(Request, request),
            identity=_TEST_IDENTITY,
        )
        assert cast(dict[str, object], detail["self"])["id"] == str(target_id)
        assert detail["edges"] == {}
        assert detail["backlinks"] == {}
        assert len(cast(list[object], detail["changes"])) == 1
        engine.conn.fetchrow = AsyncMock(return_value=None)
        with pytest.raises(HTTPException):
            await web.web_get(
                target_id,
                cast(Request, request),
                identity=_TEST_IDENTITY,
            )

    @pytest.mark.asyncio
    async def test_web_get_breaks_change_time_ties_by_id(self) -> None:
        # Changes can share ``created``; ordering by it alone left their order,
        # and which of them made the 50-row page, to the planner (R21).
        target_id = new_uuid()
        engine = FakeEngine()
        request = _request(_store(engine), engine)
        engine.conn.fetchrow = AsyncMock(return_value=_inquiry_row(id=target_id))
        engine.conn.fetch.return_value = []
        await web.web_get(target_id, cast(Request, request), identity=_TEST_IDENTITY)
        changes_sql = engine.conn.fetch.call_args_list[-1].args[0]
        assert isinstance(changes_sql, str)
        assert "ORDER BY c.created DESC, c.id DESC LIMIT 50" in changes_sql

    @pytest.mark.asyncio
    async def test_web_graph_returns_nodes_and_edges(self) -> None:
        # The graph endpoint is the aggregate the SPA paints from: each inquiry
        # as a typed node (oldest first, so a replay animation adds them in
        # creation order) plus each edge as a typed directed link. Nodes carry
        # only the light projection the graph view needs (id, kind, seq, title,
        # created), not the full per-kind detail.
        early = datetime(2026, 5, 18, 8, tzinfo=UTC)
        late = datetime(2026, 5, 18, 9, tzinfo=UTC)
        root_id, child_id = new_uuid(), new_uuid()
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        edge_rows = [
            {
                "from_id": child_id,
                "to_id": root_id,
                "edge_kind": "favors",
                "valence": 0.4,
            },
        ]
        engine.conn.fetch.side_effect = [
            [
                {
                    "id": root_id,
                    "kind": "Belief",
                    "seq": 1,
                    "title": "root",
                    "status": "active",
                    "created": early,
                    "belief_judgement": "proven",
                    "belief_confidence": 0.8,
                },
                {
                    "id": child_id,
                    "kind": "WebSearch",
                    "seq": 2,
                    "title": "child",
                    "status": "complete",
                    "created": late,
                    "belief_judgement": None,
                    "belief_confidence": None,
                },
            ],
            edge_rows,
        ]
        graph = await web.web_graph(
            cast(Request, request),
            identity=_TEST_IDENTITY,
            limit=2,
        )
        nodes = cast(list[dict[str, object]], graph["nodes"])
        edges = graph["edges"]
        assert [n["id"] for n in nodes] == [str(root_id), str(child_id)]
        assert nodes[0] == {
            "id": str(root_id),
            "kind": "Belief",
            "seq": 1,
            "title": "root",
            "status": "active",
            "created": early.isoformat(),
            "judgement": "proven",
            "confidence": 0.8,
        }
        # A non-Belief node omits the belief-only fields entirely.
        assert "judgement" not in nodes[1]
        assert "confidence" not in nodes[1]
        assert edges == [
            {
                "from_id": str(child_id),
                "to_id": str(root_id),
                "edge_kind": "favors",
                "valence": 0.4,
            },
        ]
        # Nodes must be ordered by ``created`` ascending so the replay
        # animation lands them in the order they were authored.
        node_sql = engine.conn.fetch.call_args_list[0].args[0]
        assert isinstance(node_sql, str)
        assert node_sql.endswith("ORDER BY created ASC, id ASC")
        # Edges are read for exactly the returned nodes.
        assert engine.conn.fetch.call_args_list[1].args[1] == [root_id, child_id]

    @pytest.mark.asyncio
    async def test_web_graph_omits_null_valence(self) -> None:
        # ``valence`` is non-NULL only on ``proves`` / ``favors`` citations; a
        # structural edge stores NULL there and the node must omit the key
        # rather than carry a null the SPA would have to special-case.
        a, b = new_uuid(), new_uuid()
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        engine.conn.fetch = AsyncMock(
            side_effect=[
                [],
                [{"from_id": a, "to_id": b, "edge_kind": "narrows", "valence": None}],
            ],
        )
        graph = await web.web_graph(
            cast(Request, request),
            identity=_TEST_IDENTITY,
            limit=1,
        )
        assert graph["edges"] == [
            {"from_id": str(a), "to_id": str(b), "edge_kind": "narrows"},
        ]

    @pytest.mark.asyncio
    async def test_web_graph_takes_any_limit_from_1(self) -> None:
        # ``limit=0`` served the whole graph to any viewer (S11), so a limit
        # below 1 is refused. Above it there is no top: the graph view lets a
        # person type any count, and the answer is still at most ``limit`` nodes.
        engine = FakeEngine()
        store = _store(engine)
        request = _request(store, engine)
        engine.conn.fetch = AsyncMock(return_value=[])
        for bad in (-1, 0):
            with pytest.raises(HTTPException) as caught:
                await web.web_graph(
                    cast(Request, request),
                    identity=_TEST_IDENTITY,
                    limit=bad,
                )
            assert caught.value.status_code == 400
        for limit in (1, 5_001, 1_000_000):
            graph = await web.web_graph(
                cast(Request, request),
                identity=_TEST_IDENTITY,
                limit=limit,
            )
            assert graph == {"nodes": [], "edges": []}
            assert engine.conn.fetch.call_args_list[-2].args[1] == limit

    @pytest.mark.asyncio
    async def test_subscribe_ends_once_its_caller_signs_out(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        engine = FakeEngine()
        engine.conn.fetchval = AsyncMock(return_value=True)
        streamed: dict[str, object] = {}
        monkeypatch.setattr(web, "iter_sse_events", partial(_streamed, streamed))
        request = _request(_store(engine), engine)
        _ = await web.web_subscribe(cast(Request, request), identity=_TEST_IDENTITY)
        is_active = cast("Callable[[], Awaitable[bool]]", streamed["is_active"])

        monkeypatch.setattr(
            auth,
            "request_user",
            AsyncMock(return_value=_TEST_IDENTITY),
        )
        before = await is_active()
        monkeypatch.setattr(
            auth,
            "request_user",
            AsyncMock(side_effect=HTTPException(status_code=401)),
        )

        assert (before, await is_active()) == (True, False)

    @pytest.mark.asyncio
    async def test_subscribe_carries_the_callers_host_changes_alone(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The stream follows the caller's own host list, and no other account's."""
        engine = FakeEngine()
        streamed: dict[str, object] = {}
        monkeypatch.setattr(web, "iter_sse_events", partial(_streamed, streamed))
        request = _request(_store(engine), engine)
        _ = await web.web_subscribe(cast(Request, request), identity=_TEST_IDENTITY)
        hosts = cast("AsyncGenerator[int] | None", streamed.get("hosts"))
        assert hosts is not None
        changes = request.app.state.host_changes

        changes.bump("someone-else@example.com")
        changes.bump(_TEST_IDENTITY.email)
        changes.bump(_TEST_IDENTITY.email)

        async with asyncio.timeout(5):
            assert await anext(hosts) == changes.version(_TEST_IDENTITY.email)
        assert changes.version(_TEST_IDENTITY.email) != changes.version(
            "someone-else@example.com",
        )
        await hosts.aclose()

    @pytest.mark.asyncio
    async def test_subscribe_streams_sse(self) -> None:
        engine = FakeEngine()
        # The database says the viewer reads the row.
        engine.conn.fetchval = AsyncMock(return_value=True)
        subject_id = new_uuid()
        engine.listen_messages = [json.dumps({"id": str(subject_id)})]
        request = _request(_store(engine), engine)
        response = await web.web_subscribe(
            cast(Request, request),
            identity=_TEST_IDENTITY,
        )
        chunks: list[bytes] = []
        async for chunk in response.body_iterator:
            assert isinstance(chunk, bytes)
            chunks.append(chunk)
        # Wire shape is ``{"id": ...}`` JSON -- the SPA's onmessage does
        # ``JSON.parse(e.data).id``, so a bare uuid silently breaks it.
        assert b"".join(chunks) == (
            f': open\n\ndata: {{"id": "{subject_id}"}}\n\n'.encode()
        )

    @pytest.mark.asyncio
    async def test_subscribe_holds_back_a_hidden_transcripts_ping_from_a_viewer(
        self,
    ) -> None:
        engine = FakeEngine()
        # The database says the viewer reads the row, and the session once they hold
        # its audience.
        engine.conn.fetchval = AsyncMock(return_value=True)
        hidden, shown = new_uuid(), new_uuid()
        engine.listen_messages = [
            json.dumps({"id": str(hidden), "audience": "staff"}),
            json.dumps({"id": str(shown)}),
        ]
        request = _request(_store(engine), engine)

        async def relayed(audiences: frozenset[str]) -> list[str | bytes | memoryview]:
            response = await web.web_subscribe(
                cast(Request, request),
                identity=replace(_TEST_IDENTITY, read_audiences=audiences),
            )
            return [chunk async for chunk in response.body_iterator]

        def frame(subject: uuid.UUID) -> bytes:
            return f'data: {{"id": "{subject}"}}\n\n'.encode()

        assert await relayed(frozenset({"open"})) == [b": open\n\n", frame(shown)]
        assert await relayed(frozenset({"open", "staff"})) == [
            b": open\n\n",
            frame(hidden),
            frame(shown),
        ]

    def test_without_the_app_the_old_paths_serve_nothing(self, tmp_path: Path) -> None:
        # The old pages are gone. Without ``--app-dir`` there is no ``/trax/`` to
        # send their paths to, so each answers 404, even where an old build's
        # files still lie in the assets directory; the read API stays.
        for name in ("index", "graph", "console", "me", "admin"):
            (tmp_path / f"{name}.html").write_text(name)
        (tmp_path / "static").mkdir()
        (tmp_path / "static" / "app.js").write_text("// old")
        app = FastAPI()
        web.attach(app, assets_dir=tmp_path)
        client = TestClient(app, follow_redirects=False)
        for path in (
            "/",
            "/me",
            "/admin",
            "/graph",
            "/console",
            "/app/",
            "/static/app.js",
        ):
            assert client.get(path).status_code == 404, path
        paths = registered_paths(app)
        for path in ("/api/web/search", "/api/web/graph", "/api/web/feed"):
            assert path in paths, path

    def test_static_dir_serves_files_written_after_deploy(self, tmp_path: Path) -> None:
        # The runtime --static-dir serves files written after deploy from a
        # path the source tree never sees (the demo's report.html link).
        runtime = tmp_path / "runtime"
        runtime.mkdir()
        (runtime / "report.html").write_text("<html>report</html>")
        app = FastAPI()
        web.attach(app, assets_dir=tmp_path, static_dir=runtime)
        client = TestClient(app)
        response = client.get("/static/report.html")
        assert response.status_code == 200
        assert response.text == "<html>report</html>"
        # The mount is named, so a template can ask for a static file by name.
        assert (
            str(app.url_path_for("static", path="report.html")) == "/static/report.html"
        )

    def test_attach_is_idempotent(self, tmp_path: Path) -> None:
        # ``server.py`` calls ``attach`` on the module-global app; a second
        # call (re-import, test reuse, future hot-reload) must not duplicate
        # routes (TRK-SRV-002). Exactly one ``/api/web/search`` route.
        app = FastAPI()
        web.attach(app, assets_dir=tmp_path)
        web.attach(app, assets_dir=tmp_path)
        search_routes = [
            path for path, _ in iter_routes(app) if path == "/api/web/search"
        ]
        assert len(search_routes) == 1

    @pytest.mark.asyncio
    async def test_subscribe_skips_undecodable_payloads(self) -> None:
        engine = FakeEngine()
        engine.conn.fetchval = AsyncMock(return_value=True)
        good_id = new_uuid()
        engine.listen_messages = [
            "not-json",
            json.dumps({"no_id_field": True}),
            json.dumps({"id": str(good_id)}),
        ]
        request = _request(_store(engine), engine)
        response = await web.web_subscribe(
            cast(Request, request),
            identity=_TEST_IDENTITY,
        )
        chunks = [chunk async for chunk in response.body_iterator]
        # Only the well-formed payload survives.
        assert chunks == [b": open\n\n", f'data: {{"id": "{good_id}"}}\n\n'.encode()]


class TestFeedRoute:
    @pytest.mark.asyncio
    async def test_next_after_is_last_event_composite_cursor(self) -> None:
        early = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        late = datetime(2026, 6, 1, 12, 5, tzinfo=UTC)
        last_session = new_uuid()
        events = [
            FeedEvent(
                session_id=new_uuid(),
                actor="scientist",
                rooms=["sear"],
                cli="codex",
                seq=0,
                kind="UserMessage",
                created=early,
            ),
            FeedEvent(
                session_id=last_session,
                actor="eng",
                seq=3,
                kind="AssistantMessage",
                created=late,
            ),
        ]
        store = AsyncMock()
        store.read_feed = AsyncMock(return_value=events)
        request = _request(store, FakeEngine())
        resp = await web.web_feed(cast(Request, request), identity=_TEST_IDENTITY)
        # next_after is the full composite key of the newest event, so a same-
        # ``created`` tie split across the page boundary is not skipped.
        assert resp.next_after is not None
        assert resp.next_after.created == late
        assert resp.next_after.session_id == last_session
        assert resp.next_after.seq == 3
        assert [e.actor for e in resp.events] == ["scientist", "eng"]

    @pytest.mark.asyncio
    async def test_empty_feed_next_after_echoes_supplied_cursor(self) -> None:
        created = datetime(2026, 6, 1, tzinfo=UTC)
        session_id = new_uuid()
        store = AsyncMock()
        store.read_feed = AsyncMock(return_value=[])
        request = _request(store, FakeEngine())
        resp = await web.web_feed(
            cast(Request, request),
            identity=_TEST_IDENTITY,
            after_created=created,
            after_session=session_id,
            after_seq=5,
        )
        # An empty page echoes the supplied cursor (does not rewind the tail).
        assert resp.next_after is not None
        assert resp.next_after.created == created
        assert resp.next_after.session_id == session_id
        assert resp.next_after.seq == 5
        assert resp.events == []

    @pytest.mark.asyncio
    async def test_empty_feed_no_cursor_is_none(self) -> None:
        store = AsyncMock()
        store.read_feed = AsyncMock(return_value=[])
        request = _request(store, FakeEngine())
        resp = await web.web_feed(cast(Request, request), identity=_TEST_IDENTITY)
        assert resp.next_after is None
        assert resp.events == []

    @pytest.mark.asyncio
    async def test_partial_cursor_is_rejected(self) -> None:
        store = AsyncMock()
        request = _request(store, FakeEngine())
        # All three cursor parts must be given together.
        with pytest.raises(HTTPException):
            await web.web_feed(
                cast(Request, request),
                identity=_TEST_IDENTITY,
                after_created=datetime(2026, 6, 1, tzinfo=UTC),
            )

    @pytest.mark.asyncio
    async def test_rejects_bad_limit(self) -> None:
        store = AsyncMock()
        request = _request(store, FakeEngine())
        for bad in (0, 5000):
            with pytest.raises(HTTPException):
                await web.web_feed(
                    cast(Request, request),
                    identity=_TEST_IDENTITY,
                    limit=bad,
                )


class TestFeedReads:
    """The feed, its facets and its histogram take one set of repeatable filters."""

    def test_backward_feed_cursor_reaches_the_store_whole(self) -> None:
        store = _FeedStore()
        store.read_feed.return_value = []
        client = self._client(store)
        session = new_uuid()
        created = datetime(2026, 6, 1, tzinfo=UTC)
        response = client.get(
            "/api/web/feed",
            params={
                "tail": "true",
                "before_created": created.isoformat(),
                "before_session": str(session),
                "before_part": 1,
                "before_seq": 7,
            },
        )
        assert response.status_code == 200
        assert store.read_feed.call_args_list[-1].kwargs.get("before") == (
            created,
            session,
            1,
            7,
        )

    def test_backward_feed_cursor_requires_every_component(self) -> None:
        store = _FeedStore()
        client = self._client(store)
        cursor = {
            "before_created": "2026-06-01T00:00:00Z",
            "before_session": str(new_uuid()),
            "before_part": "0",
            "before_seq": "7",
        }
        for missing in cursor:
            response = client.get(
                "/api/web/feed",
                params={key: value for key, value in cursor.items() if key != missing},
            )
            assert response.status_code == 400, missing
            assert "before_" in response.text
        store.read_feed.assert_not_called()

    @classmethod
    def _client(cls, store: _FeedStore) -> TestClient:
        app = FastAPI()
        app.state.engine = FakeEngine()
        app.state.store = store
        web.attach(app)
        app.dependency_overrides[current_user] = _viewer
        return TestClient(app)

    def test_each_filter_repeats_and_one_room_or_actor_still_filters(self) -> None:
        store = _FeedStore()
        store.read_feed.return_value = []
        client = self._client(store)

        def fake_scope(*params: tuple[str, str]) -> FeedScope:
            response = client.get("/api/web/feed", params=params)
            assert response.status_code == 200, response.text
            scope = store.read_feed.call_args_list[-1].kwargs["scope"]
            assert isinstance(scope, FeedScope)
            return scope

        assert fake_scope(
            ("actor", "a"),
            ("actor", "b"),
            ("room", "lab"),
            ("cli", "codex"),
            ("kind", "ToolCall"),
            ("kind", "UserMessage"),
        ) == FeedScope(
            actors=("a", "b"),
            rooms=("lab",),
            clis=("codex",),
            kinds=("ToolCall", "UserMessage"),
            reader=_TEST_READER,
        )
        assert fake_scope(("room", "lab"), ("actor", "eng")) == FeedScope(
            actors=("eng",),
            rooms=("lab",),
            reader=_TEST_READER,
        )
        assert fake_scope() == replace(WHOLE_FEED, reader=_TEST_READER)

    def test_each_read_is_scoped_to_the_reader_its_caller_is(self) -> None:
        store = self._histogram_store()
        store.read_feed.return_value = []
        store.read_feed_facets.return_value = FeedFacetsResponse(
            actors=[],
            rooms=[],
            kinds=[],
        )
        reads = {
            "/api/web/feed": store.read_feed,
            "/api/web/feed/facets": store.read_feed_facets,
            "/api/web/feed/histogram": store.read_feed_histogram,
        }
        app = FastAPI()
        app.state.engine = FakeEngine()
        app.state.store = store
        web.attach(app)
        client = TestClient(app)

        for audiences in (
            frozenset({"open", "private"}),
            frozenset({"open", "private", "staff"}),
        ):
            caller = replace(_TEST_IDENTITY, read_audiences=audiences)

            async def identity(caller: AuthIdentity = caller) -> AuthIdentity:
                return caller

            app.dependency_overrides[current_user] = identity
            for path, read in reads.items():
                assert client.get(path).status_code == 200, path
                scope = read.call_args_list[-1].kwargs["scope"]
                assert isinstance(scope, FeedScope)
                assert scope.reader == SessionReader(
                    audiences=audiences,
                    email=_TEST_IDENTITY.email,
                    oversight="staff" in audiences,
                    hidden=False,
                ), path

    def test_feed_whose_mine_keeps_the_callers_sessions(self) -> None:
        """Every read narrows to the caller's own account, whatever else is named."""
        scopes = self._scopes({"whose": "mine", "cli": "codex"})

        assert (
            scopes
            == [
                FeedScope(
                    clis=("codex",),
                    account=_TEST_IDENTITY.email,
                    reader=_TEST_READER,
                ),
            ]
            * 3
        )

    def test_feed_whose_campaigns_keeps_sessions_of_briefs_labelled_with_the_asker(
        self,
    ) -> None:
        scopes = self._scopes({"whose": "campaigns"})

        assert (
            scopes == [FeedScope(asker=_TEST_IDENTITY.email, reader=_TEST_READER)] * 3
        )

    def test_feed_whose_everyone_is_the_default(self) -> None:
        """Everyone is every session the caller reads; ``hidden`` keeps private ones."""
        store = self._histogram_store()
        store.read_feed.return_value = []
        store.read_feed_facets.return_value = FeedFacetsResponse(
            actors=[],
            rooms=[],
            kinds=[],
        )
        with self._client(store) as client:
            named = self._read_scopes(client, store, params={"whose": "everyone"})
            hidden = self._read_scopes(client, store, params={"hidden": "true"})
            default = self._read_scopes(client, store, params={})
            assert named == default == [FeedScope(reader=_TEST_READER)] * 3
            assert hidden == [FeedScope(reader=replace(_TEST_READER, hidden=True))] * 3
            assert (
                client.get("/api/web/feed", params={"whose": "theirs"}).status_code
                == 422
            )

    def _scopes(self, params: dict[str, str]) -> list[FeedScope]:
        """Return the scope each of the feed, its facets and histogram was read with."""
        store = self._histogram_store()
        store.read_feed.return_value = []
        store.read_feed_facets.return_value = FeedFacetsResponse(
            actors=[],
            rooms=[],
            kinds=[],
        )
        with self._client(store) as client:
            return self._read_scopes(client, store, params=params)

    def _read_scopes(
        self,
        client: TestClient,
        store: _FeedStore,
        *,
        params: dict[str, str],
    ) -> list[FeedScope]:
        """Read all three endpoints through the same app and client."""
        scopes: list[FeedScope] = []
        for path, read in (
            ("/api/web/feed", store.read_feed),
            ("/api/web/feed/facets", store.read_feed_facets),
            ("/api/web/feed/histogram", store.read_feed_histogram),
        ):
            assert client.get(path, params=params).status_code == 200, path
            scope = read.call_args_list[-1].kwargs["scope"]
            assert isinstance(scope, FeedScope)
            scopes.append(scope)
        return scopes

    def test_the_feed_keeps_only_conversation_when_asked(self) -> None:
        store = _FeedStore()
        store.read_feed.return_value = []
        client = self._client(store)

        for params, conversation in (
            (dict[str, str](), False),
            ({"conversation": "true"}, True),
        ):
            response = client.get("/api/web/feed", params=params)
            assert response.status_code == 200, response.text
            assert (
                store.read_feed.call_args_list[-1].kwargs["conversation"]
                is conversation
            )

    def test_a_canvas_filters_all_three_reads_to_its_callers_agents(self) -> None:
        store = self._histogram_store()
        store.read_feed.return_value = []
        store.read_feed_facets.return_value = FeedFacetsResponse(
            actors=[],
            rooms=[],
            kinds=[],
        )
        client = self._client(store)
        canvas = uuid.uuid4()
        wanted = FeedScope(
            canvas=CanvasAgents(canvas_id=canvas, user_id=_TEST_IDENTITY.user_id),
            kinds=("ToolCall",),
            reader=_TEST_READER,
        )

        for path, read in (
            ("/api/web/feed", store.read_feed),
            ("/api/web/feed/facets", store.read_feed_facets),
            ("/api/web/feed/histogram", store.read_feed_histogram),
        ):
            response = client.get(
                path,
                params={"canvas": str(canvas), "kind": "ToolCall"},
            )
            assert response.status_code == 200, response.text
            assert read.call_args_list[-1].kwargs["scope"] == wanted
        assert client.get("/api/web/feed", params={"canvas": "x"}).status_code == 422

    def test_facets_count_a_window_under_the_filters(self) -> None:
        store = _FeedStore()
        store.read_feed_facets.return_value = FeedFacetsResponse(
            actors=[],
            rooms=[],
            kinds=[],
        )
        client = self._client(store)
        window = (("since", "2026-10-01T00:00:00Z"), ("until", "2026-10-02T00:00:00Z"))

        response = client.get(
            "/api/web/feed/facets",
            params=(*window, ("cli", "codex")),
        )

        assert response.status_code == 200, response.text
        assert response.json() == {"actors": [], "rooms": [], "kinds": []}
        assert store.read_feed_facets.call_args_list[-1].kwargs == {
            "since": datetime(2026, 10, 1, tzinfo=UTC),
            "until": datetime(2026, 10, 2, tzinfo=UTC),
            "scope": FeedScope(clis=("codex",), reader=_TEST_READER),
        }
        backwards = (("since", window[1][1]), ("until", window[0][1]))
        assert client.get("/api/web/feed/facets", params=backwards).status_code == 400

    def test_facets_answer_the_stores_counts_as_they_are(self) -> None:
        store = _FeedStore()
        store.read_feed_facets.return_value = FeedFacetsResponse(
            actors=[
                FeedActorFacet(
                    actor="quiet",
                    session_id=new_uuid(),
                    cli="claude",
                    rooms=[],
                    count=1,
                    conversation=1,
                    last=datetime(2026, 10, 1, tzinfo=UTC),
                    ended=None,
                ),
            ],
            rooms=[],
            kinds=[],
        )
        client = self._client(store)

        response = client.get("/api/web/feed/facets")

        assert response.status_code == 200, response.text
        assert response.json() == store.read_feed_facets.return_value.model_dump(
            mode="json",
        )
        store.engine.conn.fetch.assert_not_awaited()

    def test_a_renamed_class_is_one_kind_to_the_feed_whichever_its_rows_are_under(
        self,
    ) -> None:
        """Asked for by one name, it is read under both; counted under both, it is told as one."""
        name, other = stored_names(AgentMessage.__name__)
        store = _FeedStore()
        store.read_feed_facets.return_value = FeedFacetsResponse(
            actors=[],
            rooms=[],
            kinds=[
                FeedKindFacet(kind="ToolCall", count=4),
                FeedKindFacet(kind=name, count=2),
                FeedKindFacet(kind=other, count=3),
            ],
        )
        client = self._client(store)

        response = client.get(
            "/api/web/feed/facets",
            params=(("kind", name), ("kind", "ToolCall")),
        )

        assert response.status_code == 200, response.text
        assert response.json() == {
            "actors": [],
            "rooms": [],
            "kinds": [{"kind": name, "count": 5}, {"kind": "ToolCall", "count": 4}],
        }
        scope = store.read_feed_facets.call_args_list[-1].kwargs["scope"]
        assert isinstance(scope, FeedScope)
        assert scope.kinds == (name, other, "ToolCall")

    def test_a_histogram_has_2_to_1000_buckets_and_120_unless_asked(self) -> None:
        store = self._histogram_store()
        client = self._client(store)

        response = client.get("/api/web/feed/histogram", params={"kind": "ToolCall"})

        assert response.status_code == 200, response.text
        assert from_plain(response.json(), dict[str, object])["counts"] == [
            {"start": "2026-10-01T00:00:00Z", "count": 3},
        ]
        kwargs = store.read_feed_histogram.call_args_list[-1].kwargs
        assert {name: kwargs[name] for name in kwargs if name != "earliest"} == {
            "since": None,
            "until": None,
            "buckets": 120,
            "scope": FeedScope(kinds=("ToolCall",), reader=_TEST_READER),
        }
        for buckets, status in ((1, 400), (2, 200), (1_000, 200), (1_001, 400)):
            response = client.get(
                "/api/web/feed/histogram",
                params={"buckets": buckets},
            )
            assert response.status_code == status, buckets
        day = timedelta(days=1)
        backwards = {
            "since": (datetime.now(UTC) - day).isoformat(),
            "until": (datetime.now(UTC) - 2 * day).isoformat(),
        }
        response = client.get("/api/web/feed/histogram", params=backwards)
        assert response.status_code == 400

    def test_a_histogram_counts_at_most_the_last_week(self) -> None:
        """An earlier ``since`` starts a week back; an ``until`` before that is 400."""
        store = self._histogram_store()
        client = self._client(store)
        week = timedelta(days=7)
        month_ago = (datetime.now(UTC) - 4 * week).isoformat()

        before = datetime.now(UTC)
        response = client.get("/api/web/feed/histogram", params={"since": month_ago})
        after = datetime.now(UTC)

        assert response.status_code == 200, response.text
        earliest = store.read_feed_histogram.call_args_list[-1].kwargs["earliest"]
        assert isinstance(earliest, datetime)
        assert before - week <= earliest <= after - week
        for days, status in ((8, 400), (6, 200)):
            until = (datetime.now(UTC) - timedelta(days=days)).isoformat()
            response = client.get(
                "/api/web/feed/histogram",
                params={"since": month_ago, "until": until},
            )
            assert response.status_code == status, days

    @classmethod
    def _histogram_store(cls) -> _FeedStore:
        """Return a store whose histogram read answers one bucket."""
        store = _FeedStore()
        store.read_feed_histogram.return_value = FeedHistogramResponse(
            start=datetime(2026, 10, 1, tzinfo=UTC),
            end=datetime(2026, 10, 2, tzinfo=UTC),
            bucket_seconds=86_400,
            counts=[FeedBucket(start=datetime(2026, 10, 1, tzinfo=UTC), count=3)],
        )
        return store


class TestRouteBounds:
    @classmethod
    def _client(cls, app: FastAPI) -> TestClient:
        """Wire a viewer-role override so the route reaches its own checks."""

        async def _identity() -> AuthIdentity:
            return _TEST_IDENTITY

        app.dependency_overrides[current_user] = _identity
        return TestClient(app)

    def test_search_rejects_bad_limit(self) -> None:
        engine = FakeEngine()
        store = AsyncMock()
        app = FastAPI()
        app.state.engine = engine
        app.state.store = store
        web.attach(app)
        c = self._client(app)
        r = c.get("/api/web/search", params={"q": "x", "limit": 0})
        assert r.status_code == 400
        r = c.get("/api/web/search", params={"q": "x", "limit": 5000})
        assert r.status_code == 400

    def test_recent_changes_rejects_bad_limit(self) -> None:
        engine = FakeEngine()
        store = AsyncMock()
        app = FastAPI()
        app.state.engine = engine
        app.state.store = store
        web.attach(app)
        c = self._client(app)
        r = c.get("/api/web/recent_changes", params={"limit": 5000})
        assert r.status_code == 400

    @pytest.mark.parametrize(
        "zone",
        ["Pacific/Kiritimati", "America/Los_Angeles", "Europe/Berlin"],
    )
    def test_feed_reads_a_naive_window_as_utc(
        self,
        monkeypatch: pytest.MonkeyPatch,
        zone: str,
    ) -> None:
        """Read a naive ``since`` and ``until`` as UTC whatever the zone is."""
        store = _FeedStore()
        read_feed = store.read_feed
        read_feed.return_value = []
        app = FastAPI()
        app.state.engine = FakeEngine()
        app.state.store = store
        app.include_router(web.router, prefix="/api/web")
        c = self._client(app)
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        try:
            c.get(
                "/api/web/feed",
                params={"since": "2024-12-10T00:00:00", "until": "2024-12-11T00:00:00"},
            )
        finally:
            monkeypatch.undo()
            time.tzset()
        kwargs = read_feed.call_args_list[-1].kwargs
        since, until = kwargs["since"], kwargs["until"]
        assert isinstance(since, datetime)
        assert isinstance(until, datetime)
        assert since.tzinfo is not None
        assert until.tzinfo is not None
        assert since == datetime(2024, 12, 10, tzinfo=UTC)
        assert until == datetime(2024, 12, 11, tzinfo=UTC)

    def test_search_rejects_invalid_regex(self) -> None:
        engine = FakeEngine()
        store = AsyncMock()
        app = FastAPI()
        app.state.engine = engine
        app.state.store = store
        web.attach(app)
        c = self._client(app)
        # ``[unclosed`` is a bad regex; ``_build_term_clause`` rejects
        # it via Python ``re.compile`` before Postgres ever sees it.
        r = c.get("/api/web/search", params={"q": "title:[unclosed"})
        assert r.status_code == 400

    def test_search_rejects_unterminated_quote(self) -> None:
        engine = FakeEngine()
        store = AsyncMock()
        app = FastAPI()
        app.state.engine = engine
        app.state.store = store
        web.attach(app)
        c = self._client(app)
        # Unbalanced quote: ``shlex.split`` raises; route surfaces 400
        # instead of silently falling back to ``str.split`` which would
        # return wrong matches.
        r = c.get("/api/web/search", params={"q": 'title:"unclosed'})
        assert r.status_code == 400
        body = from_plain(r.json(), dict[str, object])
        detail = body["detail"]
        assert isinstance(detail, str)
        assert "quot" in detail

    def test_search_rejects_empty_field_value(self) -> None:
        engine = FakeEngine()
        store = AsyncMock()
        app = FastAPI()
        app.state.engine = engine
        app.state.store = store
        web.attach(app)
        c = self._client(app)
        # ``title:`` (no pattern) used to silently degrade to a bare
        # token search for ``%title:%``; now it is a 400.
        r = c.get("/api/web/search", params={"q": "title:"})
        assert r.status_code == 400
        body = from_plain(r.json(), dict[str, object])
        detail = body["detail"]
        assert isinstance(detail, str)
        assert detail == "Enter a search term after 'title:'."

    def test_search_returns_only_the_named_fields(self) -> None:
        # Each hit is a whole row, description included; the palette shows a
        # handful of its keys. A name no row carries is a 400, and another
        # kind's field is absent, as on ``GET /api/inquiries``.
        engine = FakeEngine()
        engine.conn.fetch = AsyncMock(return_value=[_inquiry_row()])
        app = FastAPI()
        app.state.engine = engine
        app.state.store = _store(engine)
        web.attach(app)
        c = self._client(app)
        query = [("q", "title"), ("kind", "Issue")]
        r = c.get(
            "/api/web/search",
            params=[
                *query,
                ("fields", "id"),
                ("fields", "title"),
                ("fields", "judgement"),
            ],
        )
        assert r.status_code == 200, r.text
        assert [set(hit) for hit in from_plain(r.json(), list[dict[str, object]])] == [
            {"id", "title"},
        ]
        r = c.get("/api/web/search", params=[*query, ("fields", "bogus")])
        assert r.status_code == 400, r.text
        assert "'bogus'" in r.text
        r = c.get(
            "/api/web/search",
            params=[*query, *(("fields", "id") for _ in range(1_001))],
        )
        assert r.status_code == 422, r.text


# ---- The sign-in page -----------------------------------------------------


def _admin_identity() -> AuthIdentity:
    return AuthIdentity(
        user_id=uuid.UUID("44444444-4444-4444-4444-444444444444"),
        api_key_id=None,
        email="admin@example.com",
        role="admin",
    )


def _viewer_identity() -> AuthIdentity:
    return AuthIdentity(
        user_id=uuid.UUID("55555555-5555-5555-5555-555555555555"),
        api_key_id=None,
        email="viewer@example.com",
        role="viewer",
    )


def _install_identity(app: FastAPI, identity: AuthIdentity | None) -> None:
    """Override ``optional_identity`` so the page routes see ``identity``."""

    async def _override() -> AuthIdentity | None:
        return identity

    app.dependency_overrides[web.optional_identity] = _override


class TestLoginPage:
    """The sign-in page as it ships, served to a signed-out visitor."""

    def test_login_page_always_serves(self, tmp_path: Path) -> None:
        (tmp_path / "login.html").write_text("LOGIN-PAGE")
        app = FastAPI()
        web.attach(app, assets_dir=tmp_path)
        # No identity install; login page is the one route that must
        # never gate on auth -- otherwise users couldn't sign in.
        r = TestClient(app).get("/auth/login_page")
        assert r.status_code == 200
        assert r.text == "LOGIN-PAGE"

    def _sign_in_page(
        self,
        tmp_path: Path,
        *,
        manifest: str | None,
        with_app: bool = True,
    ) -> tuple[TestClient, Path]:
        pages = tmp_path / "pages"
        pages.mkdir()
        (pages / "login.html").write_text(
            "<title>Sign in - {{app_name}}</title>{{app_name}}",
        )
        build = _write_build(tmp_path / "b", marker="a")
        if manifest is not None:
            (build / "manifest.webmanifest").write_text(manifest)
        app = FastAPI()
        web.attach(app, assets_dir=pages, app_dir=build if with_app else None)
        return TestClient(app), build

    def test_the_page_names_the_app_from_the_served_builds_manifest(
        self,
        tmp_path: Path,
    ) -> None:
        client, _ = self._sign_in_page(tmp_path, manifest='{"name": "Acme"}')
        assert client.get("/auth/login_page").text == (
            "<title>Sign in - Acme</title>Acme"
        )

    @pytest.mark.parametrize(
        "manifest",
        [None, "not json", "[]", "{}", '{"name": 3}', '{"name": ""}', '{"name": "  "}'],
    )
    def test_the_page_says_trackinizer_when_the_build_names_nothing(
        self,
        tmp_path: Path,
        manifest: str | None,
    ) -> None:
        client, _ = self._sign_in_page(tmp_path, manifest=manifest)
        assert client.get("/auth/login_page").text == (
            "<title>Sign in - Trackinizer</title>Trackinizer"
        )

    def test_the_page_says_trackinizer_without_an_app_directory(
        self,
        tmp_path: Path,
    ) -> None:
        client, _ = self._sign_in_page(tmp_path, manifest=None, with_app=False)
        assert (
            "Sign in - Trackinizer</title>Trackinizer"
            in client.get("/auth/login_page").text
        )

    def test_the_name_is_read_on_every_request_and_escaped(
        self,
        tmp_path: Path,
    ) -> None:
        client, build = self._sign_in_page(tmp_path, manifest='{"name": "one"}')
        assert "</title>one" in client.get("/auth/login_page").text
        (build / "manifest.webmanifest").write_text('{"name": "<b>two&"}')
        assert "</title>&lt;b&gt;two&amp;" in client.get("/auth/login_page").text

    def test_the_shipped_page_has_no_name_of_its_own(self) -> None:
        page = (Path(web.__file__).parent / "assets" / "login.html").read_text()
        assert page.count("{{app_name}}") == 2
        assert "Trackinizer" not in page

    def test_google_sign_in_waits_for_the_server_to_offer_it(self) -> None:
        # Without OAuth the button leads to a 503, or a 404 where OAuth is not
        # mounted. So it starts hidden, and the page shows it only when
        # ``/auth/login/ready`` answers 2xx: a script that never runs offers none.
        (google,) = (
            attrs
            for tag, attrs in _login_page_tags()
            if tag == "a" and attrs.get("href", "").startswith("/auth/login")
        )
        assert "hidden" in google

    def test_loads_nothing_a_signed_out_visitor_cannot(self) -> None:
        # The app's own files answer 401 to the visitor this page is for, and a
        # server without ``--app-dir`` has none, so the page carries its own look.
        urls = [
            value
            for _, attrs in _login_page_tags()
            for name, value in attrs.items()
            if name in {"href", "src"} and value
        ]
        assert urls
        assert all(url.startswith(("data:", "/auth/")) for url in urls), urls


# ---- A separately built web app at /trax/ ---------------------------------


def _write_build(root: Path, *, marker: str) -> Path:
    """Write a minimal built web app (entry page plus one asset) at ``root``."""
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(f"INDEX-{marker}")
    (root / "assets" / "app.js").write_text(f"// {marker}")
    return root


def _build_pages_and_app(tmp_path: Path) -> FastAPI:
    """Build a FastAPI with the sign-in page and an app build."""
    assets = tmp_path / "pages"
    assets.mkdir()
    (assets / "login.html").write_text("LOGIN")
    app = FastAPI()
    build = _write_build(tmp_path / "b", marker="a")
    web.attach(app, assets_dir=assets, app_dir=build)
    return app


def _build_app_dir_app(tmp_path: Path, app_dir: Path) -> FastAPI:
    """Build a fresh FastAPI serving ``app_dir`` at ``/trax/``, no sign-in page."""
    assets = tmp_path / "no-pages"
    assets.mkdir()
    app = FastAPI()
    web.attach(app, assets_dir=assets, app_dir=app_dir)
    return app


class TestAttachedRoutes:
    def test_every_route_is_get_only_and_off_the_schema(self, tmp_path: Path) -> None:
        # The UI's pages and redirects are not API; a stray method or schema entry
        # would publish them as endpoints.
        assets = tmp_path / "pages"
        assets.mkdir()
        (assets / "login.html").write_text("LOGIN")
        app = FastAPI()
        web.attach(app, assets_dir=assets, app_dir=tmp_path / "missing")
        routes = {
            r.path: r
            for r in app.routes
            if isinstance(r, APIRoute) and not r.path.startswith("/api/web")
        }
        assert set(routes) == {
            "/trax/{path:path}",
            "/app/{path:path}",
            "/",
            "/me",
            "/admin",
            "/graph",
            "/console",
            "/auth/login_page",
        }
        for route in routes.values():
            assert route.methods == {"GET"}
            assert route.include_in_schema is False

    def test_app_files_skip_the_directory_check(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Starlette ignores a falsy ``check_dir`` of any spelling, so only the
        # argument itself shows the server may start before a build exists.
        seen: list[bool] = []

        class Spy(StaticFiles):
            def __init__(self, *, directory: Path, check_dir: bool) -> None:
                seen.append(check_dir)
                super().__init__(directory=directory, check_dir=check_dir)

        monkeypatch.setattr(web, "StaticFiles", Spy)
        web._app_files(tmp_path / "missing")
        assert seen == [False]

    def test_without_an_assets_dir_the_shipped_pages_serve(
        self,
        tmp_path: Path,
    ) -> None:
        # macOS's file system ignores case, so a misspelt name would serve there
        # too; only the mounted paths show the server reads the files it ships.
        app = FastAPI()
        web.attach(app, app_dir=_write_build(tmp_path / "b", marker="a"))
        shipped = Path(web.__file__).parent / "assets"
        pages = {
            r.path: r.endpoint.page_path
            for r in app.routes
            if isinstance(r, APIRoute)
            and isinstance(r.endpoint, web._LoginPageRoute | web._DevicePageRoute)
        }
        assert pages == {
            "/auth/login_page": shipped / "login.html",
            "/auth/device": shipped / "device.html",
        }
        assert TestClient(app).get("/auth/login_page").status_code == 200


class TestDevicePage:
    """The page where a signed-in person approves a program's device login."""

    def _page_app(self, tmp_path: Path, *, manifest: str | None = None) -> FastAPI:
        pages = tmp_path / "pages"
        pages.mkdir()
        (pages / "device.html").write_text("<title>{{app_name}}</title>DEVICE")
        build = _write_build(tmp_path / "b", marker="a")
        if manifest is not None:
            (build / "manifest.webmanifest").write_text(manifest)
        app = FastAPI()
        web.attach(app, assets_dir=pages, app_dir=build)
        return app

    def test_a_signed_out_visitor_is_sent_to_sign_in_and_back_with_the_code(
        self,
        tmp_path: Path,
    ) -> None:
        app = self._page_app(tmp_path)
        _install_identity(app, None)

        r = TestClient(app, follow_redirects=False).get(
            "/auth/device",
            params={"user_code": "BCDF-GHJK"},
        )

        assert r.status_code == 302
        location = urlparse(r.headers["location"])
        assert location.path == "/auth/login_page"
        assert parse_qs(location.query)["next"] == ["/auth/device?user_code=BCDF-GHJK"]
        assert "DEVICE" not in r.text

    def test_a_signed_in_visitor_gets_the_page_named_for_the_app(
        self,
        tmp_path: Path,
    ) -> None:
        app = self._page_app(tmp_path, manifest='{"name": "<b>Acme&"}')
        _install_identity(app, _TEST_IDENTITY)

        r = TestClient(app, follow_redirects=False).get("/auth/device")

        assert r.status_code == 200
        assert r.text == "<title>&lt;b&gt;Acme&amp;</title>DEVICE"
        assert r.headers["cache-control"] == "private, no-cache"

    def test_the_route_is_get_only_and_off_the_schema(self, tmp_path: Path) -> None:
        app = self._page_app(tmp_path)

        (route,) = (
            r
            for r in app.routes
            if isinstance(r, APIRoute) and r.path == "/auth/device"
        )

        assert route.methods == {"GET"}
        assert route.include_in_schema is False

    def test_without_the_asset_no_route_is_mounted(self, tmp_path: Path) -> None:
        app = _build_app_dir_app(tmp_path, _write_build(tmp_path / "b", marker="a"))

        assert TestClient(app).get("/auth/device").status_code == 404

    def test_the_shipped_page_has_no_name_of_its_own_and_sets_only_text(self) -> None:
        page = (Path(web.__file__).parent / "assets" / "device.html").read_text()
        assert page.count("{{app_name}}") == 2
        assert "Trackinizer" not in page
        # What the page shows came from a stranger's request, so it is never markup.
        assert "innerHTML" not in page
        assert "insertAdjacentHTML" not in page
        # A code in the link only fills the field: a stranger's link must not reach the
        # review step before the person has checked the code against their terminal.
        assert "look(given)" not in page
        assert page.count("look(") == 2  # The definition, and the form's submit.
        for path in ("lookup", "approve", "deny"):
            assert f'"/auth/device/{path}"' in page

    def test_the_shipped_page_shows_the_computer_and_the_host_each_in_its_own_row(
        self,
    ) -> None:
        """Two rows sharing an id left one blank and put the other's text in the first."""
        page = (Path(web.__file__).parent / "assets" / "device.html").read_text()
        ids = re.findall(r'\bid="([^"]+)"', page)

        assert len(ids) == len(set(ids))
        assert 'el("r-hostname").textContent = view.hostname' in page
        assert 'el("r-host").textContent = view.host ?' in page

    def test_the_shipped_page_warns_before_approve_when_a_computer_becomes_a_host(
        self,
    ) -> None:
        page = (Path(web.__file__).parent / "assets" / "device.html").read_text()
        warning = page.index('<p id="r-warning" class="warning" hidden>')
        assert "in sandboxed environments" in page[warning:].partition("</p>")[0]
        assert warning < page.index('id="approve"')
        assert 'el("r-warning").hidden = !view.host;' in page


class TestAppDir:
    def test_signed_out_page_redirects_to_login_with_next(self, tmp_path: Path) -> None:
        # The login page's ``next`` is the request, query included, so a
        # signed-out visitor lands back on the app after signing in.
        app = _build_app_dir_app(tmp_path, _write_build(tmp_path / "b", marker="a"))
        _install_identity(app, None)
        client = TestClient(app, follow_redirects=False)
        for path in (
            "/trax/",
            "/trax/index.html?tab=x",
            "/trax/graph?focus=Issue/7&hops=2",
        ):
            r = client.get(path)
            assert r.status_code == 302, path
            location = urlparse(r.headers["location"])
            assert location.path == "/auth/login_page"
            assert parse_qs(location.query)["next"] == [path]

    def test_the_app_and_its_redirects_stay_out_of_the_api_schema(
        self,
        tmp_path: Path,
    ) -> None:
        app = _build_app_dir_app(tmp_path, _write_build(tmp_path / "b", marker="a"))
        schema = from_plain(app.openapi(), dict[str, object])
        paths = set(from_plain(schema["paths"], dict[str, object]))
        assert paths.isdisjoint(
            {"/", "/me", "/admin", "/graph", "/console", "/trax/{path}", "/app/{path}"},
        )
        assert "/api/web/get/{target_id}" in paths

    def test_signed_out_asset_is_401(self, tmp_path: Path) -> None:
        # A script or stylesheet cannot follow a redirect to the login page,
        # so it gets 401. A missing file answers the same, which keeps a
        # signed-out caller from probing what a build contains.
        app = _build_app_dir_app(tmp_path, _write_build(tmp_path / "b", marker="a"))
        _install_identity(app, None)
        client = TestClient(app, follow_redirects=False)
        for path in ("/trax/assets/app.js", "/trax/assets/missing.js"):
            r = client.get(path)
            assert r.status_code == 401, path
            assert "// a" not in r.text

    @pytest.mark.parametrize(
        ("config", "answers"),
        [
            pytest.param(
                Config(),
                (401, 302, "/auth/login_page?next=%2Ftrax%2F", 401),
                id="default",
            ),
            pytest.param(
                Config(auth_disabled=True),
                (200, 200, None, 200),
                id="no-auth",
            ),
            # Google sign-in adds routes, not a rule: neither the API nor the app
            # reads its settings, so this stands for a server with it too.
            pytest.param(
                Config(session_secret=uuid.uuid4().hex),
                (401, 302, "/auth/login_page?next=%2Ftrax%2F", 401),
                id="session-login",
            ),
        ],
    )
    def test_app_lets_in_whoever_the_api_does(
        self,
        tmp_path: Path,
        config: Config,
        answers: tuple[int, int, str | None, int],
    ) -> None:
        # The app's source is public, so ``/trax/`` keeps nothing back on its own
        # account: an anonymous caller gets it where the API answers them and is
        # refused where the API refuses them, whatever the mode. A browser opens
        # the entry page, so its refusal is the sign-in page.
        app = _build_app_dir_app(tmp_path, _write_build(tmp_path / "b", marker="a"))
        app.state.config = config
        app.state.store, app.state.engine = make_store()
        app.include_router(auth_routes.router)
        client = TestClient(app, follow_redirects=False)
        page = client.get("/trax/")
        assert (
            client.get("/api/me/profile").status_code,
            page.status_code,
            page.headers.get("location"),
            client.get("/trax/assets/app.js").status_code,
        ) == answers

    def test_signed_in_viewer_loads_assets(self, tmp_path: Path) -> None:
        app = _build_app_dir_app(tmp_path, _write_build(tmp_path / "b", marker="a"))
        _install_identity(app, _viewer_identity())
        client = TestClient(app)
        r = client.get("/trax/assets/app.js")
        assert r.status_code == 200
        assert r.text == "// a"

    def test_app_root_serves_index_html(self, tmp_path: Path) -> None:
        app = _build_app_dir_app(tmp_path, _write_build(tmp_path / "b", marker="a"))
        _install_identity(app, _viewer_identity())
        client = TestClient(app)
        for path in ("/trax/", "/trax/index.html", "/trax"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.text == "INDEX-a"

    def test_each_route_serves_the_entry_page_and_a_missing_asset_stays_404(
        self,
        tmp_path: Path,
    ) -> None:
        # The app reads its route from the address (``/trax/ref/Issue/7``), which
        # names no file of the build. A hashed asset an old page asks for after a
        # deploy is not a route: the entry page in its place would fail as a script.
        app = _build_app_dir_app(tmp_path, _write_build(tmp_path / "b", marker="a"))
        _install_identity(app, _viewer_identity())
        client = TestClient(app)
        for path in (
            "/trax/ref/Issue/7",
            "/trax/graph?focus=Issue/7&hops=2",
            "/trax/search/a%2Fb.c",
        ):
            r = client.get(path)
            assert (r.status_code, r.text) == (200, "INDEX-a"), path
            assert r.headers.get("cache-control") == "private, no-cache", path
        r = client.get("/trax/assets/missing.js")
        assert r.status_code == 404
        assert r.headers.get("cache-control") == "private, no-cache"

    def test_missing_directory_answers_404_until_a_build_lands(
        self,
        tmp_path: Path,
    ) -> None:
        # A failed or pending build must never stop the server: a missing
        # directory answers 404, and a build that lands later is served without
        # a restart. The flag's wiring is tested in ``server_test.py``.
        build = tmp_path / "build"
        app = _build_app_dir_app(tmp_path, build)
        _install_identity(app, _viewer_identity())
        client = TestClient(app)
        assert client.get("/trax/").status_code == 404
        _write_build(build, marker="late")
        r = client.get("/trax/")
        assert r.status_code == 200
        assert r.text == "INDEX-late"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
    def test_unreadable_build_is_a_server_error_not_signed_out(
        self,
        tmp_path: Path,
    ) -> None:
        # Starlette answers 401 when it cannot read a file. For a signed-in
        # caller that would read as "signed out"; a deploy that wrote the build
        # with the wrong permissions is the server's fault.
        build = _write_build(tmp_path / "b", marker="a")
        (build / "assets").chmod(0o000)
        try:
            app = _build_app_dir_app(tmp_path, build)
            _install_identity(app, _viewer_identity())
            r = TestClient(app).get("/trax/assets/app.js")
        finally:
            (build / "assets").chmod(0o755)
        assert r.status_code == 500
        assert r.headers.get("cache-control") == "private, no-cache"

    def test_swapped_symlink_serves_the_new_build_without_restart(
        self,
        tmp_path: Path,
    ) -> None:
        # A deploy points a ``current`` symlink at a new build with an atomic
        # rename; the next request must see it.
        old = _write_build(tmp_path / "builds" / "old", marker="old")
        new = _write_build(tmp_path / "builds" / "new", marker="new")
        current = tmp_path / "current"
        current.symlink_to(old)
        app = _build_app_dir_app(tmp_path, current)
        _install_identity(app, _viewer_identity())
        client = TestClient(app)
        assert client.get("/trax/").text == "INDEX-old"
        staged = tmp_path / "current.next"
        staged.symlink_to(new)
        staged.replace(current)
        assert client.get("/trax/").text == "INDEX-new"
        assert client.get("/trax/assets/app.js").text == "// new"

    def test_path_traversal_is_refused(self, tmp_path: Path) -> None:
        build = _write_build(tmp_path / "b", marker="a")
        secret = tmp_path / "secret.txt"
        secret.write_text("SECRET")
        (build / "escape.txt").symlink_to(secret)
        app = _build_app_dir_app(tmp_path, build)
        _install_identity(app, _viewer_identity())
        client = TestClient(app)
        for path in (
            "/trax/%2e%2e/secret.txt",
            "/trax/..%2fsecret.txt",
            "/trax/assets/..%2f..%2fsecret.txt",
            f"/trax/{secret}",
            "/trax/escape.txt",
        ):
            r = client.get(path)
            assert r.status_code == 404, path
            assert "SECRET" not in r.text

    def test_static_stays_public_beside_the_app(self, tmp_path: Path) -> None:
        static = tmp_path / "static"
        static.mkdir()
        (static / "report.html").write_text("REPORT")
        app = FastAPI()
        web.attach(
            app,
            assets_dir=tmp_path,
            static_dir=static,
            app_dir=_write_build(tmp_path / "b", marker="a"),
        )
        _install_identity(app, None)
        client = TestClient(app)
        r = client.get("/static/report.html")
        assert r.status_code == 200
        assert r.text == "REPORT"
        assert client.get("/trax/assets/app.js").status_code == 401

    def test_every_response_forbids_shared_caches(self, tmp_path: Path) -> None:
        # A shared cache in front of the server (Cloudflare stores ``.js`` by
        # extension there, 404s included) must never store a /trax/ response:
        # a signed-in user's copy would be served to anyone, and a cached 401 or
        # 404 would break the app for everyone. ``private`` keeps shared caches
        # out. A file under ``assets/`` is named by its content's hash, so the
        # browser keeps it for good and a repeat visit asks for none of them;
        # anything else is revalidated (``no-cache``), so a deploy's new entry
        # page is seen at once.
        build = _write_build(tmp_path / "b", marker="a")
        (build / "favicon.svg").write_text("<svg/>")
        app = _build_app_dir_app(tmp_path, build)
        immutable = "private, max-age=31536000, immutable"
        revalidated = "private, no-cache"
        cases: tuple[tuple[AuthIdentity | None, str, int, str], ...] = (
            (_viewer_identity(), "/trax/", 200, revalidated),
            (_viewer_identity(), "/trax/favicon.svg", 200, revalidated),
            (_viewer_identity(), "/trax/assets/app.js", 200, immutable),
            (_viewer_identity(), "/trax/assets/missing.js", 404, revalidated),
            (None, "/trax/", 302, revalidated),
            (None, "/trax/assets/app.js", 401, revalidated),
        )
        for identity, path, status, cache_control in cases:
            _install_identity(app, identity)
            r = TestClient(app, follow_redirects=False).get(path)
            assert r.status_code == status, path
            assert r.headers.get("cache-control") == cache_control, path
        # A 304's headers replace the stored ones, so a revalidated asset must
        # say ``immutable`` too, or one cached before this rule stays
        # ``no-cache`` for as long as its hash does not change.
        _install_identity(app, _viewer_identity())
        client = TestClient(app)
        etag = client.get("/trax/assets/app.js").headers["etag"]
        r = client.get("/trax/assets/app.js", headers={"if-none-match": etag})
        assert r.status_code == 304
        assert r.headers.get("cache-control") == immutable

    def test_the_install_files_serve_without_a_session_and_nothing_else_does(
        self,
        tmp_path: Path,
    ) -> None:
        # Chrome fetches the manifest and its icons without the session cookie, so a
        # signed-in user would otherwise never be offered Install.
        build = _write_build(tmp_path / "b", marker="a")
        (build / "manifest.webmanifest").write_text("{}")
        (build / "icon-192.png").write_bytes(b"png")
        (build / "icon-512.png").write_bytes(b"png")
        (build / "favicon.svg").write_text("<svg/>")
        app = _build_app_dir_app(tmp_path, build)
        _install_identity(app, None)
        client = TestClient(app, follow_redirects=False)
        paths = (
            "/trax/manifest.webmanifest",
            "/trax/icon-192.png",
            "/trax/icon-512.png",
            "/trax/favicon.svg",
            "/trax/assets/app.js",
        )
        answers = [client.get(path) for path in paths]
        served = {
            path: (r.status_code, r.headers.get("content-type"))
            for path, r in zip(paths, answers, strict=True)
        }
        assert served == {
            "/trax/manifest.webmanifest": (200, "application/manifest+json"),
            "/trax/icon-192.png": (200, "image/png"),
            "/trax/icon-512.png": (200, "image/png"),
            "/trax/favicon.svg": (401, "application/json"),
            "/trax/assets/app.js": (401, "application/json"),
        }

    def test_app_is_off_unless_a_directory_is_given(self, tmp_path: Path) -> None:
        app = FastAPI()
        web.attach(app, assets_dir=tmp_path)
        assert not any(
            path.startswith(("/trax", "/app")) for path in registered_paths(app)
        )


# ---- The old UI's paths, once the app is served ---------------------------


# Each old page's path and where the app shows the same thing. Stored links point at
# ``/`` with a hash naming the view, which the browser keeps across a redirect whose
# ``Location`` has none, and the app's router moves v1's hashes onto their paths.
_OLD_PATHS: Final = (
    ("/", "/trax/"),
    ("/me", "/trax/settings"),
    ("/admin", "/trax/admin"),
    ("/graph", "/trax/graph"),
    ("/console", "/trax/console"),
)


class TestOldPathsWithTheApp:
    @pytest.mark.parametrize(
        "identity",
        [None, _viewer_identity(), _admin_identity()],
        ids=["signed-out", "viewer", "admin"],
    )
    def test_each_old_path_redirects_into_the_app(
        self,
        tmp_path: Path,
        identity: AuthIdentity | None,
    ) -> None:
        # With the app served, each of the old UI's paths answers 302, signed in
        # or not, and ``/trax/`` decides sign-in. 302 rather than 301, which a
        # browser keeps for good; ``no-cache`` as on ``/trax/``.
        app = _build_pages_and_app(tmp_path)
        _install_identity(app, identity)
        client = TestClient(app, follow_redirects=False)
        for path, location in _OLD_PATHS:
            r = client.get(path)
            assert (r.status_code, r.headers.get("location")) == (302, location), path
            assert r.headers.get("cache-control") == "private, no-cache", path

    @pytest.mark.parametrize(
        "identity",
        [None, _viewer_identity()],
        ids=["signed-out", "viewer"],
    )
    def test_the_old_address_redirects_to_the_same_place_under_trax(
        self,
        tmp_path: Path,
        identity: AuthIdentity | None,
    ) -> None:
        # The app was served at ``/app/`` before ``/trax/``, and links to it are
        # stored in records, chats and docs. Each answers 302 to the same path and
        # query under ``/trax/``, signed in or not, and the browser keeps the hash.
        # 302, not 301: a browser keeps a 301 for good, and another app takes
        # ``/app/`` next.
        app = _build_pages_and_app(tmp_path)
        _install_identity(app, identity)
        client = TestClient(app, follow_redirects=False)
        for path, location in (
            ("/app/", "/trax/"),
            ("/app/?x=1", "/trax/?x=1"),
            ("/app/index.html?tab=x&q=%2Fa%3Fb", "/trax/index.html?tab=x&q=%2Fa%3Fb"),
            ("/app/assets/app.js", "/trax/assets/app.js"),
        ):
            r = client.get(path)
            assert (r.status_code, r.headers.get("location")) == (302, location), path
            assert r.headers.get("cache-control") == "private, no-cache", path

    def test_legacy_links_reach_the_app_or_the_login_page(self, tmp_path: Path) -> None:
        # The server never sees a link's hash: ``#/ref/Issue/7`` stays in the
        # browser for the app's router. So each link walks to the app's page for
        # it signed in, and to the login page signed out, whose ``next`` is that
        # page.
        app = _build_pages_and_app(tmp_path)
        links = (
            ("/#/ref/Issue/7", "/trax/"),
            (f"/#/inquiry/{new_uuid()}", "/trax/"),
            ("/#/recent", "/trax/"),
            ("/#/search?q=x", "/trax/"),
            ("/me", "/trax/settings"),
            ("/admin", "/trax/admin"),
            ("/graph", "/trax/graph"),
            ("/console", "/trax/console"),
            ("/app/#/ref/Issue/7", "/trax/"),
            ("/app", "/trax/"),
            ("/app/ref/Issue/7", "/trax/ref/Issue/7"),
            ("/trax/ref/Issue/7", "/trax/ref/Issue/7"),
        )
        with TestClient(app) as client:
            for identity in (_viewer_identity(), None):
                _install_identity(app, identity)
                for link, page in links:
                    r = client.get(link)
                    assert r.status_code == 200, link
                    landing = (r.url.path, parse_qs(r.url.query.decode()), r.text)
                    if identity is None:
                        assert landing == (
                            "/auth/login_page",
                            {"next": [page]},
                            "LOGIN",
                        ), link
                    else:
                        assert landing == (page, {}, "INDEX-a"), link


# ---- Read routes on a real engine ----------------------------------------


_ACCOUNT: Final = "alice@example.com"
_STARTED: Final = datetime(2026, 5, 18, 9, tzinfo=UTC)
_FILLED_EXPERIMENT: Final = SubmitExperiment(
    account=_ACCOUNT,
    title="filled",
    outcome="ok",
    config={"lr": 0.1, "nested": {"warmup": 100}},
    app={"tracker": {"verdict": "works"}},
)
_EVERY_KIND_BARE_AND_FILLED: Final = (
    *(
        pytest.param(body(account=_ACCOUNT, title="bare"), id=f"{body.__name__}-bare")
        for body in (
            SubmitIssue,
            SubmitArtifact,
            SubmitExperiment,
            SubmitPaper,
            SubmitBelief,
            SubmitCodeChange,
            SubmitWebResult,
            SubmitWebSearch,
            SubmitAgentSession,
        )
    ),
    pytest.param(
        SubmitIssue(
            account=_ACCOUNT,
            title="filled",
            owner="bob",
            description="d",
            labels=["x"],
            issue_kind=["bug"],
            priority=10,
        ),
        id="SubmitIssue-filled",
    ),
    pytest.param(_FILLED_EXPERIMENT, id="SubmitExperiment-filled"),
    pytest.param(
        SubmitPaper(
            account=_ACCOUNT,
            title="filled",
            authors=["a", "b"],
            publish_date=_STARTED,
            source="doi:10.1/x",
        ),
        id="SubmitPaper-filled",
    ),
    pytest.param(
        SubmitAgentSession(
            account=_ACCOUNT,
            title="filled",
            cli="claude",
            started=_STARTED,
            rooms=["lab"],
        ),
        id="SubmitAgentSession-filled",
    ),
)
"""Every kind, bare, and four of them filled."""


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("submitted", _EVERY_KIND_BARE_AND_FILLED)
async def test_self_is_the_inquiry_route_on_a_real_engine(
    store: Store,
    submitted: SubmitBase,
) -> None:
    """Every kind, bare and filled, reads the same through both routes (R17).

    asyncpg decodes each column type its own way, so the agreement is checked
    here as well as against the mock rows.
    """
    (target_id,) = await store.submit_batch([submitted], session_audience="open")
    request = cast(Request, _request(store, store.engine))

    canonical = await get_inquiry_route(target_id, request, identity=_TEST_IDENTITY)
    detail = await web.web_get(target_id, request, identity=_TEST_IDENTITY)

    assert detail["self"] == {
        key: value for key, value in canonical.items() if key not in _EDGE_RELATIONS
    }


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_self_carries_an_experiments_app_on_a_real_engine(store: Store) -> None:
    """A filled Experiment's ``app`` comes back as it was submitted."""
    (target_id,) = await store.submit_batch(
        [_FILLED_EXPERIMENT],
        session_audience="open",
    )
    request = cast(Request, _request(store, store.engine))

    filled = await web.web_get(target_id, request, identity=_TEST_IDENTITY)

    assert from_plain(filled["self"], dict[str, object])["app"] == {
        "tracker": {"verdict": "works"},
    }


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_peers_carry_their_own_created_and_priority_on_a_real_engine(
    store: Store,
) -> None:
    """Each peer carries its own ``created`` and priority beside the edge's.

    The timeline places a neighbour by when it was created, and a parent's list
    shows a child's own priority where the edge sets none (COLD-17). Neither
    reached the peer refs, so each cost a request per neighbour.
    """
    account = "alice@example.com"
    parent = await store.submit_issue(
        SubmitIssue(account=account, title="parent", priority=10),
    )
    child = await store.submit_issue(SubmitIssue(account=account, title="child"))
    await store.add_edge(
        from_id=child,
        to_id=parent,
        edge_kind="narrows",
        actor="alice",
    )
    request = cast(Request, _request(store, store.engine))
    parent_view = await web.web_get(parent, request, identity=_TEST_IDENTITY)
    child_view = await web.web_get(child, request, identity=_TEST_IDENTITY)
    (child_ref,) = from_plain(
        from_plain(parent_view["backlinks"], dict[str, object])["narrows"],
        list[object],
    )
    (parent_ref,) = from_plain(
        from_plain(child_view["edges"], dict[str, object])["narrows"],
        list[object],
    )
    child_ref, parent_ref = (
        from_plain(child_ref, dict[str, object]),
        from_plain(parent_ref, dict[str, object]),
    )
    assert (
        parent_ref["peer_created"]
        == from_plain(parent_view["self"], dict[str, object])["created"]
    )
    assert parent_ref["peer_priority"] == 10
    assert (
        child_ref["peer_created"]
        == from_plain(child_view["self"], dict[str, object])["created"]
    )
    # Neither the child nor the edge has a priority, so the ref carries neither.
    assert "peer_priority" not in child_ref
    assert "priority" not in child_ref


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_web_get_breaks_change_time_ties_by_id_on_a_real_engine(
    store: Store,
) -> None:
    """Changes stamped with one ``created`` come back in id order (R21)."""
    target_id = await store.submit_issue(
        SubmitIssue(account="alice@example.com", title="t0"),
    )
    for step in range(1, 5):
        await store.set_title(target_id, f"t{step}", actor="alice")
    async with store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE change_log SET created = $1 WHERE subject_id = $2",
            datetime(2026, 5, 18, tzinfo=UTC),
            target_id,
        )
    request = cast(Request, _request(store, store.engine))
    detail = await web.web_get(target_id, request, identity=_TEST_IDENTITY)
    change_ids = [
        from_plain(from_plain(change, dict[str, object])["id"], str)
        for change in from_plain(detail["changes"], list[object])
    ]
    assert len(change_ids) == 5
    assert change_ids == sorted(change_ids, reverse=True)


def test_graph_node_keeps_an_empty_title_empty_and_a_belief_verdict() -> None:
    row = {
        **_inquiry_row(title=None),
        "belief_judgement": "proven",
        "belief_confidence": 0.5,
    }
    node = web._graph_node(cast("asyncpg.Record", row))
    assert node["title"] == ""
    assert (node["judgement"], node["confidence"]) == ("proven", 0.5)
    plain = web._graph_node(
        cast(
            "asyncpg.Record",
            {**_inquiry_row(), "belief_judgement": None, "belief_confidence": None},
        ),
    )
    assert plain["title"] == "title"
    assert "judgement" not in plain
    assert "confidence" not in plain


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_web_get_reports_whether_the_row_is_locked(store: Store) -> None:
    """The detail view carries ``locked`` beside ``self``, true only once set."""
    target_id = await store.submit_issue(
        SubmitIssue(account="alice@example.com", title="rules"),
    )
    request = cast(Request, _request(store, store.engine))
    before = await web.web_get(target_id, request, identity=_TEST_IDENTITY)
    async with store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE inquiries SET locked = TRUE WHERE id = $1",
            target_id,
        )
    after = await web.web_get(target_id, request, identity=_TEST_IDENTITY)

    assert (before["locked"], after["locked"]) == (False, True)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_search_keeps_backslashes_and_apostrophes_on_a_real_engine(
    store: Store,
) -> None:
    r"""``\d`` reaches Postgres as a digit class, and ``'`` is a letter (R30)."""
    for title in ("build 42 passes", "don't panic", "plain words"):
        await store.submit_issue(SubmitIssue(account="alice@example.com", title=title))
    request = cast(Request, _request(store, store.engine))
    for q, titles in (
        (r"title:\d+", ["build 42 passes"]),
        (r'title:"\d+"', ["build 42 passes"]),
        ("don't", ["don't panic"]),
        ('title:"don\'t pan"', ["don't panic"]),
    ):
        rows = await web.web_search(request, q=q, identity=_TEST_IDENTITY)
        assert [row["title"] for row in rows] == titles, q


# Written as rows, as the 1,000-node test writes them: the graph reads rows and edges,
# and filing each through the store cost a test ~0.1 s.
async def _linked_issues(
    store: Store,
    titles: tuple[str, ...],
    links: tuple[tuple[int, int], ...],
) -> list[uuid.UUID]:
    """Insert an Issue per title, a minute apart in order, and link each pair by index."""
    ids = [uuid.uuid4() for _ in titles]
    async with store.engine.acquire() as conn:
        # One ``created`` per node, in ``titles`` order, so no order is a tie.
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, account, title, created)"
            " SELECT id, 'Issue', n, $3, title,"
            " $4::timestamptz + make_interval(mins => n::int)"
            " FROM unnest($1::uuid[], $2::text[]) WITH ORDINALITY AS t(id, title, n)",
            ids,
            list(titles),
            _ACCOUNT,
            datetime(2026, 5, 18, tzinfo=UTC),
        )
        await conn.execute(
            "INSERT INTO edges (from_id, from_kind, to_id, to_kind, edge_kind)"
            " SELECT f, 'Issue', t, 'Issue', 'requires'"
            " FROM unnest($1::uuid[], $2::uuid[]) AS e(f, t)",
            [ids[from_index] for from_index, _ in links],
            [ids[to_index] for _, to_index in links],
        )
    return ids


_AGENT: Final = "claude-opus"
"""The actor of a change the reader's agent made through one of the reader's keys."""

# (title, actor, change kind, days ago) of each change the reader's records list reads;
# ``session`` is an AgentSession and ``workspace`` a workspace's Issue.
_WORK: Final = (
    ("agents", _AGENT, "created", 0),
    ("older", _TEST_IDENTITY.email, "created", 3),
    ("older", _TEST_IDENTITY.email, "title", 2),
    ("newer", _TEST_IDENTITY.email, "created", 1),
    # The server's cost roll-up on ``older`` is not work, so ``newer`` stays first.
    ("older", _TEST_IDENTITY.email, "marginal_cost", 0),
    ("stale", _TEST_IDENTITY.email, "created", 31),
    ("theirs", _ACCOUNT, "created", 0),
    ("session", _TEST_IDENTITY.email, "created", 0),
    ("workspace", _TEST_IDENTITY.email, "created", 0),
)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("limit", "listed"),
    [
        pytest.param(10, ["agents", "newer", "older"], id="10"),
        pytest.param(1, ["agents"], id="1"),
    ],
)
async def test_worked_on_lists_what_the_reader_changed_last_each_once(
    store: Store,
    limit: int,
    listed: list[str],
) -> None:
    """Its agents' count; another's, old, cost, session, workspace or hidden do not."""
    titles = sorted({title for title, *_ in _WORK} - {"session"})
    ids = dict(zip(titles, await _linked_issues(store, tuple(titles), ()), strict=True))
    (ids["session"],) = await store.submit_batch(
        [SubmitAgentSession(account=_ACCOUNT, title="session")],
        session_audience="open",
    )
    now = datetime.now(UTC)
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, name, role, status)"
            " VALUES ($1, $2, 'Web', 'viewer', 'active')",
            _TEST_IDENTITY.user_id,
            _TEST_IDENTITY.email,
        )
        await conn.execute(
            "INSERT INTO api_keys (id, user_id, name, secret_hash, prefix, role)"
            " VALUES ($1, $2, 'agent', '', 'tk_', 'writer')",
            _TEST_IDENTITY.api_key_id,
            _TEST_IDENTITY.user_id,
        )
        await conn.execute(
            "UPDATE inquiries SET labels = ARRAY['workspace'] WHERE id = $1",
            ids["workspace"],
        )
        seqs = {
            from_plain(row["id"], uuid.UUID): from_plain(row["seq"], int)
            for row in await conn.fetch("SELECT id, seq FROM inquiries")
        }
        for title, actor, kind, days in _WORK:
            await conn.execute(
                "INSERT INTO change_log (id, created, actor, api_key_id, subject_id,"
                " subject_kind, kind, old_title, new_title)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $8)",
                uuid.uuid4(),
                now - timedelta(days=days, minutes=1),
                actor,
                _TEST_IDENTITY.api_key_id if actor == _AGENT else None,
                ids[title],
                "AgentSession" if title == "session" else "Issue",
                kind,
                title if kind == "title" else None,
            )
    request = cast(Request, _request(store, store.engine))

    worked = await web.web_worked_on(request, identity=_TEST_IDENTITY, limit=limit)

    assert worked == [
        WorkedOn(id=ids[title], kind="Issue", seq=seqs[ids[title]]) for title in listed
    ]


_CITED: Final = ("cited 0", "cited 1", "cited 2", "unlinked", "newest")
# Links in both directions: ``cited 0`` points at ``newest``.
_CITED_LINKS: Final = ((0, 4), (4, 1), (4, 2))


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("limit", "kept"),
    [
        pytest.param(1, (4,), id="1"),
        pytest.param(2, (2, 4), id="2"),
        # The three nodes ``newest`` links to outrank ``unlinked``, a newer node.
        pytest.param(4, (0, 1, 2, 4), id="4"),
        pytest.param(5_000, (0, 1, 2, 3, 4), id="5000"),
    ],
)
async def test_web_graph_returns_at_most_limit_nodes_on_a_real_engine(
    store: Store,
    limit: int,
    kept: tuple[int, ...],
) -> None:
    """``limit`` bounds the nodes, neighbours included, and edges join them (R3-02).

    The newest ``limit`` nodes were closed over every neighbour, so a node linking
    to many returned them all: ``limit=1`` measured 5,002 nodes. Now the newest
    node comes first, followed by the older nodes it links to, until ``limit``.
    """
    ids = await _linked_issues(store, _CITED, _CITED_LINKS)
    request = cast(Request, _request(store, store.engine))
    # Each first link also stamps an inferred ``produced_by`` edge, so the
    # expected edges come from the whole graph.
    whole = _edge_ids(
        await web.web_graph(request, identity=_TEST_IDENTITY, limit=5_000),
    )

    graph = await web.web_graph(request, identity=_TEST_IDENTITY, limit=limit)

    nodes = [
        from_plain(n, dict[str, object])["id"]
        for n in from_plain(graph["nodes"], list[object])
    ]
    assert (str(ids[0]), str(ids[4])) in whole
    assert nodes == [str(ids[index]) for index in kept]
    assert _edge_ids(graph) == {(a, b) for a, b in whole if a in nodes and b in nodes}


_NEIGHBOURS: Final = ("far", "near", "focus", "near 2", "far 2")
_NEIGHBOUR_LINKS: Final = ((1, 2), (3, 2), (0, 1), (4, 3), (0, 4))
_FOCUS: Final = 2


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("limit", "hops", "kept"),
    [
        pytest.param(None, 2, {0: 2, 1: 1, 2: 0, 3: 1, 4: 2}, id="2-hops"),
        pytest.param(4, 2, {1: 1, 2: 0, 3: 1, 4: 2}, id="2-hops-limit-4"),
        pytest.param(None, 1, {1: 1, 2: 0, 3: 1}, id="1-hop"),
    ],
)
async def test_web_graph_draws_a_focus_neighbourhood_on_a_real_engine(
    store: Store,
    limit: int | None,
    hops: int,
    kept: dict[int, int],
) -> None:
    """``focus`` keeps its nearest nodes, each with its ``hops``, and their edges.

    ``far -> near -> focus <- near_2 <- far_2``, and ``far -> far_2`` joins the two
    hop-2 nodes. ``limit=4`` keeps ``far_2``, the newer of them, and so drops both
    of ``far``'s edges.
    """
    ids = await _linked_issues(store, _NEIGHBOURS, _NEIGHBOUR_LINKS)
    request = cast(Request, _request(store, store.engine))
    whole = _edge_ids(await web.web_graph(request, identity=_TEST_IDENTITY))

    graph = await web.web_graph(
        request,
        identity=_TEST_IDENTITY,
        limit=limit,
        focus=[str(ids[_FOCUS])],
        hops=hops,
    )

    nodes = [
        from_plain(n, dict[str, object])
        for n in from_plain(graph["nodes"], list[object])
    ]
    assert (str(ids[0]), str(ids[4])) in whole
    # Oldest first, as without a focus.
    assert [(n["id"], n["hops"]) for n in nodes] == [
        (str(ids[index]), distance) for index, distance in kept.items()
    ]
    kept_ids = {str(ids[index]) for index in kept}
    assert _edge_ids(graph) == {
        (a, b) for a, b in whole if a in kept_ids and b in kept_ids
    }


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("known", "hops", "status"),
    [
        pytest.param(False, 2, 404, id="unknown-focus"),
        pytest.param(True, 0, 400, id="0-hops"),
        pytest.param(True, 4, 400, id="4-hops"),
    ],
)
async def test_web_graph_refuses_an_unknown_focus_and_hops_outside_1_to_3(
    store: Store,
    known: bool,
    hops: int,
    status: int,
) -> None:
    """A focus no row has is a 404; ``hops`` below 1 or above 3 is a 400."""
    ids = await _linked_issues(store, _NEIGHBOURS, _NEIGHBOUR_LINKS)
    request = cast(Request, _request(store, store.engine))

    with pytest.raises(HTTPException) as caught:
        await web.web_graph(
            request,
            identity=_TEST_IDENTITY,
            focus=[str(ids[_FOCUS] if known else uuid.uuid4())],
            hops=hops,
        )

    assert caught.value.status_code == status


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_web_graph_walks_from_every_focus_named_by_id_or_by_number(
    store: Store,
) -> None:
    """Each focus, a UUID or ``Kind/seq``, is at hop 0; one no row has is left out."""
    ids = await _linked_issues(store, _NEIGHBOURS, _NEIGHBOUR_LINKS)
    request = cast(Request, _request(store, store.engine))

    graph = await web.web_graph(
        request,
        identity=_TEST_IDENTITY,
        # ``far``, Issue#1, by number; ``far 2`` by id; and two that name nothing.
        focus=["issue/1", str(ids[4]), str(uuid.uuid4()), "Issue/99"],
        hops=1,
    )

    nodes = {
        n["id"]: n["hops"]
        for n in (
            from_plain(each, dict[str, object])
            for each in from_plain(graph["nodes"], list[object])
        )
    }
    assert nodes == {str(ids[0]): 0, str(ids[4]): 0, str(ids[1]): 1, str(ids[3]): 1}


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_web_graph_reads_one_record_named_both_ways_as_one_focus(
    store: Store,
) -> None:
    """``focus``, Issue#3, by number and by id is one node at hop 0, not two."""
    ids = await _linked_issues(store, _NEIGHBOURS, _NEIGHBOUR_LINKS)
    request = cast(Request, _request(store, store.engine))

    graph = await web.web_graph(
        request,
        identity=_TEST_IDENTITY,
        focus=["Issue/3", str(ids[_FOCUS])],
        hops=1,
    )

    assert [
        (n["id"], n["hops"])
        for n in (
            from_plain(each, dict[str, object])
            for each in from_plain(graph["nodes"], list[object])
        )
    ] == [(str(ids[1]), 1), (str(ids[2]), 0), (str(ids[3]), 1)]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("focus", "status"),
    [
        pytest.param(["Issue/99", str(uuid.UUID(int=1))], 404, id="none-known"),
        pytest.param(["not a record"], 400, id="malformed"),
    ],
)
async def test_web_graph_refuses_a_focus_list_naming_nothing_or_too_much(
    store: Store,
    focus: list[str],
    status: int,
) -> None:
    """No known focus is 404, as one unknown focus is; a value of neither form, 400."""
    await _linked_issues(store, _NEIGHBOURS, _NEIGHBOUR_LINKS)
    request = cast(Request, _request(store, store.engine))

    with pytest.raises(HTTPException) as caught:
        await web.web_graph(request, identity=_TEST_IDENTITY, focus=focus)

    assert caught.value.status_code == status


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_web_graph_draws_60_nodes_round_a_focus_and_1000_without(
    store: Store,
) -> None:
    hub = await store.submit_issue(
        SubmitIssue(account="alice@example.com", title="hub"),
    )
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, account, title)"
            " SELECT gen_random_uuid(), 'Issue', 1000 + n, 'alice@example.com', 'leaf'"
            " FROM generate_series(1, 70) AS n",
        )
        await conn.execute(
            "INSERT INTO edges (from_id, from_kind, to_id, to_kind, edge_kind)"
            " SELECT id, 'Issue', $1, 'Issue', 'narrows' FROM inquiries"
            " WHERE title = 'leaf'",
            hub,
        )
    request = cast(Request, _request(store, store.engine))
    around = await web.web_graph(request, identity=_TEST_IDENTITY, focus=[str(hub)])
    assert len(from_plain(around["nodes"], list[object])) == 60
    whole = from_plain(
        (await web.web_graph(request, identity=_TEST_IDENTITY))["nodes"],
        list[dict[str, object]],
    )
    assert len(whole) == 71
    # Without a focus there is no distance to give.
    assert not any("hops" in node for node in whole)


@dataclass(slots=True, kw_only=True)
class _ProbeClock:
    """A clock the probe's own sleeps advance: a sleep takes no time and is never late."""

    now: float = 1000.0
    """Not 0: a probe that took the clock itself for the time since it began would pass."""

    slept: list[float] = field(default_factory=list[float])
    """Each delay the probe asked to sleep, in order."""

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.slept.append(round(delay, 6))
        self.now += max(delay, 0.0)
        # Yield as a real sleep does: the response is watching for a client that left.
        await asyncio.sleep(0)


class TestSubscribeProbe:
    """The stream probe sends frames on the caller's schedule, then ends cleanly."""

    # On the machine's clock a busy runner sent the last frame at 0.111 s of a 0.045 s
    # schedule: the frames' times said how loaded the machine was, not what was asked.
    @pytest.fixture(autouse=True)
    def clock(self, monkeypatch: pytest.MonkeyPatch) -> _ProbeClock:
        """Give the probe a clock its sleeps advance, so no test waits or races one."""
        clock = _ProbeClock()
        monkeypatch.setattr(web, "time", SimpleNamespace(monotonic=clock.monotonic))
        monkeypatch.setattr(web, "asyncio", SimpleNamespace(sleep=clock.sleep))
        return clock

    @classmethod
    def _get(
        cls,
        **params: float | bool,
    ) -> tuple[int, dict[str, str], list[dict[str, object]]]:
        """Stream the probe; return its status, headers and parsed frames."""
        app = FastAPI()
        app.state.engine = FakeEngine()
        app.state.store = AsyncMock()
        web.attach(app)
        app.dependency_overrides[current_user] = _viewer
        with TestClient(app).stream(
            "GET",
            "/api/web/subscribe/probe",
            params=params,
        ) as r:
            body = b"".join(r.iter_bytes())
            status, headers = r.status_code, dict(r.headers)
        if status != 200:
            return status, headers, []
        frames = [
            json_loads(frame.removeprefix(b"data: "), dict[str, object])
            for frame in body.split(b"\n\n")[:-1]
        ]
        return status, headers, frames

    def test_frames_follow_the_schedule_then_the_stream_ends(
        self,
        clock: _ProbeClock,
    ) -> None:
        status, headers, frames = self._get(
            first_after_sec=0.01,
            every_sec=0.01,
            for_sec=0.045,
        )
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        assert "no-transform" not in headers.get("cache-control", "")
        # Frames at 0.01, 0.02, 0.03 and 0.04 s; none at or after for_sec.
        assert [from_plain(f["seq"], int) for f in frames] == [0, 1, 2, 3]
        assert [from_plain(f["t"], float) for f in frames] == [0.01, 0.02, 0.03, 0.04]
        # One sleep to each frame, then one to for_sec, where the stream ends.
        assert clock.slept == [0.01, 0.01, 0.01, 0.01, 0.005]

    def test_one_frame_without_an_interval(self, clock: _ProbeClock) -> None:
        # One byte, then silence until for_sec: the idle-cut experiment.
        _, _, frames = self._get(first_after_sec=0, for_sec=0.05)
        assert [from_plain(f["seq"], int) for f in frames] == [0]
        assert clock.slept == [0, 0.05]

    def test_no_bytes_when_the_first_is_due_after_the_end(
        self,
        clock: _ProbeClock,
    ) -> None:
        # Headers only: the experiment for a proxy that holds them.
        status, _, frames = self._get(first_after_sec=0.05, for_sec=0.05)
        assert status == 200
        assert frames == []
        assert clock.slept == [0.05]

    def test_forbid_transform_marks_the_response(self) -> None:
        _, headers, _ = self._get(for_sec=0.01, forbid_transform=True)
        assert "no-transform" in headers["cache-control"]

    @pytest.mark.parametrize(
        "params",
        [
            {"first_after_sec": -1},
            {"every_sec": -0.5},
            {"for_sec": 0},
            {"for_sec": 601},
            {"first_after_sec": float("nan")},
        ],
    )
    def test_out_of_range_schedules_are_refused(self, params: dict[str, float]) -> None:
        status, _, _ = self._get(**params)
        assert status == 400


async def _viewer() -> AuthIdentity:
    return _TEST_IDENTITY


def _edge_ids(graph: web.WebView) -> set[tuple[object, object]]:
    """Return the ``(from_id, to_id)`` of every edge in a ``/graph`` response."""
    return {
        (edge["from_id"], edge["to_id"])
        for edge in (
            from_plain(e, dict[str, object])
            for e in from_plain(graph["edges"], list[object])
        )
    }


def _login_page_tags() -> list[tuple[str, dict[str, str]]]:
    """Fetch the shipped login page; return its start tags and their attributes."""
    app = FastAPI()
    web.attach(app)
    response = TestClient(app).get("/auth/login_page")
    assert response.status_code == 200
    parser = _StartTags()
    parser.feed(response.text)
    return parser.tags


class _StartTags(HTMLParser):
    """Collect every start tag with its attributes."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str]]] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, {name: value or "" for name, value in attrs}))


class TestOptionalIdentity:
    @pytest.mark.asyncio
    async def test_an_app_without_its_lifespan_has_no_identity(self) -> None:
        request = Request({"type": "http", "app": FastAPI(), "headers": []})
        assert await web.optional_identity(request) is None

    @pytest.mark.asyncio
    async def test_a_refusal_other_than_401_is_not_swallowed(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def forbidden(request: Request) -> AuthIdentity:
            del request
            raise HTTPException(status_code=403, detail="not yours")

        monkeypatch.setattr(web, "current_user", forbidden)
        app = FastAPI()
        app.state.engine = FakeEngine()
        request = Request({"type": "http", "app": app, "headers": []})
        with pytest.raises(HTTPException) as caught:
            await web.optional_identity(request)
        assert caught.value.status_code == 403


def test_the_install_icons_served_signed_out_are_192_and_512_pixel_pngs() -> None:
    # The identity table (web/src/identity.ts) names them; the build copies public/.
    public = _CWD.parent / "web" / "public"
    assert _png_size(public / "icon-192.png") == (192, 192)
    assert _png_size(public / "icon-512.png") == (512, 512)


def test_the_entry_page_links_the_built_manifest_and_takes_its_name_from_it() -> None:
    page = (_CWD.parent / "web" / "index.html").read_text()
    assert '<link rel="manifest" href="%BASE_URL%manifest.webmanifest" />' in page
    assert "<title>%APP_NAME%</title>" in page
    assert "Trackinizer" not in page
    assert not (_CWD.parent / "web" / "public" / "manifest.webmanifest").exists()


def _png_size(path: Path) -> tuple[int, int]:
    """Return the width and height a PNG's header names."""
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", path
    width, height = struct.unpack(">II", data[16:24])
    return width, height


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "limit", "detail"),
    [
        ("x", 0, "limit must be in [1, 200]"),
        ("x", 201, "limit must be in [1, 200]"),
        (" \t", 1, "q must be non-empty"),
    ],
)
async def test_session_search_validates_before_reading_dependencies(
    query: str,
    limit: int,
    detail: str,
) -> None:
    request = Request({"type": "http", "app": FastAPI()})
    with pytest.raises(HTTPException) as caught:
        await web.web_search_sessions(
            request,
            q=query,
            identity=_TEST_IDENTITY,
            limit=limit,
        )
    assert (caught.value.status_code, caught.value.detail) == (400, detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [None, 2])
async def test_focused_graph_keeps_neighbourhood_distances_and_returned_edges(
    monkeypatch: pytest.MonkeyPatch,
    limit: int | None,
) -> None:
    focus, peer = new_uuid(), new_uuid()
    distances = {focus: 0, peer: 1}
    neighbourhood: AsyncMockProtocol[dict[uuid.UUID, int]] = AsyncMock(
        return_value=distances,
    )
    monkeypatch.setattr(web, "read_neighbourhood", neighbourhood)
    engine = FakeEngine()
    request = cast(Request, _request(_store(engine), engine))
    engine.conn.fetch.side_effect = [
        [
            {
                "id": node_id,
                "kind": "Issue",
                "seq": seq,
                "title": title,
                "status": "active",
                "created": datetime(2026, 5, 18, tzinfo=UTC),
                "belief_judgement": None,
                "belief_confidence": None,
            }
            for node_id, seq, title in ((peer, 1, "Peer"), (focus, 2, "Focus"))
        ],
        [{"from_id": peer, "to_id": focus, "edge_kind": "narrows", "valence": None}],
    ]

    graph = await web.web_graph(
        request,
        identity=_TEST_IDENTITY,
        focus=[str(focus)],
        limit=limit,
    )

    assert graph == {
        "nodes": [
            {
                "id": str(node_id),
                "kind": "Issue",
                "seq": seq,
                "title": title,
                "status": "active",
                "created": "2026-05-18T00:00:00+00:00",
                "hops": distances[node_id],
            }
            for node_id, seq, title in ((peer, 1, "Peer"), (focus, 2, "Focus"))
        ],
        "edges": [{"from_id": str(peer), "to_id": str(focus), "edge_kind": "narrows"}],
    }
    call = _neighbourhood_call(neighbourhood)
    assert call.args == (engine.conn,)
    assert call.kwargs["focus"] == [focus]
    assert call.kwargs["limit"] == (60 if limit is None else limit)
    assert call.kwargs["hops"] == 2
    assert call.kwargs["policy"] is get_store(request).access_policy
    principal = call.kwargs["principal"]
    assert isinstance(principal, Principal)
    assert principal.email == _TEST_IDENTITY.email
    assert principal.role == _TEST_IDENTITY.role
    assert engine.conn.fetch.await_args_list[0].args[1:] == ([focus, peer],)
    assert engine.conn.fetch.await_args_list[1].args[1:] == ([peer, focus],)


@pytest.mark.asyncio
async def test_a_focus_by_number_the_reader_may_not_read_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``read_named`` reads numbers through the reader's access; one it hides drops."""
    engine = FakeEngine()
    request = cast(Request, _request(_store(engine), engine))
    named = AsyncMock(return_value={})
    neighbourhood = AsyncMock(return_value={})
    monkeypatch.setattr(web, "read_named", named)
    monkeypatch.setattr(web, "read_neighbourhood", neighbourhood)
    shown = new_uuid()

    with pytest.raises(HTTPException) as caught:
        await web.web_graph(
            request,
            identity=_TEST_IDENTITY,
            focus=["Issue/7", str(shown)],
        )

    assert caught.value.status_code == 404
    call = named.await_args
    assert call is not None
    assert call.args == (engine.conn,)
    assert call.kwargs["wanted"] == [SeqRef(kind="Issue", seq=7)]
    assert call.kwargs["policy"] is get_store(request).access_policy
    assert isinstance(call.kwargs["principal"], Principal)
    assert _neighbourhood_call(neighbourhood).kwargs["focus"] == [shown]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hops", "status", "detail"),
    [
        (0, 400, "hops must be in [1, 3]"),
        (4, 400, "hops must be in [1, 3]"),
        (2, 404, "No matching records found."),
    ],
)
async def test_focused_graph_rejects_bad_hops_and_missing_focus_without_fetching_nodes(
    monkeypatch: pytest.MonkeyPatch,
    hops: int,
    status: int,
    detail: str,
) -> None:
    engine = FakeEngine()
    request = cast(Request, _request(_store(engine), engine))
    neighbourhood = AsyncMock(return_value={})
    monkeypatch.setattr(web, "read_neighbourhood", neighbourhood)
    with pytest.raises(HTTPException) as caught:
        await web.web_graph(
            request,
            identity=_TEST_IDENTITY,
            focus=[str(new_uuid())],
            hops=hops,
        )
    assert (caught.value.status_code, caught.value.detail) == (status, detail)
    engine.conn.fetch.assert_not_awaited()
    assert neighbourhood.await_count == (1 if status == 404 else 0)


def test_session_search_hit_keeps_every_record_coordinate_and_display_field() -> None:
    session_id = new_uuid()
    hit = SessionSearchHit(
        session_id=session_id,
        part=2,
        idx=3,
        field="content",
        chunk=4,
        score=0.25,
        source="both",
        snippet="Found text",
        title="Deploy",
    )
    assert web._session_hit_to_dict(hit) == {
        "session_id": str(session_id),
        "part": 2,
        "idx": 3,
        "field": "content",
        "chunk": 4,
        "score": 0.25,
        "source": "both",
        "snippet": "Found text",
        "title": "Deploy",
    }


def _neighbourhood_call(mock: AsyncMockProtocol[dict[uuid.UUID, int]]) -> MockCall:
    mock.assert_awaited_once()
    assert mock.await_args is not None
    return mock.await_args


def _streamed(
    streamed: dict[str, object],
    engine: object,
    **kwargs: object,
) -> list[bytes]:
    """Stand in for a stream: note what it was handed, and send nothing."""
    del engine
    streamed.update(kwargs)
    return []


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
