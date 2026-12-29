"""The web app's routes and read endpoints for the trackinizer FastAPI app.

Mounted by ``trackinizer --web`` (or programmatically via :func:`attach`).
Adds:

- ``GET /trax/*`` -- a separately built web app, for the callers the API answers
  (``--app-dir``). With it, ``/`` answers 302 to ``/trax/``, and ``/me``,
  ``/admin``, ``/graph`` and ``/console`` lead into the app likewise, as does
  ``/app/*``, its old address.
- ``GET /auth/login_page`` -- the sign-in page (``assets/login.html``).
- ``GET /auth/device`` -- where a person approves a program's device login
  (``assets/device.html``), for a signed-in visitor; the others go to the sign-in
  page, which returns them here.
- ``GET /static/*`` -- files from ``--static-dir``, to anyone.
- ``GET /api/web/search`` -- cross-kind ILIKE search over title/description.
- ``GET /api/web/search_inquiries`` -- inquiry texts and edge notes, by keyword and
  by vector.
- ``GET /api/web/recent_changes`` -- the most-recent ``change_log`` rows
  with their snapshots flattened to JSON.
- ``GET /api/web/worked_on`` -- the records the reader changed last, for the
  graph a new workspace opens on.
- ``GET /api/web/lookup/{target_id}`` -- resolve a UUID to its kind.
- ``GET /api/web/get/{target_id}`` -- one inquiry with edges + backlinks +
  recent changes attached, for the web app's detail view.
- ``GET /api/web/feed`` -- every agent session's records interleaved, for the
  console, with its counts by session, room and kind (``/feed/facets``) and per
  time bucket (``/feed/histogram``).

All write verbs live on :mod:`trackinizer`'s :class:`Store` and its
``/api/*`` routes (every mutation takes an explicit ``actor`` argument
that lands on :attr:`Change.actor` alongside the server-stamped
``api_key_id``); there is no separate "curator" class in this
design.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Final, Literal, Protocol, cast
from urllib.parse import quote
from uuid import UUID
from weakref import WeakSet

import asyncio
import html
import math
import re
import shlex
import time
import uuid

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from treekle import from_plain, json_loads

from trackinizer.server.access_policy import inquiry_read_filter
from trackinizer.server.api._deps import (
    get_assistant,
    get_store,
    hosts_follower,
    tag_row,
)
from trackinizer.server.api._regex_guard import regex_failures_as_400
from trackinizer.server.api._routes_shared import parse_fields
from trackinizer.server.api.session_identity import (
    change_pings,
    request_principal,
    still_signed_in,
    transcript_reader,
)
from trackinizer.server.auth import AuthIdentity, current_user, require_role
from trackinizer.server.notify import iter_sse_events, tx
from trackinizer.server.regex_timeout import apply_regex_statement_timeout
from trackinizer.server.store.graph_focus import read_neighbourhood
from trackinizer.server.store.named import parse_named, read_named
from trackinizer.server.store.search import (
    InquirySearchHit,
    SessionSearchHit,
    search_inquiries,
    search_sessions,
)
from trackinizer.server.store.session_feed import WHOLE_FEED, CanvasAgents, FeedScope
from trackinizer.server.values import vetted_sql
from trackinizer.types.change_log import Change, Snapshot
from trackinizer.types.inquiries import KIND_TO_CLASS, Inquiry
from trackinizer.types.session_records import served_kind
from trackinizer.wire.json_types import UtcDatetime
from trackinizer.wire.routes import MAX_LIST_LIMIT, inquiry_relation_fields
from trackinizer.wire.wire_device import DEVICE_PAGE_PATH
from trackinizer.wire.wire_sessions import (
    FeedCursor,
    FeedFacetsResponse,
    FeedHistogramResponse,
    FeedKindFacet,
    FeedResponse,
    FeedWhose,
    SearchMode,
    WorkedOn,
)


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

    import asyncpg

    from trackinizer.lib.postgres import Conn, DatabaseEngine
    from trackinizer.server.access_policy import AccessPolicy, Principal
    from trackinizer.server.store.core import Store
    from trackinizer.server.store.search import VectorSearch


_CWD: Final[Path] = Path(__file__).resolve().parent
_DEFAULT_APP_NAME: Final = "Trackinizer"
"""What the sign-in page calls the app when the served build names none."""


type WebView = dict[str, object]


router = APIRouter()


_SESSION_SEARCH_MAX_LIMIT: Final = 200

# Wait bound on ``Store.heavy_read_semaphore`` before failing fast with 503.
_HEAVY_READ_ACQUIRE_TIMEOUT_SEC: Final = 2.0


# See ``_AppRoute``: shared caches must never store a /trax/ response.
_APP_CACHE_CONTROL: Final = "private, no-cache"

# See ``_AppRoute``: a built file under ``assets/`` never changes under one URL.
_ASSET_CACHE_CONTROL: Final = "private, max-age=31536000, immutable"


# -- Read routes -------------------------------------------------------------


@router.get("/search")
async def web_search(
    request: Request,
    q: str,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    kind: Inquiry.InquiryKind | None = None,
    limit: int = 50,
    *,
    fields: Annotated[list[str] | None, Query(max_length=MAX_LIST_LIMIT)] = None,
) -> list[WebView]:
    """Cross-kind search.

    Grammar: whitespace separates terms and every term must match. A bare term
    matches ``title`` or ``description`` as a case-insensitive substring;
    ``title:RE`` / ``description:RE`` match a case-insensitive regex. Only ``"``
    groups a phrase: ``'`` and backslashes are ordinary characters.

    ``fields`` names the keys each match keeps, as on ``GET /api/inquiries``.

    Args:
      request: FastAPI request object for middleware access.
      q: Bare-token and field-scoped regex search string.
      identity: Authenticated user, validated to have viewer role.
      kind: Filter to one inquiry kind; None means search all kinds.
      limit: Maximum results, 1-1000.
      fields: Row keys to send, one per repeated param; unset sends every key.

    Returns:
      matches: Matching inquiries, each as ``self`` in ``/get`` renders it.

    """
    if limit < 1 or limit > 1000:
        raise HTTPException(status_code=400, detail="limit must be in [1, 1000]")
    names = parse_fields(fields)
    try:
        terms = _parse_query(q)
        clause, params = _build_term_clause(terms)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not terms:
        return []
    if kind is not None:
        params.append(kind)
        kind_clause = f" AND kind = ${len(params)}"
    else:
        kind_clause = ""
    store = get_store(request)
    predicate = inquiry_read_filter(
        "inquiries.id",
        policy=store.access_policy,
        principal=await request_principal(request, identity),
        params=params,
    )
    params.append(limit)
    sql = vetted_sql(
        "SELECT * FROM inquiries WHERE (",
        clause,
        ")",
        kind_clause,
        "" if predicate == "TRUE" else f" AND ({predicate})",
        " ORDER BY created DESC, id DESC LIMIT $",
        str(len(params)),
    )
    async with _heavy_read_slot(store), store.engine.acquire() as conn, tx(conn):
        # A field-scoped ``~*`` regex runs POSIX-side in Postgres, where a
        # pathological pattern (catastrophic backtracking) can pin the backend
        # for an unbounded time. Python ``re.compile`` only validates syntax,
        # not runtime cost, so a viewer could otherwise DoS the cluster with one
        # query. ``SET LOCAL statement_timeout`` (transaction-scoped, hence the
        # ``tx``) caps each search; a regex that exceeds it is aborted as a 400
        # rather than holding the connection. The bound is a server constant,
        # never client input, so it interpolates safely.
        await apply_regex_statement_timeout(conn)
        # ``_build_term_clause`` validates the regex with Python's ``re``, but
        # Postgres ``~*`` runs POSIX: patterns valid in Python and not POSIX
        # (``(?P<name>...)``, ``\z``, ...) trip the engine at query time, and
        # a pattern too expensive to finish trips the timeout above. Both are
        # the caller's mistake, so both are 400s.
        #
        # Shared with ``/api/inquiries`` rather than repeated here: the local
        # copy this replaced caught ``PostgresSyntaxError``, which an invalid
        # regex never raises (it is SQLSTATE 2201B), so it silently did
        # nothing while reading as though it worked.
        with regex_failures_as_400():
            rows = await conn.fetch(sql, *params)
    matches = [_row_to_dict(r) for r in rows]
    if names is None:
        return matches
    return [{k: v for k, v in m.items() if k in names} for m in matches]


@router.get("/search_sessions")
async def web_search_sessions(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    q: str = "",
    *,
    near: UUID | None = None,
    spawned: str = "",
    mode: SearchMode = "fused",
    limit: int = 20,
    whose: FeedWhose | None = None,
    hidden: bool = False,
) -> WebView:
    """Hybrid session search: the deployment's vector arm + scoped tsvector, RRF-merged.

    ``mode`` picks the arms: ``fused`` (the default) runs both, ``keyword`` the
    full-text arm alone, ``vector`` the vector arm alone. The vector arm runs only
    when the deployment has one whose model is loaded. Without it the route answers
    with what is left rather than fail -- a search never loads a model -- and flags
    the degrade in the response (``degraded: true``, ``semantic: false``).

    A search takes words (``q``) or a session (``near``), never both. Near a
    session, the query is the vector of what that session last said: the hits are
    the records of other sessions nearest it, by the vector arm alone. A session
    the caller does not read, or one with no vector yet, has no hits. With
    ``spawned``, the session is the one ``near`` spawned, at any depth, under that
    CLI session id: an agent names another agent of its run so, knowing its own
    session's id and the other's CLI id alone. With none such there are no hits.

    Args:
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.
      q: The search query. Full-text terms feed ``websearch_to_tsquery``.
      near: The session to search near, in place of ``q``.
      spawned: The CLI session id of the session ``near`` spawned, to search
        near in its place.
      mode: The arms to run.
      limit: Maximum merged hits, 1-200.
      whose: Whose sessions to search, as the feed's ``whose`` says. Unnamed, a
        person searches their own, as the console opens on them, and the
        configured assistant every one it reads, since it holds none of the
        sessions it is asked about.
      hidden: Search the ``private`` sessions the caller reads too.

    Returns:
      body: ``{"hits": [...], "semantic": bool, "degraded": bool}`` -- each hit
        carries ``session_id``/``part``/``idx`` (where the console opens),
        ``title``, ``field``/``chunk``, ``score``, ``source``, ``snippet``. A session
        whose transcript the caller does not read has no hit.

    """
    if limit < 1 or limit > _SESSION_SEARCH_MAX_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"limit must be in [1, {_SESSION_SEARCH_MAX_LIMIT}]",
        )
    if near is None and not q.strip():
        raise HTTPException(status_code=400, detail="q must be non-empty")
    if near is not None and q.strip():
        raise HTTPException(status_code=400, detail="give q or near, not both")
    if near is not None and mode == "keyword":
        raise HTTPException(
            status_code=400,
            detail="near is searched by vector, not by keyword",
        )
    if near is None and spawned:
        raise HTTPException(
            status_code=400,
            detail="spawned names what near spawned; give near",
        )
    store = get_store(request)
    async with _heavy_read_slot(store):
        hits, searched = await search_sessions(
            store.engine,
            query=q if near is None else near,
            spawned=spawned,
            vectors=_state(request).vector_search,
            mode=mode,
            limit=limit,
            scope=await feed_scope(
                request,
                identity,
                whose=whose or _searched_by_default(request, identity),
                hidden=hidden,
            ),
        )
    return {
        "hits": [_session_hit_to_dict(hit) for hit in hits],
        "semantic": searched,
        "degraded": mode != "keyword" and not searched,
    }


@router.get("/search_inquiries")
async def web_search_inquiries(
    request: Request,
    q: str,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    mode: SearchMode = "fused",
    kind: Inquiry.InquiryKind | None = None,
    limit: int = 20,
) -> WebView:
    """Hybrid inquiry search over inquiry texts and edge notes, RRF-merged.

    ``mode`` picks the arms as on ``/search_sessions``, which degrades the same way.

    Args:
      request: FastAPI request object for middleware access.
      q: The search query. Keyword terms feed ``websearch_to_tsquery``.
      identity: Authenticated user, validated to have viewer role.
      mode: The arms to run; ``fused`` when unnamed.
      kind: The one inquiry kind to search; unnamed, every kind.
      limit: Maximum merged hits, 1-200.

    Returns:
      body: ``{"hits": [...], "semantic": bool, "degraded": bool}`` -- each hit
        carries ``inquiry_id``, ``kind``, ``seq``, ``title``, ``field`` (``text``, or
        ``edge:<edge_kind>:<to_id>`` for a note), ``score``, ``source`` and
        ``snippet``. A hit the caller may not read, or a note with an end the
        caller may not read, is not among them.

    """
    store = get_store(request)
    try:
        async with _heavy_read_slot(store):
            hits, searched = await search_inquiries(
                store.engine,
                query=q,
                vectors=_state(request).vector_search,
                policy=store.access_policy,
                principal=await request_principal(request, identity),
                sessions=await transcript_reader(request, identity),
                mode=mode,
                kind=kind,
                limit=limit,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "hits": [_inquiry_hit_to_dict(hit) for hit in hits],
        "semantic": searched,
        "degraded": mode != "keyword" and not searched,
    }


@router.get("/recent_changes")
async def web_recent_changes(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    limit: int = 50,
) -> list[WebView]:
    """Most-recent ``change_log`` rows, snapshot deltas flattened.

    Args:
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.
      limit: Maximum results, 1-1000.

    Returns:
      changes: Change log deltas, newest first.

    """
    if limit < 1 or limit > 1000:
        raise HTTPException(status_code=400, detail="limit must be in [1, 1000]")
    store = get_store(request)
    params: list[object] = [limit]
    predicate = store.change_read_filter(
        "c",
        params=params,
        principal=await request_principal(request, identity),
    )
    async with _heavy_read_slot(store), store.engine.acquire() as conn, tx(conn):
        await apply_regex_statement_timeout(conn)
        rows = await conn.fetch(
            vetted_sql(
                _CHANGE_SELECT,
                "" if predicate == "TRUE" else f" WHERE ({predicate})",
                " ORDER BY c.created DESC, c.id DESC LIMIT $1",
            ),
            *params,
        )
    return [_change_to_dict(r) for r in rows]


MOST_FOCI: Final = 10
"""The most ``focus`` values one ``/api/web/graph`` read takes."""


_NOT_WORK: Final[tuple[Change.Kind, ...]] = (
    "marginal_cost",
    "dependency_changed",
    "implicit_subs_opened",
    "implicit_subs_closed",
    "purged",
    *Change.PROTECTED_KINDS,
)
"""Changes the server makes around a record, not work on it: cost roll-ups, a child's
alert to its parents, subscription hooks, a purge and an admin's lock."""

# Static SQL literal matching ``idx_change_log_work_key_created``'s partial
# predicate verbatim so Postgres proves index eligibility on generic plans too
# (a bound ``kind <> ALL($3::text[])`` parameter prevents partial-index matching).
_NOT_WORK_SQL: Final = vetted_sql(
    "(",
    ", ".join(f"'{kind}'" for kind in _NOT_WORK),
    ")",
)


@router.get("/worked_on")
async def web_worked_on(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    limit: int = 10,
) -> list[WorkedOn]:
    """Return what the reader worked on last: what its changes of 30 days touched.

    A change counts when the reader made it, its agents' by its keys among them, and it
    is work on the record (not one of :data:`_NOT_WORK`). An agent session's own
    record is left out: its changes are the run's bookkeeping, and its work shows on the
    records it changed. A workspace's Issue is left out too: each chat placed in it
    changes it, and its neighbours are every session of the workspace. Only records the
    reader may still read are listed.

    Args:
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.
      limit: Most records to return, 1-100.

    Returns:
      records: Each record once, the one changed last first, with its ``kind``
        and ``seq``, so a caller can tell it from the same record named by number.

    Raises:
      HTTPException: 400 for a ``limit`` outside 1-100.

    """
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=400, detail="limit must be in [1, 100]")
    store = get_store(request)
    principal = await request_principal(request, identity)
    async with _heavy_read_slot(store), store.engine.acquire() as conn, tx(conn):
        await apply_regex_statement_timeout(conn)
        key_rows = await conn.fetch(
            "SELECT k.id FROM api_keys k "
            "JOIN users u ON u.id = k.user_id "
            "WHERE u.email = $1",
            identity.email,
        )
        key_ids = [cast(UUID, row["id"]) for row in key_rows]
        params: list[object] = [limit, key_ids, identity.email]
        predicate = inquiry_read_filter(
            "i.id",
            policy=store.access_policy,
            principal=principal,
            params=params,
        )
        rows = await conn.fetch(
            vetted_sql(
                "WITH my_changes AS ("
                " SELECT c.subject_id, c.created FROM change_log c"
                " WHERE c.api_key_id = ANY($2::uuid[])"
                # The window bounds the walk of the log for one who changed little.
                " AND c.created > now() - interval '30 days'"
                " AND c.subject_kind <> 'AgentSession'"
                " AND c.kind NOT IN ",
                _NOT_WORK_SQL,
                " UNION ALL"
                " SELECT c.subject_id, c.created FROM change_log c"
                " WHERE c.api_key_id IS NULL AND c.actor = $3"
                " AND c.created > now() - interval '30 days'"
                " AND c.subject_kind <> 'AgentSession'"
                " AND c.kind NOT IN ",
                _NOT_WORK_SQL,
                ") SELECT m.subject_id AS id, i.kind, i.seq"
                " FROM ("
                " SELECT subject_id, max(created) AS last_at"
                " FROM my_changes GROUP BY subject_id"
                ") m"
                " JOIN inquiries i ON i.id = m.subject_id"
                " WHERE NOT coalesce(i.labels, '{}') @> ARRAY['workspace']::text[]",
                "" if predicate == "TRUE" else f" AND ({predicate})",
                " ORDER BY m.last_at DESC, m.subject_id LIMIT $1",
            ),
            *params,
        )
    return [WorkedOn.model_validate(dict(row)) for row in rows]


@router.get("/lookup/{target_id}")
async def web_lookup(
    target_id: uuid.UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
) -> WebView:
    """Resolve a UUID to its kind; 404 when not found.

    Args:
      target_id: UUID to look up.
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.

    Returns:
      view: Lightweight node with kind and id.

    """
    store = get_store(request)
    params: list[object] = [target_id]
    predicate = inquiry_read_filter(
        "inquiries.id",
        policy=store.access_policy,
        principal=await request_principal(request, identity),
        params=params,
    )
    async with store.engine.acquire() as conn:
        kind = await conn.fetchval(
            vetted_sql(
                "SELECT kind FROM inquiries WHERE id = $1",
                "" if predicate == "TRUE" else f" AND ({predicate})",
            ),
            *params,
        )
    if kind is None:
        raise HTTPException(status_code=404, detail="id not found")
    return {"kind": kind, "id": str(target_id)}


@router.get("/get/{target_id}")
async def web_get(
    target_id: uuid.UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
) -> WebView:
    """Single inquiry + edges + backlinks + recent changes, for the SPA.

    ``self`` is the inquiry as ``GET /api/inquiries/{id}`` serves it, unset fields
    ``null``, less the relation fields: ``edges`` and ``backlinks`` carry those,
    grouped by edge kind with each peer's title and status. ``changes`` holds the
    latest 50, newest first.

    Args:
      target_id: UUID of the node to fetch.
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.

    Returns:
      view: ``self``, ``edges``, ``backlinks`` and ``changes``.

    """
    store = get_store(request)
    principal = await request_principal(request, identity)
    params: list[object] = [target_id]
    predicate = inquiry_read_filter(
        "inquiries.id",
        policy=store.access_policy,
        principal=principal,
        params=params,
    )
    async with store.engine.acquire() as conn:
        row = await conn.fetchrow(
            vetted_sql(
                "SELECT * FROM inquiries WHERE id = $1",
                "" if predicate == "TRUE" else f" AND ({predicate})",
            ),
            *params,
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Record not found")
        edges = await _grouped_edges(
            conn,
            target_id,
            direction="outbound",
            policy=store.access_policy,
            principal=principal,
        )
        backlinks = await _grouped_edges(
            conn,
            target_id,
            direction="inbound",
            policy=store.access_policy,
            principal=principal,
        )
        params = [target_id]
        predicate = store.change_read_filter("c", params=params, principal=principal)
        changes = await conn.fetch(
            vetted_sql(
                _CHANGE_SELECT,
                " WHERE c.subject_id = $1",
                "" if predicate == "TRUE" else f" AND ({predicate})",
                " ORDER BY c.created DESC, c.id DESC LIMIT 50",
            ),
            *params,
        )
    return {
        "self": _row_to_dict(row),
        "locked": row["locked"],
        "edges": edges,
        "backlinks": backlinks,
        "changes": [_change_to_dict(c) for c in changes],
    }


_GRAPH_NODE_COLS: Final = (
    "id, kind, seq, title, status, created, belief_judgement, belief_confidence"
)

# The ids ``/graph`` returns: the newest ``$1`` nodes, each followed by the older nodes
# it shares an edge with, cut at ``$1``. A node ranks by the newest ``created`` among
# itself and the recent nodes it shares an edge with, a tie going to the newer node,
# so a cited paper sorts right behind the newest belief citing it.
#
# Neighbours count inside ``limit`` because it is the one bound the caller sets:
# closing the newest ``limit`` over every neighbour answered ``limit=1`` with 5,002
# nodes (R3-02). Neo4j Browser bounds its view the same way: ``initialNodeDisplay``
# caps every node drawn, and it draws only relationships between drawn nodes.
_GRAPH_KEPT_IDS: Final = (
    "WITH recent AS ("
    " SELECT id, created FROM inquiries{recent_where} ORDER BY created DESC, id DESC LIMIT $1"
    "), reached AS ("
    " SELECT id, created AS seen FROM recent"
    " UNION ALL SELECT e.to_id, r.created FROM edges e"
    " JOIN recent r ON e.from_id = r.id"
    " UNION ALL SELECT e.from_id, r.created FROM edges e"
    " JOIN recent r ON e.to_id = r.id"
    ") SELECT r.id FROM reached r JOIN inquiries i ON i.id = r.id{reached_where}"
    " GROUP BY r.id, i.created"
    " ORDER BY max(r.seen) DESC, i.created DESC, r.id DESC LIMIT $1"
)


@router.get("/graph")
async def web_graph(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    limit: int | None = None,
    focus: Annotated[list[str] | None, Query(max_length=MOST_FOCI)] = None,
    hops: int = 2,
) -> WebView:
    """Return the inquiry graph as typed nodes + directed edges, for the SPA.

    At most ``limit`` nodes, at least 1, and the edges between them. The newest
    inquiries come first, each followed by the older ones it links to in either
    direction, so an old-but-still-cited node (e.g. a foundational paper a new
    belief proves) stays in view; selection stops at ``limit``. Every edge joins
    two returned nodes.

    With ``focus``, the nodes are instead the foci and the inquiries nearest them
    (:func:`read_neighbourhood`): all within one edge, in either direction, before
    any two away, and so on to ``hops``, newest first within a hop, until
    ``limit``; with several foci, each has a share of hop 1. Each node then
    carries ``hops``, its distance from the nearest focus, 0 for a focus.

    Nodes are the light projection (id, kind, seq, title, status, created,
    belief judgement/confidence), ordered by ``created`` ascending so the replay
    animation adds them in authoring order; edges carry ``from_id`` -> ``to_id``,
    ``edge_kind``, and ``valence`` when present. The detail view
    (:func:`web_get`) serves the full per-kind fields for one node on demand.

    Args:
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.
      limit: Most nodes to return, neighbours included, at least 1; 1000, or 60
        with a ``focus``, when unset.
      focus: The inquiries whose neighbourhood to return, at most 10, each a UUID
        or ``Kind/seq``; one that names nothing the reader may read is left out.
        Unset returns the newest.
      hops: With ``focus``, the most edges to walk from the foci, 1 to 3.

    Returns:
      graph: Nodes and edges for replay visualization, ordered by created time.

    Raises:
      HTTPException: 400 for a ``limit`` below 1, ``hops`` outside 1 to 3, or a
        ``focus`` value that is neither a UUID nor ``Kind/seq`` of a known kind;
        404 when no ``focus`` names an inquiry the reader may read. More than
        ``MOST_FOCI`` values are refused before this runs, with 422.

    """
    store = get_store(request)
    principal = await request_principal(request, identity)
    # No top: the graph view lets a person type any count, All included, and asks
    # before drawing a large one. On a benchmark of about 100,000 nodes, All answered
    # 42 MB (10 MB gzipped) in 0.7 s, and 20,000 nodes 8.6 MB in 0.16 s. The answer
    # is still bounded by what was asked, which ``limit=0`` once was not.
    if limit is not None and limit < 1:
        raise HTTPException(status_code=400, detail="limit must be at least 1")
    if hops < 1 or hops > 3:
        raise HTTPException(status_code=400, detail="hops must be in [1, 3]")
    named = [parse_named(each) for each in focus or ()]
    wanted = [each for each in named if each is not None]
    if len(wanted) < len(named):
        raise HTTPException(
            status_code=400,
            detail="focus must be record ids or Kind/seq",
        )
    async with _heavy_read_slot(store), store.engine.acquire() as conn, tx(conn):
        await apply_regex_statement_timeout(conn)
        distances: dict[UUID, int] = {}
        params: list[object] = [limit or 1000]
        if not wanted:
            recent_filter = inquiry_read_filter(
                "inquiries.id",
                policy=store.access_policy,
                principal=principal,
                params=params,
            )
            reached_filter = inquiry_read_filter(
                "i.id",
                policy=store.access_policy,
                principal=principal,
                params=params,
            )
            kept = vetted_sql(
                "IN (",
                _GRAPH_KEPT_IDS.format(
                    recent_where=""
                    if recent_filter == "TRUE"
                    else f" WHERE ({recent_filter})",
                    reached_where=""
                    if reached_filter == "TRUE"
                    else f" WHERE ({reached_filter})",
                ),
                ")",
            )
        else:
            # One query names the foci given by number; ids need none.
            found = await read_named(
                conn,
                wanted=[each for each in wanted if not isinstance(each, UUID)],
                policy=store.access_policy,
                principal=principal,
            )
            distances = await read_neighbourhood(
                conn,
                focus=[
                    each if isinstance(each, UUID) else found[each].id
                    for each in wanted
                    if isinstance(each, UUID) or each in found
                ],
                hops=hops,
                limit=limit or 60,
                policy=store.access_policy,
                principal=principal,
            )
            if distances:
                kept = "= ANY($1)"
                params = [list(distances)]
            else:
                kept = ""
        if kept:
            node_rows = await conn.fetch(
                vetted_sql(
                    "SELECT ",
                    _GRAPH_NODE_COLS,
                    " FROM inquiries WHERE id ",
                    kept,
                    " ORDER BY created ASC, id ASC",
                ),
                *params,
            )
            edge_rows = await conn.fetch(
                "SELECT from_id, to_id, edge_kind, valence FROM edges "
                "WHERE from_id = ANY($1) AND to_id = ANY($1)",
                [r["id"] for r in node_rows],
            )
        else:
            node_rows: list[asyncpg.Record] = []
            edge_rows: list[asyncpg.Record] = []
    if wanted and not distances:
        raise HTTPException(status_code=404, detail="No matching records found.")
    nodes = [_graph_node(r) for r in node_rows]
    if distances:
        for node, row in zip(nodes, node_rows, strict=True):
            node["hops"] = distances[_record_uuid(row, "id")]
    return {"nodes": nodes, "edges": [_graph_edge(r) for r in edge_rows]}


@router.get("/subscribe")
async def web_subscribe(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
) -> StreamingResponse:
    """SSE relay of mutated inquiry ids for the SPA.

    Forwards every ``NOTIFY_CHANNEL`` payload as ``{"id": "<uuid>"}``
    via :func:`iter_sse_events` -- shared with ``/api/change_log/stream``
    so both routes emit one wire shape. Gated at ``viewer`` like every
    read route (see the Auth section of ``docs/design.md``). A subscriber sees
    the id of every mutated row it reads and the SPA decides what to fetch; a
    record written to a session's transcript is relayed only to a subscriber
    who reads that session. A named ``hosts`` event, its data ``t`` alone, says the
    caller's own host list changed.

    Args:
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.

    Returns:
      stream: Server-sent events of mutated node ids.

    """
    return StreamingResponse(
        iter_sse_events(
            _state(request).engine,
            hears=(await change_pings(request, identity)).hears,
            is_active=partial(still_signed_in, request, identity=identity),
            hosts=hosts_follower(request, owner=identity.email),
        ),
        media_type="text/event-stream",
    )


_PROBE_MAX_SEC: Final = 600.0


@router.get("/subscribe/probe")
async def web_subscribe_probe(
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    first_after_sec: float = 0.0,
    every_sec: float = 0.0,
    for_sec: float = 60.0,
    forbid_transform: bool = False,
) -> StreamingResponse:
    """Stream probe frames on the caller's schedule, to test the proxy path.

    Answers what the live stream meets between this server and a browser
    without a redeploy: whether a hop holds the headers until the first body
    byte (a late ``first_after_sec``), whether it cuts an idle stream
    (``every_sec`` 0 and a long ``for_sec``), and whether ``forbid_transform``
    changes either. Each frame is ``data: {"seq": n, "t": <seconds since the
    request>}``, so a client can tell a frame held on the way from one sent
    late. The server ends the stream at ``for_sec``, so an earlier end is a
    proxy's cut.

    Args:
      identity: Authenticated user, validated to have viewer role.
      first_after_sec: Seconds before the first frame; none at or past
        ``for_sec``.
      every_sec: Seconds between frames after the first, at least 0.01; 0
        sends one frame.
      for_sec: Seconds until the server ends the stream.
      forbid_transform: Send ``Cache-Control: no-transform``, which tells a proxy
        not to compress or otherwise rewrite the body.

    Returns:
      stream: Server-sent probe frames.

    Raises:
      HTTPException: 400 when a duration is outside ``[0, 600]``, ``for_sec``
        is 0, or ``every_sec`` is between 0 and 0.01.

    """
    del identity
    schedule = (first_after_sec, every_sec, for_sec)
    if (
        any(math.isnan(sec) or sec < 0 or sec > _PROBE_MAX_SEC for sec in schedule)
        or for_sec == 0
        or 0 < every_sec < 0.01
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"first_after_sec, every_sec and for_sec must be in "
                f"[0, {_PROBE_MAX_SEC:g}]; for_sec above 0; every_sec 0 or at "
                f"least 0.01"
            ),
        )
    return StreamingResponse(
        _probe_frames(
            first_after_sec=first_after_sec,
            every_sec=every_sec,
            for_sec=for_sec,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-transform"} if forbid_transform else None,
    )


async def feed_scope(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    actor: Annotated[list[str] | None, Query(max_length=MAX_LIST_LIMIT)] = None,
    room: Annotated[list[str] | None, Query(max_length=MAX_LIST_LIMIT)] = None,
    cli: Annotated[list[str] | None, Query(max_length=MAX_LIST_LIMIT)] = None,
    kind: Annotated[list[str] | None, Query(max_length=MAX_LIST_LIMIT)] = None,
    canvas: UUID | None = None,
    whose: FeedWhose = "everyone",
    hidden: bool = False,
) -> FeedScope:
    """Read the feed's filters: each repeatable, any of its values, all of them.

    Args:
      request: The request, which carries the configuration.
      identity: Authenticated user, whose canvas ``canvas`` must be, and who
        reads.
      actor: Sessions by routing name.
      room: Sessions by a room they joined.
      cli: Sessions by the CLI they wrap.
      kind: Records by kind.
      canvas: Only the agents of this canvas of the caller: the sessions below
        its chat's by ``produced_by`` edges, to depth 4 and 500 sessions, never the
        chat's own. A canvas that is not the caller's, or holds no chat, keeps
        nothing.
      whose: ``mine``, the sessions held under the caller's account; ``campaigns``,
        those of the campaigns the caller launched; ``everyone``, every session the
        caller reads.
      hidden: Keep the ``private`` sessions the caller reads; they are left out
        otherwise.

    Returns:
      scope: The records the filters keep, read as the caller.

    """
    return FeedScope(
        actors=tuple(actor or ()),
        rooms=tuple(room or ()),
        clis=tuple(cli or ()),
        kinds=tuple(kind or ()),
        canvas=(
            None
            if canvas is None
            else CanvasAgents(canvas_id=canvas, user_id=identity.user_id)
        ),
        account=identity.email if whose == "mine" else "",
        asker=identity.email if whose == "campaigns" else "",
        reader=await transcript_reader(request, identity, hidden=hidden),
    )


@router.get("/feed")
async def web_feed(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    scope: Annotated[FeedScope, Depends(feed_scope)] = WHOLE_FEED,
    after_created: UtcDatetime | None = None,
    after_session: UUID | None = None,
    after_part: int | None = None,
    after_seq: int | None = None,
    before_created: UtcDatetime | None = None,
    before_session: UUID | None = None,
    before_part: int | None = None,
    before_seq: int | None = None,
    since: UtcDatetime | None = None,
    until: UtcDatetime | None = None,
    conversation: bool = False,
    limit: int = 200,
    tail: bool = False,
) -> FeedResponse:
    """Cross-session captured-turn feed for the multi-agent console.

    Interleaves every session's turns into one time-ordered stream so the
    console shows many agents at once.

    ``after_created`` / ``after_session`` / ``after_part`` / ``after_seq``
    together form the composite keyset cursor a poll resumes past (all are
    required; the order key is composite so a bare ``created`` resume would
    skip same-instant ties, and ``part`` joined it when the feed moved to IR
    records -- position restarts within each source file). ``since`` / ``until``
    bound a fixed historical window; ``actor`` / ``room`` / ``cli`` / ``kind`` /
    ``whose`` filter and ``hidden`` keeps ``private`` sessions (:func:`feed_scope`),
    and ``conversation=true`` keeps only what the facets count as conversation.
    ``tail=true`` returns the
    newest page (the live console's first load) so a backlog does not force a
    replay from the beginning. The response carries ``next_after`` (a composite
    cursor) for the next poll; an empty page echoes the supplied cursor so the
    tail does not rewind.

    ``before_created`` / ``before_session`` / ``before_part`` / ``before_seq``
    form an exclusive upper cursor in the same order. With ``tail=true`` they
    read the preceding page without repeating a same-instant boundary.

    Args:
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.
      scope: Which sessions and record kinds to read.
      after_created: Resume cursor: creation timestamp of last-seen turn.
      after_session: Resume cursor: session id of last-seen turn.
      after_part: Resume cursor: part index within the session.
      after_seq: Resume cursor: sequence number within the part.
      before_created: Upper cursor: creation timestamp of the oldest turn held.
      before_session: Upper cursor: session id of the oldest turn held.
      before_part: Upper cursor: part index within the session.
      before_seq: Upper cursor: sequence number within the part.
      since: Absolute window start (inclusive).
      until: Absolute window end (inclusive).
      conversation: Keep only conversation, what a person or agent said.
      limit: Maximum turns to return.
      tail: Return newest page first (true) or oldest available (false).

    Returns:
      feed: Turns across the sessions the caller reads, pagination cursor for next
        poll. A session whose transcript the caller does not read has no turn here.

    """
    del identity
    if limit < 1 or limit > 1000:
        raise HTTPException(status_code=400, detail="limit must be in [1, 1000]")
    _check_window(since, until)
    after = _feed_cursor(
        after_created,
        session_id=after_session,
        part=after_part,
        seq=after_seq,
    )
    before = _feed_cursor(
        before_created,
        session_id=before_session,
        part=before_part,
        seq=before_seq,
        direction="before",
    )
    events = await get_store(request).read_feed(
        after=after,
        before=before,
        since=since,
        until=until,
        scope=scope,
        conversation=conversation,
        limit=limit,
        tail=tail,
    )
    if events:
        last = events[-1]
        next_after = FeedCursor(
            created=last.created,
            session_id=last.session_id,
            part=last.part,
            seq=last.seq,
        )
    elif after is not None:
        next_after = FeedCursor(
            created=after[0],
            session_id=after[1],
            part=after[2],
            seq=after[3],
        )
    else:
        next_after = None
    return FeedResponse(events=events, next_after=next_after)


@router.get("/feed/facets")
async def web_feed_facets(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    scope: Annotated[FeedScope, Depends(feed_scope)] = WHOLE_FEED,
    since: UtcDatetime | None = None,
    until: UtcDatetime | None = None,
) -> FeedFacetsResponse:
    """Count the feed between ``since`` and ``until`` by session, room and kind.

    The counts are of the records ``/feed`` returns for the same window and
    filters, so the console can list agents, rooms and verbosity levels with
    their sizes before it loads any of them.

    Args:
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.
      scope: Which sessions and record kinds to count.
      since: Window start (inclusive); unset counts from the first record.
      until: Window end (inclusive); unset counts to the last.

    Returns:
      facets: Per session, room and record kind, what the window holds of the
        sessions the caller reads.

    """
    _check_window(since, until)
    del identity
    facets = await get_store(request).read_feed_facets(
        since=since,
        until=until,
        scope=scope,
    )
    # A renamed class's rows are stored under two kinds, and are one to a client:
    # counted together, under the kind the feed serves them by.
    counts: dict[str, int] = {}
    for facet in facets.kinds:
        served = served_kind(facet.kind)
        counts[served] = counts.get(served, 0) + facet.count
    return facets.model_copy(
        update={
            "kinds": sorted(
                (
                    FeedKindFacet(kind=kind, count=count)
                    for kind, count in counts.items()
                ),
                key=lambda facet: (-facet.count, facet.kind),
            ),
        },
    )


@router.get("/feed/histogram")
async def web_feed_histogram(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    scope: Annotated[FeedScope, Depends(feed_scope)] = WHOLE_FEED,
    since: UtcDatetime | None = None,
    until: UtcDatetime | None = None,
    buckets: int = 120,
) -> FeedHistogramResponse:
    """Count the feed's records per time bucket, over at most the last 7 days.

    Buckets have a round width (seconds up to hours, then whole days), the
    finest that fits the span in at most ``buckets``, and start on a multiple of
    it from the Unix epoch; every bucket from the one holding ``since`` through
    the one holding ``until`` is listed, empty ones as 0. A ``since`` more than
    7 days ago starts the span 7 days ago.

    Args:
      request: FastAPI request object for middleware access.
      identity: Authenticated user, validated to have viewer role.
      scope: Which sessions and record kinds to count.
      since: Span start; unset starts at the first record of the last 7 days.
      until: Span end; unset ends now.
      buckets: Most buckets to return, 2 to 1000.

    Returns:
      histogram: The grid and each bucket's record count, oldest first, of the
        sessions the caller reads.

    Raises:
      HTTPException: 400 for ``buckets`` outside 2 to 1000, an ``until`` before
        ``since``, or an ``until`` more than 7 days ago.

    """
    del identity
    if buckets < 2 or buckets > 1_000:
        raise HTTPException(status_code=400, detail="buckets must be in [2, 1000]")
    _check_window(since, until)
    # The histogram counts the span's records one by one, so it reaches back a week
    # at most. On a benchmark of 9 million records, spans of 1.9 million took up to
    # 0.16 s at the median and 0.21 s at worst.
    earliest = datetime.now(UTC) - timedelta(days=7)
    if until is not None and until.astimezone(UTC) < earliest:
        raise HTTPException(
            status_code=400,
            detail="until must be within the last 7 days",
        )
    return await get_store(request).read_feed_histogram(
        since=since,
        until=until,
        earliest=earliest,
        buckets=buckets,
        scope=scope,
    )


# -- JSON serialization ------------------------------------------------------


_SNAPSHOT_COLUMNS: tuple[str, ...] = tuple(f.name for f in fields(Snapshot))

_CHANGE_FROM: Final = (
    "FROM change_log c "
    "LEFT JOIN inquiries si ON si.id = c.subject_id "
    "LEFT JOIN api_keys k ON k.id = c.api_key_id "
    "LEFT JOIN users k_user ON k_user.id = k.user_id "
    "LEFT JOIN users actor_user ON actor_user.email = c.actor AND c.api_key_id IS NULL"
)
"""``change_log`` as ``c``, joined to its subject's ``seq`` and whoever made each change."""

_CHANGE_PRINCIPAL: Final = "COALESCE(k_user.email, actor_user.email)"
"""The email of the person who made a change: its key's owner, or its actor's."""

_CHANGE_SELECT: Final = vetted_sql(
    "SELECT c.*, si.seq AS subject_seq, ",
    _CHANGE_PRINCIPAL,
    " AS principal ",
    _CHANGE_FROM,
)


_PEER_COLUMNS: Final = (
    "t.kind AS peer_kind, t.seq AS peer_seq, t.title AS peer_title, "
    "t.status AS peer_status, t.belief_judgement AS peer_judgement, "
    "t.created AS peer_created, t.issue_priority AS peer_priority, "
    "t.agentsession_cli_session_id AS peer_cli_session_id"
)
"""SELECT fragment for the joined inquiry on the far end of an edge."""


async def optional_identity(request: Request) -> AuthIdentity | None:
    """Resolve the request's principal without raising on missing credentials.

    Wraps :func:`auth.current_user` so the HTML page routes can branch
    on "is the caller signed in?" without the 401 the bearer/session
    dependency raises when no credential is present. Used as a
    FastAPI dependency so tests can override it via
    ``app.dependency_overrides[optional_identity] = ...`` instead of
    monkey-patching the real auth lookup.

    Returns ``None`` when ``app.state.engine`` is missing (the FastAPI
    test apps in ``web_test.py`` mount the router without booting the
    real lifespan) so the page handlers degrade gracefully instead of
    raising ``AttributeError``.

    Args:
      request: FastAPI request object for middleware access.

    Returns:
      identity: Authenticated principal, or None if missing/invalid credentials.

    """
    if not hasattr(_state(request), "engine"):
        return None
    try:
        return await current_user(request)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        return None


def attach(
    app: FastAPI,
    *,
    assets_dir: Path | None = None,
    static_dir: Path | None = None,
    app_dir: Path | None = None,
) -> None:
    """Mount the read-API router, the sign-in page, ``/static/*`` and ``/trax/*``.

    ``/static`` serves ``static_dir`` when given, so an operator can serve files
    written after deploy (e.g. a generated report) without copying them into
    the source tree; unset mounts none.

    ``/trax/`` serves a separately built web app from ``app_dir`` to the callers
    the API answers (every caller under ``--no-auth``), with ``index.html`` at
    ``/trax/`` and at every path of the app's own routes (``/trax/ref/Issue/7``),
    which name no file of the build; any other caller's entry page redirects to
    the sign-in page, and its other files answer 401. The directory is
    resolved on every request, so it may be missing at startup (``/trax/``
    answers 404) or be a symlink swapped to a new build without a restart.
    With it, the old UI's paths answer 302 into the app: ``/`` to ``/trax/``,
    and ``/me``, ``/admin``, ``/graph`` and ``/console`` to the app's
    ``settings``, ``admin``, ``graph`` and ``console``. So does
    ``/app/``, the app's address before ``/trax/``: each ``/app/<path>?<query>``
    answers 302 to ``/trax/<path>?<query>``. Without it, nothing is served at
    those paths.

    Idempotent: a second call is a no-op, so the first call's directories win.
    ``server._configure_app`` attaches the module-global app, and a test that
    reuses it must not stack duplicate routes (TRK-SRV-002).

    Args:
      app: FastAPI instance to mount routes on.
      assets_dir: Directory holding ``login.html`` and ``device.html`` (overrides the
        bundled ones).
      static_dir: Directory to serve at /static; unset mounts none.
      app_dir: Directory of a built web app to serve at /trax/; unset mounts none.

    """
    if app in _ATTACHED:
        return
    _ATTACHED.add(app)
    assets = assets_dir or (_CWD / "assets")
    app.include_router(router, prefix="/api/web")

    if static_dir is not None and static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    if app_dir is not None:
        _get(app, "/trax/{path:path}", _AppRoute(files=_app_files(app_dir)))
        _get(app, "/app/{path:path}", _moved_app)
        # Stored links name ``/`` with a ``#/...`` route, which the browser keeps
        # across a redirect whose ``Location`` has none, and the app's router moves
        # an old route onto its path. 302, not 301: a browser keeps a 301 for good,
        # which would pin these paths to ``/trax/`` past any later move.
        for path, location in (
            ("/", "/trax/"),
            ("/me", "/trax/settings"),
            ("/admin", "/trax/admin"),
            ("/graph", "/trax/graph"),
            ("/console", "/trax/console"),
        ):
            _get(app, path, _RedirectRoute(location=location))
    _add_login_route(app, page_path=assets / "login.html", app_dir=app_dir)
    _add_device_route(app, page_path=assets / "device.html", app_dir=app_dir)


# What a browser fetches to offer "Install" before anyone has signed in: Chrome asks
# for the manifest and its icons without the session cookie. They hold nothing but a
# name and a logo.
_INSTALL_FILES: Final = frozenset(
    {"manifest.webmanifest", "icon-192.png", "icon-512.png"},
)


# Files are served through ``get_response`` from a route, not by mounting the
# ``StaticFiles`` app: a mount has no dependency injection for the session check, and
# it answers 500 to every request while the directory is missing (its ``check_config``
# raises), where this answers 404. ``lookup_path`` re-resolves the directory's
# ``realpath`` per request and refuses any path that leaves it, symlinks included.
#
# Every response, errors included, is ``private``. A shared cache in front of the
# server may store responses by file extension (Cloudflare does for ``.js``, 404s
# included; measured on production), which would hand one user's copy of the app to
# anyone and pin a 401 or 404 for everyone. ``private`` keeps shared caches out.
#
# A file found under ``assets/`` is named by its content's hash, so the browser keeps
# it for good (``_ASSET_CACHE_CONTROL``) and a repeat visit asks for none of them.
# That includes a 304, whose headers replace the stored ones: answered ``no-cache``,
# an asset cached before this rule would be revalidated for as long as its hash
# lasts. Everything else, errors included, gets ``_APP_CACHE_CONTROL``, whose
# ``no-cache`` makes browsers revalidate, so a new build's entry page is seen as soon
# as it lands.
@dataclass(frozen=True, slots=True, kw_only=True)
class _AppRoute:
    files: StaticFiles

    async def __call__(
        self,
        request: Request,
        path: str,
        identity: Annotated[AuthIdentity | None, Depends(optional_identity)],
    ) -> Response:
        try:
            response = await self._respond(request, path or "index.html", identity)
        except StarletteHTTPException as err:
            raise HTTPException(
                status_code=err.status_code,
                detail=err.detail,
                headers={**(err.headers or {}), "Cache-Control": _APP_CACHE_CONTROL},
            ) from err
        hashed = path.startswith("assets/") and response.status_code in {200, 304}
        response.headers["Cache-Control"] = (
            _ASSET_CACHE_CONTROL if hashed else _APP_CACHE_CONTROL
        )
        return response

    async def _respond(
        self,
        request: Request,
        path: str,
        identity: AuthIdentity | None,
    ) -> Response:
        if identity is not None or path in _INSTALL_FILES:
            try:
                return await self._file(request, path)
            except StarletteHTTPException as err:
                # Starlette answers 401 when it cannot read a file. For a signed-in
                # caller that would read as "signed out"; an unreadable build is
                # the deploy's fault.
                if err.status_code != 401:
                    raise
                raise HTTPException(
                    status_code=500,
                    detail="the app build is not readable by the server",
                ) from err
        # Refused where the API refuses the caller. Only the entry page redirects, at
        # any of the app's routes: a script or stylesheet cannot use a login page. It
        # does so on a server that signs no browser in too, since the login page says
        # so; a 401 there left a bare JSON error at the address a new user opens first.
        # The path's shape alone decides here, so a signed-out caller learns nothing
        # of what a build holds: a route's last part names no file type.
        last = path.rsplit("/", 1)[-1]
        if path != "index.html" and (not _is_route(path) or "." in last):
            raise HTTPException(status_code=401, detail="not authenticated")
        return _login_redirect(request)

    async def _file(self, request: Request, path: str) -> Response:
        """Return the build's file at ``path``, or its entry page for a route no file names."""
        try:
            return await self.files.get_response(path, scope=request.scope)
        except StarletteHTTPException as err:
            # A name in the build that is refused, such as a symlink out of it,
            # stays refused.
            named = Path(self.files.directory or "", path)
            if (
                err.status_code != 404
                or not _is_route(path)
                or await asyncio.to_thread(named.is_symlink)
            ):
                raise
        return await self.files.get_response("index.html", scope=request.scope)


# A hashed asset an old page asks for after a deploy stays a 404, which the app answers
# by loading again; the entry page in its place would fail as a script. A path that
# would leave the build is no route either: it stays refused.
def _is_route(path: str) -> bool:
    """Return whether ``path`` may be one of the app's routes (``ref/Issue/7``)."""
    parts = path.split("/")
    return (
        not path.startswith(("/", "\\", "assets/"))
        and "." not in parts
        and ".." not in parts
    )


# The app's address before ``/trax/``, which records, chats and docs still link to.
# The same path and query under ``/trax/``, and the browser keeps the hash. 302 as on
# the old UI's paths, and here it matters more: another app takes ``/app/`` next, which
# a browser holding a 301 would never reach.
async def _moved_app(request: Request, path: str) -> RedirectResponse:
    """Return a 302 to ``/trax/<path>?<query>`` for ``/app/<path>?<query>``."""
    query = request.url.query
    return RedirectResponse(
        f"/trax/{path}?{query}" if query else f"/trax/{path}",
        status_code=302,
        headers={"Cache-Control": _APP_CACHE_CONTROL},
    )


# Signed in or not: ``/trax/`` decides sign-in. ``no-cache`` as on ``/trax/``, so a
# change of where a path leads is seen at once.
@dataclass(frozen=True, slots=True, kw_only=True)
class _RedirectRoute:
    location: str

    async def __call__(self) -> RedirectResponse:
        return RedirectResponse(
            self.location,
            status_code=302,
            headers={"Cache-Control": _APP_CACHE_CONTROL},
        )


# The sign-in page is the server's own, so its app name is not a setting: it is the
# name the served build gives itself, read on every request as the build is (a build
# may be swapped under a running server), and Trackinizer when there is none.
@dataclass(frozen=True, slots=True, kw_only=True)
class _LoginPageRoute:
    page_path: Path
    app_dir: Path | None

    async def __call__(self) -> HTMLResponse:
        name = _app_name(self.app_dir)
        return HTMLResponse(
            self.page_path.read_text().replace("{{app_name}}", html.escape(name)),
        )


# The device page asks the API for everything it shows, so it holds nothing of anyone's
# and is served as the sign-in page is. A visitor who is not signed in is sent to sign
# in and back, with the code the link carried.
@dataclass(frozen=True, slots=True, kw_only=True)
class _DevicePageRoute:
    page_path: Path
    app_dir: Path | None

    async def __call__(
        self,
        request: Request,
        identity: Annotated[AuthIdentity | None, Depends(optional_identity)],
    ) -> Response:
        if identity is None:
            return _login_redirect(request)
        name = _app_name(self.app_dir)
        return HTMLResponse(
            self.page_path.read_text().replace("{{app_name}}", html.escape(name)),
            headers={"Cache-Control": _APP_CACHE_CONTROL},
        )


def _add_device_route(app: FastAPI, page_path: Path, app_dir: Path | None) -> None:
    """Mount the device login page when its asset exists."""
    if page_path.is_file():
        _get(
            app,
            DEVICE_PAGE_PATH,
            _DevicePageRoute(page_path=page_path, app_dir=app_dir),
        )


def _add_login_route(app: FastAPI, page_path: Path, app_dir: Path | None) -> None:
    """Mount the login page when its asset exists."""
    if page_path.is_file():
        _get(
            app,
            "/auth/login_page",
            _LoginPageRoute(page_path=page_path, app_dir=app_dir),
        )


def _app_name(app_dir: Path | None) -> str:
    """Return the name in the build's ``manifest.webmanifest``, else ``Trackinizer``."""
    if app_dir is not None:
        try:
            manifest = json_loads(
                (app_dir / "manifest.webmanifest").read_bytes(),
                dict[str, object],
            )
        except (OSError, ValueError):
            return _DEFAULT_APP_NAME
        name = manifest.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return _DEFAULT_APP_NAME


def _login_redirect(request: Request) -> RedirectResponse:
    """Return a 302 to ``/auth/login_page``, whose ``next`` leads back here."""
    next_url = request.url.path
    if request.url.query:
        next_url = f"{next_url}?{request.url.query}"
    return RedirectResponse(
        url=f"/auth/login_page?next={quote(next_url, safe='')}",
        status_code=302,
    )


# Every component must be present together: a partial cursor cannot resume the
# ``(created, session_id, part, idx)`` order and is a client error.
#
# ``part`` is the one exception -- it defaults to 0 when the rest are given, so a client
# written against the pre-IR three-part cursor still resumes rather than 400ing. It
# cannot skip rows: 0 is the lowest real part, and a legacy backfill sits at -1, which
# such a client never asked about.
def _feed_cursor(
    created: datetime | None,
    session_id: UUID | None,
    part: int | None,
    seq: int | None,
    *,
    direction: Literal["after", "before"] = "after",
) -> tuple[datetime, UUID, int, int] | None:
    """Assemble the composite feed cursor, or ``None`` when unset."""
    if created is None and session_id is None and seq is None and part is None:
        return None
    if (
        created is None
        or session_id is None
        or seq is None
        or (direction == "before" and part is None)
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "before_created, before_session, before_part, before_seq must "
                "be given together"
                if direction == "before"
                else "after_created, after_session, after_seq must be given together"
            ),
        )
    return (created, session_id, 0 if part is None else part, seq)


def _check_window(since: datetime | None, until: datetime | None) -> None:
    """Refuse a window that ends before it starts; a naive time is UTC."""
    if (
        since is not None
        and until is not None
        and until.astimezone(UTC) < since.astimezone(UTC)
    ):
        raise HTTPException(status_code=400, detail="until must not be before since")


# Fields: ``title``, ``description``. Bare tokens search both. ``shlex.split`` reads
# the query as a shell line, which is wrong twice: ``\`` escapes the next character,
# so ``title:\d+`` reached Postgres as ``d+``, and ``'`` opens a quote, so ``don't``
# failed as unterminated. Only ``"`` groups, the grammar ``docs/api.md`` states.
# ``#`` is not a comment either.
def _parse_query(q: str) -> list[tuple[str | None, str]]:
    """Tokenize a search query into ``(field, pattern)`` terms."""
    lexer = shlex.shlex(q, posix=True)
    lexer.whitespace_split = True
    lexer.quotes = '"'
    lexer.escape = ""
    lexer.commenters = ""
    out: list[tuple[str | None, str]] = []
    for tok in lexer:
        if not tok:
            continue
        if ":" in tok and not tok.startswith(":"):
            field, _, rest = tok.partition(":")
            if field in {"title", "description"}:
                if not rest:
                    raise ValueError(f"Enter a search term after '{field}:'.")
                out.append((field, rest))
                continue
        out.append((None, tok))
    return out


# Multiple bare tokens (``foo bar``) intersect: a row must match every token. Field-
# qualified tokens (``title:^x$``) compose with the same AND semantics. Field-qualified
# regexes are validated client- side via :func:`re.compile` so a malformed pattern
# surfaces as a :class:`ValueError` -- the route turns that into 400, not 500.
def _build_term_clause(
    terms: Sequence[tuple[str | None, str]],
) -> tuple[str, list[object]]:
    """Render ``terms`` as a SQL AND clause + bind params."""
    params: list[object] = []
    clauses: list[str] = []
    for query_field, pattern in terms:
        if query_field is None:
            # Escape the token's ILIKE wildcards so a bare ``%`` / ``_`` is a
            # literal term, not a match-everything pattern (TRK-SRV-001). The
            # backslash escape is itself escaped first so a literal ``\`` in
            # the token can't consume the following char. The ``%...%`` we add
            # is the intentional substring wildcard.
            escaped = (
                pattern.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            params.append(f"%{escaped}%")
            ph = f"${len(params)}"
            clauses.append(
                f"(title ILIKE {ph} ESCAPE '\\' OR description ILIKE {ph} ESCAPE '\\')",
            )
        else:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"Check the regular expression for {query_field}.",
                ) from exc
            params.append(pattern)
            ph = f"${len(params)}"
            clauses.append(f"{query_field} ~* {ph}")
    return " AND ".join(clauses), params


# Carries id, kind, seq, title, status (so the view can dim retired ``stopped`` /
# ``abandoned`` / ``invalid`` nodes), created (the replay order key), and -- for Beliefs -- judgement +
# confidence so the view can encode a claim's verdict and certainty. The two belief
# fields are emitted only when present, so a non-Belief row stays clean.
def _graph_node(row: asyncpg.Record) -> WebView:
    """Light node projection for the graph view."""
    out: WebView = {
        "id": str(_record_uuid(row, "id")),
        "kind": _record_str(row, "kind"),
        "seq": _record_int(row, "seq"),
        "title": row["title"] or "",
        "status": _record_str(row, "status"),
        "created": _isoformat(_record_datetime(row, "created")),
    }
    if row["belief_judgement"] is not None:
        out["judgement"] = row["belief_judgement"]
    if row["belief_confidence"] is not None:
        out["confidence"] = row["belief_confidence"]
    return out


# ``valence`` is present only on ``proves`` / ``favors`` citations (NULL on structural
# edges); the key is omitted when absent so the SPA never has to special-case a null.
def _graph_edge(row: asyncpg.Record) -> WebView:
    """Typed directed link for the graph view."""
    out: WebView = {
        "from_id": str(_record_uuid(row, "from_id")),
        "to_id": str(_record_uuid(row, "to_id")),
        "edge_kind": _record_str(row, "edge_kind"),
    }
    valence = row["valence"]
    if valence is not None:
        out["valence"] = valence
    return out


# Kind-specific columns surface only when populated on this row; NULL columns are
# omitted so the JSON doesn't carry irrelevant nulls per kind.
def _session_hit_to_dict(hit: SessionSearchHit) -> WebView:
    """Flatten one ``SessionSearchHit`` to JSON for the console."""
    return {
        "session_id": str(hit.session_id),
        "part": hit.part,
        "idx": hit.idx,
        "field": hit.field,
        "chunk": hit.chunk,
        "score": hit.score,
        "source": hit.source,
        "snippet": hit.snippet,
        "title": hit.title,
    }


def _inquiry_hit_to_dict(hit: InquirySearchHit) -> WebView:
    """Flatten one ``InquirySearchHit`` to JSON."""
    return {
        "inquiry_id": str(hit.inquiry_id),
        "kind": hit.kind,
        "seq": hit.seq,
        "title": hit.title,
        "field": hit.field,
        "score": hit.score,
        "source": hit.source,
        "snippet": hit.snippet,
    }


# The one inquiry serializer, so ``/get`` and ``GET /api/inquiries/{id}`` agree field
# for field, ``null`` for unset. The relation fields are dropped rather than served
# empty: ``from_row`` reads no edges, and ``web_get`` sends them as ``edges`` /
# ``backlinks``.
def _row_to_dict(row: asyncpg.Record) -> WebView:
    """Serialize an ``inquiries`` row as its kind's dataclass, less its relations."""
    kind = cast(Inquiry.InquiryKind, _record_str(row, "kind"))
    inquiry = KIND_TO_CLASS[kind].from_row(row)
    relations = inquiry_relation_fields()
    return {
        key: value for key, value in tag_row(inquiry).items() if key not in relations
    }


# Identity columns surface at top level; the flat ``old_*`` / ``new_*`` snapshot columns
# gather into nested ``old`` / ``new`` objects with only-populated keys present.
def _change_to_dict(row: asyncpg.Record) -> WebView:
    """Flatten a ``change_log`` row to JSON."""
    api_key_id = row.get("api_key_id")
    caused_by = row["caused_by"]
    out: WebView = {
        "id": str(_record_uuid(row, "id")),
        "created": _isoformat(_record_datetime(row, "created")),
        "actor": _record_str(row, "actor"),
        "principal": row.get("principal") or "",
        "api_key_id": (None if api_key_id is None else str(api_key_id)),
        "subject_id": str(_record_uuid(row, "subject_id")),
        "subject_kind": _record_str(row, "subject_kind"),
        "subject_seq": row.get("subject_seq"),
        "kind": _record_str(row, "kind"),
        "caused_by": str(caused_by) if caused_by else None,
        "reason": row["reason"] or "",
    }
    out["old"] = _snapshot_to_dict(row, prefix="old_")
    out["new"] = _snapshot_to_dict(row, prefix="new_")
    return out


def _snapshot_to_dict(row: asyncpg.Record, *, prefix: str) -> WebView:
    """Pull one side of the delta off a row as a populated-only JSON dict."""
    out: WebView = {}
    for column in _SNAPSHOT_COLUMNS:
        if column == "marginal_cost":
            out["marginal_cost"] = {
                "agent_usd": from_plain(row[prefix + "marginal_cost_agent_usd"], float),
                "resource_usd": from_plain(
                    row[prefix + "marginal_cost_resource_usd"],
                    float,
                ),
            }
            continue
        row_column = prefix + column
        if row_column not in row:
            continue
        value = row[row_column]
        if value is None:
            continue
        if column in ("labels", "subscribers", "issue_kind"):
            out[column] = from_plain(value, list[str])
        elif column == "experiment_codechanges":
            out[column] = [str(uid) for uid in from_plain(value, list[UUID])]
        elif isinstance(value, UUID):
            out[column] = str(value)
        else:
            out[column] = value
    return out


# ``peer_priority`` is the peer's own priority; ``priority`` on the same ref is the
# edge's (``_add_edge_annotation``), which overrides it in that parent's list. A
# session's ``cli_session_id`` names a sub-agent as its parent's records do
# (``agent-<id>``), so a client can match a child session to the call that ran it.
def _peer_ref(row: asyncpg.Record, peer_id: UUID) -> WebView:
    """Build a UI ref ``{id, kind, seq, title, status, peer_created, ...}``."""
    out: WebView = {
        "id": str(peer_id),
        "kind": _record_str(row, "peer_kind"),
        "seq": _record_int(row, "peer_seq"),
        "title": row["peer_title"] or "",
        "status": _record_str(row, "peer_status"),
        "peer_created": _isoformat(_record_datetime(row, "peer_created")),
    }
    if row["peer_judgement"] is not None:
        out["judgement"] = row["peer_judgement"]
    if row["peer_priority"] is not None:
        out["peer_priority"] = row["peer_priority"]
    if row["peer_cli_session_id"] is not None:
        out["cli_session_id"] = row["peer_cli_session_id"]
    return out


async def _grouped_edges(
    conn: Conn,
    target_id: UUID,
    *,
    direction: Literal["outbound", "inbound"],
    policy: AccessPolicy | None = None,
    principal: Principal | None = None,
) -> WebView:
    """Edges grouped by edge_kind for ``target_id`` in the given direction."""
    if direction == "outbound":
        where_col, join_col, peer_col = "e.from_id", "e.to_id", "to_id"
    else:
        where_col, join_col, peer_col = "e.to_id", "e.from_id", "from_id"
    params: list[object] = [target_id]
    predicate = inquiry_read_filter(
        "t.id",
        policy=policy,
        principal=principal,
        params=params,
    )
    rows = await conn.fetch(
        vetted_sql(
            "SELECT e.from_id, e.to_id, e.edge_kind, "
            "e.priority, e.note, e.valence, e.labels, ",
            _PEER_COLUMNS,
            " FROM edges e LEFT JOIN inquiries t ON t.id = ",
            join_col,
            " WHERE ",
            where_col,
            " = $1",
            "" if predicate == "TRUE" else f" AND ({predicate})",
        ),
        *params,
    )
    groups: dict[str, list[WebView]] = {}
    for row in rows:
        ref = _peer_ref(row, _record_uuid(row, peer_col))
        _add_edge_annotation(ref, row)
        groups.setdefault(_record_str(row, "edge_kind"), []).append(ref)
    out: WebView = {**groups}
    return out


def _add_edge_annotation(ref: WebView, row: asyncpg.Record) -> None:
    """Attach edge-local metadata to a peer ref."""
    if row["priority"] is not None:
        ref["priority"] = row["priority"]
    if row["note"]:
        ref["note"] = row["note"]
    if row["valence"] is not None:
        ref["valence"] = row["valence"]
    if row["labels"]:
        ref["labels"] = from_plain(row["labels"], list[str])


class _AppState(Protocol):
    store: Store
    engine: DatabaseEngine
    vector_search: VectorSearch | None


class _AppLike(Protocol):
    state: _AppState


def _state(request: Request) -> _AppState:
    """Return the dynamically populated FastAPI application state."""
    # Structural, not ``isinstance(app, FastAPI)``: web_test drives these
    # handlers with a duck-typed request a nominal check would reject.
    return cast(_AppLike, request.app).state


def _record_str(row: asyncpg.Record, key: str) -> str:
    """Read a required text column from an asyncpg record."""
    value = row[key]
    assert isinstance(value, str)
    return value


def _record_int(row: asyncpg.Record, key: str) -> int:
    """Read a required integer column from an asyncpg record."""
    value = row[key]
    assert isinstance(value, int)
    return value


def _record_datetime(row: asyncpg.Record, key: str) -> datetime:
    """Read a required timestamp column from an asyncpg record."""
    value = row[key]
    assert isinstance(value, datetime)
    return value


def _record_uuid(row: asyncpg.Record, key: str) -> UUID:
    """Read a required UUID column from an asyncpg record."""
    value = row[key]
    assert isinstance(value, UUID)
    return value


def _isoformat(value: object) -> str:
    """ISO-format a datetime; fall back to ``str()`` for non-datetimes."""
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _searched_by_default(request: Request, identity: AuthIdentity) -> FeedWhose:
    """Return whose sessions a search that names none reads: see the route."""
    assistant = get_assistant(request)
    if assistant is not None and identity.email.lower() == assistant.email.lower():
        return "everyone"
    return "mine"


async def _probe_frames(
    *,
    first_after_sec: float,
    every_sec: float,
    for_sec: float,
) -> AsyncGenerator[bytes]:
    """Frames from ``first_after_sec`` every ``every_sec``, then silence to ``for_sec``."""
    start = time.monotonic()
    due_sec = first_after_sec
    seq = 0
    while due_sec < for_sec:
        await asyncio.sleep(
            due_sec - (time.monotonic() - start),
        )  # house-ignore[sleep] -- Paces test frames as asked.
        yield f'data: {{"seq": {seq}, "t": {time.monotonic() - start:.3f}}}\n\n'.encode()
        if every_sec == 0:
            break
        seq += 1
        due_sec += every_sec
    await asyncio.sleep(
        for_sec - (time.monotonic() - start),
    )  # house-ignore[sleep] -- Paces test frames as asked.


# Apps ``attach`` has already mounted; weak, so a discarded test app is freed.
_ATTACHED: WeakSet[FastAPI] = WeakSet()


def _get(app: FastAPI, path: str, endpoint: Callable[..., Awaitable[object]]) -> None:
    """Mount a GET-only route that the OpenAPI schema leaves out."""
    app.get(path, include_in_schema=False)(endpoint)


def _app_files(app_dir: Path) -> StaticFiles:
    """Serve ``app_dir``; ``check_dir=False`` lets the server start before a build."""
    return StaticFiles(directory=app_dir, check_dir=False)


@asynccontextmanager
async def _heavy_read_slot(store: Store) -> AsyncGenerator[None]:
    """Acquire one slot from ``store.heavy_read_semaphore`` or fail fast with 503."""
    semaphore = store.heavy_read_semaphore
    try:
        await asyncio.wait_for(
            semaphore.acquire(),
            timeout=_HEAVY_READ_ACQUIRE_TIMEOUT_SEC,
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail="The server is busy. Try again in a moment.",
            headers={"Retry-After": "2"},
        ) from exc
    try:
        yield
    finally:
        semaphore.release()
