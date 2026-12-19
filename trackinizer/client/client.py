"""HTTP transport for the trackinizer server.

A thin wrapper over a persistent ``httpx2.Client`` that round-trips JSON
against the API. Pure transport: no profile loading, no argparse, no
connection-resolution chain. The CLI layer composes a profile and flags
into a constructor call; ``Client`` itself knows only ``base_url`` /
``author`` / ``api_key`` / ``timeout_sec``.

Every mutating (non-GET) request carries an ``Idempotency-Key`` header.
The server uses that UUID as the ``change_log.id`` of the change, so a
retry after a lost response collides on the primary key and the server
replays the original outcome instead of applying it twice. ``Client``
retries 5xx (500/502/503/504) and read-timeout failures with the *same*
UUID so the retry stays dedup-eligible; a stale pooled socket is handled
transparently by ``httpx2.HTTPTransport(retries=1)``. ``500`` is included
because the single-writer PGlite substrate can return a transient 500
under concurrent load, and the idempotency key makes the replay safe (a
write that already landed dedups on the primary key rather than applying
twice).

The key dedups the FIRST ``change_log`` row of a request. Single-change
mutations (the overwhelming majority) are therefore fully replay-safe. A
multi-change endpoint (e.g. ``/api/edges/batch``) emits one row per item but
carries a single key, so only its first item is dedup-eligible on a blind
replay; this is not a live hazard because that route catches per-item errors
and returns partial-success (HTTP 200) rather than 500-ing mid-batch, so a
retry is only triggered when nothing -- or everything -- has been applied.

Every other transport failure -- connect and write failures (``ConnectError`` /
``ConnectTimeout`` / ``WriteError`` / ``WriteTimeout``), a proxy or local
protocol error -- is wrapped in ``ClientError`` but *not* retried: a write may
already have reached the server, so a blind retry could duplicate the
operation. Either way the raw httpx2 exception never escapes the
``ClientError`` contract.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Literal,
    NamedTuple,
    Protocol,
    Self,
    cast,
    runtime_checkable,
)
from urllib.parse import quote, urlparse

import ipaddress
import json
import logging
import socket
import threading
import time
import uuid

from treekle import PlainTree
from treekle.absent import ABSENT, Absent

import httpx2

from trackinizer.client.errors import ClientError
from trackinizer.types.inquiries import Inquiry, Issue
from trackinizer.wire.refs import Ref, SeqRef, UuidRef
from trackinizer.wire.routes import (
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    inquiry_field_path,
)
from trackinizer.wire.seq_ranges import SeqRange, format_interval
from trackinizer.wire.wire_export import EXPORT_API_PATH, EXPORT_FILTER_PARAM
from trackinizer.wire.wire_process_keys import listed_route


logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from collections.abc import Collection, Generator, Iterator
    from types import TracebackType

    import pydantic

    from trackinizer.wire import (
        wire_capture,
        wire_code,
        wire_daemon,
        wire_exec,
        wire_host_job,
        wire_hosts,
        wire_job,
        wire_metrics,
        wire_metrics_query,
        wire_science_chat,
        wire_session_ir,
        wire_session_relay,
        wire_sessions,
        wire_terminals,
        wire_tools,
        wire_variables,
    )
    from trackinizer.wire.filters import Filter
    from trackinizer.wire.json_types import JSON
    from trackinizer.wire.wire_capture import CaptureImage
    from trackinizer.wire.wire_code import CodeSnapshot, CodeSnapshotHead
    from trackinizer.wire.wire_daemon import (
        Claim,
        EnrollResponse,
        HeartbeatResponse,
        JoinResponse,
    )
    from trackinizer.wire.wire_exec import ExecResult, ExecWait
    from trackinizer.wire.wire_host_job import (
        HostJobList,
        HostJobSubmit,
        HostJobView,
        JobReport,
        ReadReply,
        WorkOffer,
    )
    from trackinizer.wire.wire_hosts import Facts, Host, HostDetail, HostLogout, HostRun
    from trackinizer.wire.wire_job import (
        GrantStatus,
        GrantTicket,
        JobList,
        JobView,
        ReadGrantBody,
        SecretNames,
        StartBody,
        SubmitBody,
    )
    from trackinizer.wire.wire_metrics import LogMetricsResponse, MetricPoint
    from trackinizer.wire.wire_metrics_query import MetricMaskClause, MetricRankRow
    from trackinizer.wire.wire_session_ir import (
        AppendRecordsResponse,
        ManifestBody,
        PartBody,
        RecordBody,
    )
    from trackinizer.wire.wire_session_relay import (
        AgentProcess,
        NewInput,
        ProcessEnded,
        ProcessSpec,
        ServeSession,
        StopProcess,
        ViewerFrame,
    )
    from trackinizer.wire.wire_sessions import (
        SearchMode,
        SessionEnd,
        SessionEndResponse,
        SessionStart,
        SessionStartResponse,
    )
    from trackinizer.wire.wire_terminals import (
        HostsVersion,
        OpenTerminal,
        TerminalHosts,
        TerminalOpened,
        TerminalWait,
    )
    from trackinizer.wire.wire_tools import ToolOffer
    from trackinizer.wire.wire_variables import Variable
else:
    from wrapt import lazy_import

    # ``wire_sessions`` builds its pydantic models at import (~200ms), paid on
    # every ``trax`` cold start even though only a synced agent run opens a
    # session. Bind it as a lazy module proxy so the import fires on first
    # attribute access -- inside the session methods below, never on cold start.
    wire_sessions = lazy_import("trackinizer.wire.wire_sessions")
    # Same lazy-bind for the IR bodies: only ``append_records`` touches them,
    # so their pydantic-model build stays off the cold-start path.
    wire_session_ir = lazy_import("trackinizer.wire.wire_session_ir")
    # Same lazy-bind for the relay's bodies: only the process calls touch them.
    wire_session_relay = lazy_import("trackinizer.wire.wire_session_relay")
    # Same lazy-bind for ``wire_metrics``: only ``log_metrics`` / ``read_metrics``
    # touch it, so its pydantic-model build stays off the cold-start path.
    wire_metrics = lazy_import("trackinizer.wire.wire_metrics")
    wire_metrics_query = lazy_import("trackinizer.wire.wire_metrics_query")
    # Same lazy-bind for ``wire_hosts``: only the host methods touch it.
    wire_hosts = lazy_import("trackinizer.wire.wire_hosts")
    wire_daemon = lazy_import("trackinizer.wire.wire_daemon")
    wire_terminals = lazy_import("trackinizer.wire.wire_terminals")
    # Same lazy-bind for ``wire_exec``: only the exec methods touch it.
    wire_exec = lazy_import("trackinizer.wire.wire_exec")
    wire_tools = lazy_import("trackinizer.wire.wire_tools")
    # Same lazy-bind for ``wire_variables``: only the variable methods touch it.
    wire_variables = lazy_import("trackinizer.wire.wire_variables")
    # Same lazy-bind for ``wire_capture``: only ``capture_canvas`` touches it.
    wire_capture = lazy_import("trackinizer.wire.wire_capture")
    # Same lazy-bind for ``wire_science_chat``: only ``share_chat`` touches it.
    wire_science_chat = lazy_import("trackinizer.wire.wire_science_chat")
    # Same lazy-bind for ``wire_code``: only the code-store methods touch it.
    wire_code = lazy_import("trackinizer.wire.wire_code")
    # Same lazy-bind for ``wire_job``: only the ``job_*`` methods touch it.
    wire_job = lazy_import("trackinizer.wire.wire_job")
    wire_host_job = lazy_import("trackinizer.wire.wire_host_job")
    pydantic = lazy_import("pydantic")


def server_url(raw: str, source: str) -> str:
    """Return a normalized HTTP(S) URL, or raise ``ClientError``.

    Only scheme, host, port, and an optional path are allowed; a URL with
    embedded credentials, a query, or a fragment is rejected, as is a
    missing host or a malformed / out-of-range port. Bearer credentials
    belong in the ``api_key`` field, not the URL.

    Args:
      raw: The URL string to normalize (trailing slash removed).
      source: The location name for error messages.

    Returns:
      url: Normalized URL with scheme, host, and optional path.

    """
    url = raw.rstrip("/")
    try:
        parsed = urlparse(url)
    except ValueError as error:
        raise ClientError(f"{source} has invalid URL") from error
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ClientError(f"{source} has invalid URL {raw!r}")
    user = parsed.username or ""
    password = parsed.password or ""
    if user or password:
        raise ClientError(
            f"{source} URL must not embed credentials; use api_key instead",
        )
    if parsed.query or parsed.fragment:
        raise ClientError(f"{source} URL must not contain query or fragment")
    host = parsed.hostname
    if host is None:
        raise ClientError(f"{source} has invalid URL {raw!r}: missing host")
    # ``parsed.port`` raises ``ValueError`` for a non-numeric or out-of-range
    # port (urllib only validates it on access), so a malformed port would
    # otherwise escape the ClientError contract here rather than failing later.
    try:
        _ = parsed.port
    except ValueError as err:
        raise ClientError(f"{source} has invalid URL {raw!r}: {err}") from err
    # Every client URL passes here, so this one check keeps each key, cookie and
    # command off a plain-http hop. The edge's 301 to https comes too late: the first
    # request has crossed in clear, with its key, before the redirect answers.
    if parsed.scheme == "http" and not _on_this_computer(host):
        raise ClientError(
            f"{source} {raw!r} is plain http; a key or command sent over it can be "
            "read or rewritten on the way. Use https.",
        )
    return url


class EdgeWrite(NamedTuple):
    """Outcome of an edge upsert.

    ``created`` is ``True`` for a brand-new edge; ``changed`` is ``True`` when
    the server emitted a change (a create, or an annotation applied to an
    existing edge). A no-op (existing edge, nothing to set) is
    ``EdgeWrite(created=False, changed=False)``.
    """

    created: bool

    changed: bool


class ArtifactRevision(NamedTuple):
    """One published revision of an Artifact's content."""

    artifact_id: uuid.UUID

    revision: int


class Client:
    """Thin HTTP client over the trackinizer server."""

    def __init__(
        self,
        base_url: str,
        *,
        author: str = "",
        api_key: str = "",
        timeout_sec: float = 30.0,
        transport: httpx2.BaseTransport | None = None,
        routes: Collection[tuple[str, str]] | None = None,
    ) -> None:
        """Open a client for the server at ``base_url``.

        Args:
          base_url: The server's URL.
          author: The audit actor writes name when they name none.
          api_key: The bearer key; ``""`` sends none.
          timeout_sec: The per-read budget of one request.
          transport: The HTTP transport; ``None`` for a pooled one that retries a
            failed connect once.
          routes: The only ``(method, template)`` routes this client may call
            (``wire_process_keys.listed_route``); any other request raises
            ``ClientError`` before it is sent. ``None`` calls any route.

        """
        self.base_url = server_url(base_url, "base_url")
        self.author = author
        self.api_key = api_key
        self.timeout_sec = timeout_sec
        self._routes = routes
        self._client_id = uuid.uuid4().hex[:12]
        self._created_at = time.monotonic()
        self._request_count = 0
        self._request_count_lock = threading.Lock()
        self._pending_reads: dict[tuple[int, str], uuid.UUID] = {}
        headers: dict[str, str] = {"Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        limits = httpx2.Limits(
            max_connections=8,
            max_keepalive_connections=8,
            keepalive_expiry=90.0,
        )
        # ``timeout_sec`` is the per-read budget, not total wall-clock;
        # with retries a single call can wait up to ~3x that. The other
        # phases are split out: a short connect window covers DNS+TLS+TCP,
        # write is short because bodies are tiny, and pool guards against
        # connection-pool starvation.
        self._http: httpx2.Client = httpx2.Client(
            base_url=self.base_url,
            timeout=httpx2.Timeout(connect=5.0, read=timeout_sec, write=10.0, pool=5.0),
            # Idle-socket lifetime in the pool. Kept below the smallest upstream
            # idle timeout in the path (Cloudflare's ~100s, Caddy's 2m) so the
            # client is the one that decides when to evict.
            transport=(
                httpx2.HTTPTransport(retries=1, limits=limits)
                if transport is None
                else transport
            ),
            headers=headers,
        )

    def close(self) -> None:
        """Release held resources."""
        self._http.close()

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Exit the context manager, closing the connection."""
        self.close()

    def get(
        self,
        path: str,
        *,
        params: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> PlainTree:
        """Send a GET request; ``timeout`` replaces the read timeout for it."""
        return self._request("GET", path, params=params, timeout=timeout)

    def post(
        self,
        path: str,
        *,
        body: object = None,
        timeout: float | None = None,
        retry_attempts: int = 3,
    ) -> PlainTree:
        """Send a POST request with optional per-request timeout and retry count.

        Args:
          path: The endpoint path.
          body: The JSON body to send.
          timeout: The timeout for each network phase, or ``None`` for the client default.
          retry_attempts: Total attempts, including the first request.

        Returns:
          answer: The decoded JSON response.

        """
        return self._request(
            "POST",
            path,
            body=body,
            timeout=timeout,
            retry_attempts=retry_attempts,
        )

    def put(self, path: str, *, body: object = None) -> PlainTree:
        """Send a PUT request."""
        return self._request("PUT", path, body=body)

    def patch(self, path: str, *, body: object = None) -> PlainTree:
        """Send a PATCH request."""
        return self._request("PATCH", path, body=body)

    def delete(self, path: str, *, body: object = None) -> PlainTree:
        """Send a DELETE request."""
        return self._request("DELETE", path, body=body)

    # -- Reference resolution.

    def resolve_id(self, ref: Ref) -> tuple[Inquiry.InquiryKind, uuid.UUID]:
        """Resolve a ref to ``(kind, uuid)``.

        Args:
          ref: SeqRef or UuidRef to resolve via server lookup.

        Returns:
          result: (kind, uuid) pair identifying the inquiry row.

        """
        if isinstance(ref, SeqRef):
            where = f"/api/inquiries/{ref.kind}/{ref.seq}"
            view = self.get(where)
            if view is None:
                raise ClientError(f"{ref} not found")
            return ref.kind, _require_uuid(_require_field(view, "id", where), where)
        # UuidRef: one lookup for the kind. If the user gave an
        # ``expected_kind``, guard against a typo where it doesn't match.
        where = f"/api/web/lookup/{ref.uuid}"
        kind = cast(Inquiry.InquiryKind, _require_field(self.get(where), "kind", where))
        if ref.expected_kind is not None and ref.expected_kind != kind:
            raise ClientError(
                f"ref {ref.expected_kind} {ref.uuid} resolves to a {kind} row",
            )
        return kind, ref.uuid

    def resolve_ids(
        self,
        refs: Sequence[Ref],
    ) -> list[tuple[Inquiry.InquiryKind, uuid.UUID]]:
        """Resolve many refs in one go.

        UUID refs resolve in a single lookup round-trip; SeqRefs still go
        one-by-one (rare in bulk). Output order matches input order, so a
        caller can zip with the original list.

        Args:
          refs: Sequence of SeqRef and/or UuidRef to batch-resolve.

        Returns:
          out: (kind, uuid) pairs in the same order as input refs.

        """
        uuid_indices = [i for i, r in enumerate(refs) if isinstance(r, UuidRef)]
        uuid_kinds: dict[str, str]
        if uuid_indices:
            uuid_refs = [cast(UuidRef, refs[i]) for i in uuid_indices]
            response = self.post(
                "/api/inquiries/lookup",
                body=[str(r.uuid) for r in uuid_refs],
            )
            # The route returns ``{"found": {id: kind}, "missing": [id]}``;
            # ``resolve_ids`` raises on any missing ref below, so it reads
            # only the found mapping here.
            where = "/api/inquiries/lookup"
            uuid_kinds = cast(
                dict[str, str],
                _require_mapping(_require_field(response, "found", where), where),
            )
        else:
            uuid_kinds = {}
        out: list[tuple[Inquiry.InquiryKind, uuid.UUID]] = []
        for ref in refs:
            if isinstance(ref, SeqRef):
                out.append(self.resolve_id(ref))
                continue
            kind_str = uuid_kinds.get(str(ref.uuid))
            if kind_str is None:
                raise ClientError(f"{ref} not found")
            kind = cast(Inquiry.InquiryKind, kind_str)
            if ref.expected_kind is not None and ref.expected_kind != kind:
                raise ClientError(
                    f"ref {ref.expected_kind} {ref.uuid} resolves to a {kind} row",
                )
            out.append((kind, ref.uuid))
        return out

    # -- Reads.

    def list_kind(
        self,
        kind: Inquiry.InquiryKind,
        *,
        status: Inquiry.Status | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        offset: int = 0,
        seq_ranges: Sequence[SeqRange] = (),
        filters: Sequence[Filter] = (),
        fields: Sequence[str] | None = None,
    ) -> list[dict[str, PlainTree]]:
        """Fetch one page of inquiries of a given kind.

        Args:
          kind: InquiryKind to list.
          status: Optional status filter; None includes all statuses.
          limit: Max rows per page (capped at MAX_LIST_LIMIT by server).
          offset: Rows to skip (not stable during concurrent writes).
          seq_ranges: Sequence intervals to include (disjoint union).
          filters: Field predicates applied before LIMIT on the server.
          fields: Row keys to send; None sends every key.

        Returns:
          result: Page of matching inquiry rows as dicts.

        """
        # Each filter rides as its own ``filter=<json>`` query param, so
        # values containing separators round-trip without escaping. The
        # server applies them before LIMIT to keep the result set honest.
        # ``seq_range`` repeats the same way: one ``a..b`` interval per
        # param, their union selecting rows across disjoint seq windows.
        return [
            dict(_require_mapping(row, "/api/inquiries"))
            for row in _require_list(
                self.get(
                    "/api/inquiries",
                    params={
                        "kind": kind,
                        "status": status,
                        "limit": limit,
                        "offset": offset,
                        "seq_range": [format_interval(r) for r in seq_ranges],
                        "filter": [
                            json.dumps(
                                {
                                    "field": filt.field,
                                    "op": filt.op,
                                    "value": filt.value,
                                },
                                separators=(",", ":"),
                            )
                            for filt in filters
                        ],
                        "fields": None if fields is None else list(fields),
                    },
                ),
                "/api/inquiries",
            )
        ]

    def list_kind_all(
        self,
        kind: Inquiry.InquiryKind,
        *,
        status: Inquiry.Status | None = None,
        seq_ranges: Sequence[SeqRange] = (),
        filters: Sequence[Filter] = (),
    ) -> list[dict[str, PlainTree]]:
        """Fetch EVERY matching row, paging past the server's per-request cap.

        ``list_kind`` is bounded by ``MAX_LIST_LIMIT`` (the route rejects a
        larger ``limit`` with 400). Whole-collection views (``graph``,
        ``board``, ``blocked``) want the complete set, so this pages by
        ``offset`` in ``MAX_LIST_LIMIT`` chunks until a short (or empty) page,
        concatenating results. A page exactly filling the cap is not assumed to
        be the last -- only a page *under* the cap proves the end -- so a
        collection that is a clean multiple of the cap still terminates (the
        next page comes back empty).

        Pagination is OFFSET-based, which is stable for this project's usage
        (a single operator's snapshot read of an O(hundreds)-row collection).
        It is NOT robust to a concurrent insert landing between two page
        fetches: the server orders by ``created DESC, id DESC``, so a row
        inserted mid-walk shifts the window and ``OFFSET`` can skip or
        re-read the boundary row. A seq cursor cannot fix this without the
        list route also sorting by ``seq`` (it sorts by ``created``); that
        route change is not worth it for a dormant, self-healing-on-refresh
        edge in whole-collection display views. Revisit if collections ever
        exceed the cap under concurrent writes.

        Args:
          kind: InquiryKind to list exhaustively.
          status: Optional status filter.
          seq_ranges: Sequence intervals to include.
          filters: Field predicates.

        Returns:
          rows: All matching inquiry rows as dicts, concatenated from pages.

        """
        rows: list[dict[str, PlainTree]] = []
        offset = 0
        while True:
            page = self.list_kind(
                kind,
                status=status,
                limit=MAX_LIST_LIMIT,
                offset=offset,
                seq_ranges=seq_ranges,
                filters=filters,
            )
            rows.extend(page)
            if len(page) < MAX_LIST_LIMIT:
                return rows
            offset += MAX_LIST_LIMIT

    def get_inquiry(
        self,
        ref: Ref,
    ) -> tuple[Inquiry.InquiryKind, uuid.UUID, dict[str, PlainTree]]:
        """Resolve and fetch the SPA detail view (self + edges + changes).

        Args:
          ref: Ref.

        Returns:
          result: The tuple[Inquiry.InquiryKind, uuid.UUID, dict[str, PlainTree]].

        """
        kind, target_id = self.resolve_id(ref)
        where = f"/api/web/get/{target_id}"
        return kind, target_id, dict(_require_mapping(self.get(where), where))

    def next_issue(self) -> dict[str, PlainTree] | None:
        """Next issue.

        Returns:
          result: The dict[str, PlainTree] | None.

        """
        where = "/api/inquiries/next_issue"
        payload = self.get(where)
        if payload is None:
            return None
        return dict(_require_mapping(payload, where))

    def claim_next_issue(
        self,
        *,
        owner: Inquiry.Actor,
        actor: Inquiry.Actor | None = None,
        reason: str = "",
    ) -> dict[str, PlainTree] | None:
        """Atomically claim the next available Issue for ``owner``.

        ONE request, deliberately -- never :meth:`next_issue` followed by an
        owner write. The server selects and claims in a single statement, so
        concurrent callers receive different issues instead of all receiving
        the first one and silently overwriting each other's claim.

        ``None`` means nothing is claimable right now, not that all work is
        finished: an eligible issue may simply be locked by another in-flight
        claim, and a later call may succeed.

        The ``Idempotency-Key`` on this POST is reused across transport
        retries, so a retry whose first attempt already committed replays that
        same issue instead of consuming a second one.

        Args:
          owner: Identity to record as the Issue's new owner.
          actor: Audit actor; ``None`` defaults to the authenticated principal.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The claimed Issue's fields, or None if nothing was available.

        """
        where = "/api/inquiries/next_issue"
        body: dict[str, object] = {"owner": owner}
        if actor is not None:
            body["actor"] = actor
        if reason:
            body["reason"] = reason
        payload = self.post(where, body=body)
        if payload is None:
            return None
        return dict(_require_mapping(payload, where))

    def version(self) -> str:
        """Return the server's build SHA, for stale-deploy detection.

        The literal ``"unknown"`` only when the *server* reports it (it could
        not resolve its own build); a transport error (including 404 against a
        server too old to expose the route) propagates, which is itself the
        staleness signal. A response missing the ``sha`` key is a contract
        violation, not a build the server declined to name, so it raises rather
        than masquerading as the server's own ``"unknown"``.

        Returns:
          result: Build SHA from server or literal "unknown" if unresolved.

        """
        payload = self.get("/api/version")
        if not isinstance(payload, dict) or "sha" not in payload:
            raise ClientError(f"/api/version returned a malformed payload: {payload!r}")
        return str(payload["sha"])

    def export(self, *, selector: Sequence[Filter] = ()) -> Iterator[str]:
        """Stream the logical export (``wire.wire_export``), one line at a time.

        Lines are yielded as they arrive, so a large graph is never held
        whole. Not retried, unlike :meth:`_request`: a failure part-way would
        restart the stream and hand the caller its first lines twice.

        Args:
          selector: Filter clauses narrowing the export to a subgraph, ANDed.
            Empty exports the whole graph.

        Yields:
          line: One JSON object, without its trailing newline.

        """
        yield from self._stream_lines(
            EXPORT_API_PATH,
            params={
                EXPORT_FILTER_PARAM: [
                    json.dumps(
                        {"field": filt.field, "op": filt.op, "value": filt.value},
                        separators=(",", ":"),
                    )
                    for filt in selector
                ],
            },
        )

    def download_session(self, session_id: uuid.UUID) -> Iterator[str]:
        """Stream one session's every record as one file, one line at a time.

        Args:
          session_id: The AgentSession to download.

        Yields:
          line: The file's header, then one record per line, each without its
            trailing newline.

        """
        yield from self._stream_lines(wire_session_ir.session_download_path(session_id))

    # Not retried, unlike :meth:`_request`: a failure part-way would restart the
    # stream and hand the caller its first lines twice.
    def _stream_lines(
        self,
        path: str,
        *,
        params: Mapping[str, list[str]] | None = None,
    ) -> Iterator[str]:
        """Yield each non-empty line ``GET path`` answers, as it arrives."""
        self._check_route("GET", path)
        try:
            with self._http.stream(
                "GET",  # pragma: no mutate[case-insensitive] -- Methods are uppercased.
                path,
                params=params,
            ) as response:
                if response.status_code >= 400:
                    _ = response.read()
                    raise ClientError(
                        f"GET {path} -> {response.status_code}: "
                        f"{_truncate(response.text)}",
                        status_code=response.status_code,
                    )
                yield from (line for line in _lines(response) if line)
        except httpx2.TransportError as err:
            raise ClientError(f"GET {path} failed: {err}") from err

    def wait_until_ready(
        self,
        *,
        timeout_sec: float = 30.0,
        probe_interval_sec: float = 0.25,
        alive: Callable[[], bool] | None = None,
    ) -> None:
        """Block until the server answers HTTP; raise on timeout or death.

        Boot-time readiness probing for callers that just started a server
        (tests, demos, ephemeral harnesses): retries the unauthenticated,
        store-free ``/api/version`` route until the server answers. Readiness
        is any NON-5xx response, not a well-formed version payload: a stripped
        test app without the route answers 404 and is up, while a 502/503 is
        what a proxy answers for a dead backend, so 5xx keeps probing.
        uvicorn accepts no connection until its lifespan (bootstrap) finishes,
        so a response also proves the store is up.

        Args:
          timeout_sec: Give up and re-raise the last failure after this long.
          probe_interval_sec: Pause between probes.
          alive: Optional liveness oracle for the just-spawned server (e.g.
            ``lambda: proc.poll() is None`` or ``thread.is_alive``). When it
            turns false the wait raises immediately instead of grinding out
            the full timeout against a server that can never come up.

        Raises:
          ClientError: The server did not answer within ``timeout_sec``, or
            ``alive`` reported the server dead; chained to the final probe's
            failure.

        """
        deadline = time.monotonic() + timeout_sec
        while True:
            try:
                self.version()
            except ClientError as err:
                if err.status_code is not None and err.status_code < 500:
                    return
                if alive is not None and not alive():
                    raise ClientError(
                        "server process died before becoming ready",
                    ) from err
                if time.monotonic() >= deadline:
                    raise
                time.sleep(probe_interval_sec)
            else:
                return

    def recent_changes(self, *, limit: int = 50) -> list[dict[str, PlainTree]]:
        """Fetch the most recent change rows, newest first.

        Args:
          limit: Maximum number of rows to return.

        Returns:
          rows: Change rows as dicts, each a flattened old/new snapshot.

        """
        return [
            dict(_require_mapping(row, "/api/web/recent_changes"))
            for row in _require_list(
                self.get("/api/web/recent_changes", params={"limit": limit}),
                "/api/web/recent_changes",
            )
        ]

    def search_sessions(
        self,
        query: str | uuid.UUID,
        *,
        spawned: str = "",
        mode: SearchMode = "fused",
        limit: int = 20,
    ) -> dict[str, PlainTree]:
        """Search captured sessions: embeddings + full text, RRF-merged.

        Args:
          query: The search query text. Or a session: the records of other
            sessions nearest what it last said, by the vector arm alone.
          spawned: The CLI session id of a session the ``query`` session spawned,
            at any depth, to search near in its place.
          mode: ``fused`` runs both arms; ``keyword`` or ``vector`` one alone.
            The server degrades to keyword hits when its vector arm is absent or
            its model not loaded.
          limit: Maximum merged hits.

        Returns:
          body: ``{"hits": [...], "semantic": bool, "degraded": bool}`` -- each
            hit carries its ``session_id``/``part``/``idx`` position, title,
            score, source, and snippet.

        """
        where = "/api/web/search_sessions"
        return dict(
            _require_mapping(
                self.get(
                    where,
                    params={
                        **(
                            {"q": query}
                            if isinstance(query, str)
                            else {"near": str(query)}
                        ),
                        "spawned": spawned,
                        "mode": mode,
                        "limit": limit,
                    },
                ),
                where,
            ),
        )

    def search_inquiries(
        self,
        query: str,
        *,
        mode: SearchMode = "fused",
        kind: str | None = None,
        limit: int = 20,
    ) -> dict[str, PlainTree]:
        """Search inquiry texts and edge notes: embeddings + full text, RRF-merged.

        Args:
          query: The search query text.
          mode: ``fused`` runs both arms; ``keyword`` or ``vector`` one alone.
          kind: The one inquiry kind to search; ``None`` searches every kind.
          limit: Maximum merged hits.

        Returns:
          body: ``{"hits": [...], "semantic": bool, "degraded": bool}`` -- each
            hit carries its ``inquiry_id``, ``kind``, ``seq``, ``title``, ``field``
            (``text`` or a note's ``edge:<edge_kind>:<to_id>``), score, source and
            snippet.

        """
        where = "/api/web/search_inquiries"
        return dict(
            _require_mapping(
                self.get(
                    where,
                    params={
                        "q": query,
                        "mode": mode,
                        **({} if kind is None else {"kind": kind}),
                        "limit": limit,
                    },
                ),
                where,
            ),
        )

    def inquiry_cost(
        self,
        target_id: uuid.UUID,
        *,
        deep: bool = False,
    ) -> dict[str, float]:
        """Fetch cost breakdown by field name; optionally include related rows.

        Args:
          target_id: Inquiry ID to cost.
          deep: Include costs from linked inquiries (edges).

        Returns:
          result: Field name to cost (USD) mapping.

        """
        where = f"/api/inquiries/{target_id}/cost"
        return cast(
            dict[str, float],
            _require_mapping(
                self.get(where, params={"deep": "true"} if deep else None),
                where,
            ),
        )

    def derived_confidence(self, target_id: uuid.UUID) -> float:
        """Fetch the derived confidence of a Belief/Experiment.

        Computed by the server from currently-true ``proves`` citations; never
        the row's own stored value.

        Args:
          target_id: Belief or Experiment ID to score.

        Returns:
          confidence: Derived confidence in ``(0, 1)``; 0.5 is neutral.

        """
        where = f"/api/inquiries/{target_id}/confidence"
        body = _require_mapping(self.get(where), where)
        return cast(float, body["confidence"])

    def derived_authority(self, target_id: uuid.UUID) -> dict[str, float]:
        """Fetch a row's derived load-bearing (PageRank) authority scores.

        Computed by the periodic authority sweep. Only relations that reach the
        row carry a score, so an uncited row returns an empty mapping.

        Args:
          target_id: Inquiry ID to read authority for.

        Returns:
          authority: ``column -> score`` for every relation that reaches the row.

        """
        where = f"/api/inquiries/{target_id}/authority"
        return cast(dict[str, float], _require_mapping(self.get(where), where))

    # -- Writes.

    def submit(
        self,
        kind: Inquiry.InquiryKind,
        body: Mapping[str, object],
    ) -> uuid.UUID:
        """Submit a new inquiry of ``kind`` and return its server id.

        Mints one ``idempotency_key`` per call so a network-timed-out
        retry replays safely; a caller-supplied key wins. The new
        inquiry's ``id`` is server-minted and read from the response.

        Args:
          kind: InquiryKind to create.
          body: Inquiry fields as dict (idempotency_key auto-minted if absent).

        Returns:
          result: Server-minted UUID of the new inquiry.

        """
        payload = dict(body)
        existing = payload.get("idempotency_key")
        if existing is None:
            payload["idempotency_key"] = str(uuid.uuid4())
        where = f"/api/inquiries/{kind.lower()}"
        response = self._request("POST", where, body=payload)
        return _require_uuid(_require_field(response, "id", where), where)

    def submit_batch(
        self,
        items: Sequence[tuple[Inquiry.InquiryKind, Mapping[str, object]]],
        *,
        edges: Sequence[Mapping[str, object]] = (),
        actor: Inquiry.Actor | None = None,
    ) -> list[uuid.UUID]:
        """Create many inquiries and their edges in one atomic request.

        All items and edges commit together or not at all. Each item is
        ``(kind, body)``; a missing ``idempotency_key`` is minted per item
        so a timed-out retry replays without duplicating rows. Edges name
        endpoints by item index (see ``BatchEdge``). Returns server-minted
        ids in item order.

        Args:
          items: (kind, body) tuples; idempotency_key auto-minted if missing.
          edges: Edge definitions referencing item indices by name.
          actor: Audit actor for items that do not name their own. Omit to
            let the server default to the authenticated principal's email.
          chat: The science chat the assistant files every item from, which it is
            then read as; None for none.

        Returns:
          result: Server-minted UUIDs in item order.

        """
        item_bodies: list[Mapping[str, object]] = []
        for index, (kind, body) in enumerate(items):
            payload = dict(body)
            # The tuple kind is authoritative. A body that also carries a
            # *conflicting* kind is a caller mistake -- silently overwriting it
            # would create the wrong inquiry kind -- so reject it rather than
            # paper over the disagreement.
            body_kind = payload.get("kind")
            if body_kind is not None and body_kind != kind:
                raise ClientError(
                    f"submit_batch item {index}: body kind {body_kind!r} "
                    f"conflicts with tuple kind {kind!r}",
                )
            payload["kind"] = kind
            if payload.get("idempotency_key") is None:
                payload["idempotency_key"] = str(uuid.uuid4())
            item_bodies.append(payload)
        where = "/api/inquiries/batch"
        batch_body: dict[str, object] = {"items": item_bodies, "edges": list(edges)}
        if actor is not None:
            batch_body["actor"] = actor
        response = self._request("POST", where, body=batch_body)
        return [
            _require_uuid(rid, where)
            for rid in _require_list(_require_field(response, "ids", where), where)
        ]

    def edit(
        self,
        target_id: uuid.UUID,
        field: str,
        value: object,
        *,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> None:
        """Overwrite ``field`` with ``value`` (a blind PUT).

        Args:
          target_id: Target id.
          field: Field.
          value: Value.
          actor: Actor.
          reason: Reason.

        """
        body: dict[str, object] = {"value": value, "actor": actor}
        if reason:
            body["reason"] = reason
        self.put(_field_path(target_id, field), body=body)

    def add_cost(
        self,
        target_id: uuid.UUID,
        field: str,
        value: float,
        *,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> None:
        """Add a signed cost delta to a ``marginal_cost`` axis.

        ``field`` is ``marginal_cost_agent_usd`` or
        ``marginal_cost_resource_usd``. A negative ``value`` is sent as
        ``op=sub`` so the wire keeps its non-negative ``value`` convention.

        Args:
          target_id: Inquiry ID to charge.
          field: Cost field name (marginal_cost_agent_usd or similar).
          value: Cost delta in USD (negative charged as subtract).
          actor: Change actor for audit log.
          reason: Optional audit note.

        """
        op = "add" if value >= 0 else "sub"
        body: dict[str, object] = {"op": op, "value": abs(value), "actor": actor}
        if reason:
            body["reason"] = reason
        self.patch(_field_path(target_id, field), body=body)

    def add_edge(
        self,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_kind: str,
        *,
        actor: Inquiry.Actor,
        priority: int | None = None,
        note: str = "",
        valence: float | None = None,
        labels: Sequence[str] | None = (),
        reason: str = "",
    ) -> EdgeWrite:
        """Add an edge, upserting its annotations -- never an error on repeat.

        Edge creation is an upsert (symmetric with ``label add`` and every
        other set): a new edge is created, and a re-create on an existing edge
        applies any supplied annotations (``priority`` / ``note`` /
        ``valence`` / ``labels``) to it. A bare re-create is a pure no-op.
        ``reason`` is the audit note recorded on ``change_log.reason``.

        ``labels`` distinguishes three intents: ``()`` (the default) leaves the
        stored labels untouched; a non-empty list replaces them; ``None`` CLEARS
        them to empty. The upsert route collapses an empty list to "unset" (the
        store cannot clear through it), so the clear is threaded through the
        per-field labels route after the upsert, the one path that writes NULL
        (TRAX-CLI-004).

        Returns an :class:`EdgeWrite` distinguishing a fresh create
        (``created=True``) from an annotation applied to an existing edge
        (``created=False, changed=True``) from a no-op (both ``False``).

        Args:
          from_id: Source inquiry ID.
          to_id: Target inquiry ID.
          edge_kind: Relationship type name.
          actor: Change actor for audit log.
          priority: Optional numeric ordering or importance.
          note: Optional annotation text.
          valence: Optional credibility or weight [-1, 1].
          labels: Tags; () = unchanged, list = replace, None = clear.
          reason: Optional audit note.

        Returns:
          write: Outcome flags (created, changed) indicating the mutation.

        """
        body: dict[str, object] = {"actor": actor}
        if priority is not None:
            body["priority"] = priority
        if note:
            body["note"] = note
        if valence is not None:
            body["valence"] = valence
        if labels is not None and labels:
            body["labels"] = list(labels)
        if reason:
            body["reason"] = reason
        response = cast(
            Mapping[str, object],
            self.post(f"/api/edges/{from_id}/{edge_kind}/{to_id}", body=body),
        )
        # The route returns ``{change_id, created}``: ``change_id`` is a UUID
        # when a change was emitted (``None`` for a no-op); ``created`` is the
        # brand-new-edge flag.
        write = EdgeWrite(
            created=bool(response.get("created")),
            changed=response.get("change_id") is not None,
        )
        if labels is None:
            # An explicit clear-to-empty: the upsert above could not carry it,
            # so issue the labels write that the store maps to NULL. The edge
            # now exists (just upserted), so this annotates rather than 409s.
            self.annotate_edge(from_id, to_id, edge_kind, actor=actor, labels=[])
            return EdgeWrite(created=write.created, changed=True)
        return write

    def annotate_edge(
        self,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_kind: str,
        *,
        actor: Inquiry.Actor,
        priority: int | Absent | None = ABSENT,
        note: str | Absent | None = ABSENT,
        valence: float | Absent | None = ABSENT,
        labels: Sequence[str] | Absent | None = ABSENT,
    ) -> None:
        """Set edge annotation fields, one PUT per field actually sent.

        The API has one route per annotation field. This sends a PUT for
        each field the caller passed and leaves omitted (:data:`ABSENT`)
        fields untouched.

        Best-effort, not atomic (I3): the PUTs fan out in the fixed order
        ``priority, note, valence, labels``, so a mid-sequence failure
        leaves the fields before it applied and the rest unset, then raises.
        This path is reached only when re-annotating an edge that already
        exists (a brand-new edge carries its metadata atomically through
        ``add_edge``'s create). The server exposes no composite edge-update
        route to make the multi-field case transactional; callers needing
        all-or-nothing must retry. The fixed field order keeps the partial
        state deterministic.

        Retries are NOT audit-idempotent: each PUT mints a fresh
        ``Idempotency-Key`` (one per field, per call), so re-invoking this
        method after a partial failure re-applies the fields that already
        landed and writes a *duplicate* ``change_log`` audit row for each. The
        end state is correct (a PUT is a blind overwrite), but the audit log
        gains redundant entries. Stable per-(edge, field) keys would dedup
        them, but the value-overwrite semantics make the duplicates harmless,
        so this is documented rather than engineered around.

        Args:
          from_id: Source inquiry ID.
          to_id: Target inquiry ID.
          edge_kind: Relationship type name.
          actor: Change actor for audit log.
          priority: Numeric ordering/importance (omit to leave unchanged).
          note: Annotation text (omit to leave unchanged).
          valence: Credibility or weight (omit to leave unchanged).
          labels: Tag list (omit to leave unchanged).

        """
        base = f"/api/edges/{from_id}/{edge_kind}/{to_id}"
        for annotation, value in (
            ("priority", priority),
            ("note", note),
            ("valence", valence),
            ("labels", labels),
        ):
            if isinstance(value, Absent):
                continue
            sent = list(value) if isinstance(value, (list, tuple)) else value
            self.put(f"{base}/{annotation}", body={"value": sent, "actor": actor})

    def remove_edge(
        self,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        edge_kind: str,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Remove edge."""
        self.delete(f"/api/edges/{from_id}/{edge_kind}/{to_id}", body={"actor": actor})

    def add_subscriber(
        self,
        target_id: uuid.UUID,
        subscriber: Inquiry.Actor,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Add one subscriber, atomically and idempotently.

        ``subscriber`` may differ from ``actor``, which is the provenance
        recorded for the change.

        Args:
          target_id: Inquiry ID to subscribe to.
          subscriber: Actor to add as subscriber (may differ from actor).
          actor: Change actor for audit log.

        """
        self._patch_field(target_id, "subscribers", "add", subscriber, actor=actor)

    def remove_subscriber(
        self,
        target_id: uuid.UUID,
        subscriber: Inquiry.Actor,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Remove one subscriber, atomically and idempotently.

        Args:
          target_id: Target id.
          subscriber: Subscriber.
          actor: Actor.

        """
        self._patch_field(target_id, "subscribers", "sub", subscriber, actor=actor)

    def add_label(
        self,
        target_id: uuid.UUID,
        label: str,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Add one label, race-free.

        Args:
          target_id: Target id.
          label: Label.
          actor: Actor.

        """
        self._patch_field(target_id, "labels", "add", label, actor=actor)

    def remove_label(
        self,
        target_id: uuid.UUID,
        label: str,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Remove one label, race-free.

        Args:
          target_id: Target id.
          label: Label.
          actor: Actor.

        """
        self._patch_field(target_id, "labels", "sub", label, actor=actor)

    def add_issue_kind(
        self,
        target_id: uuid.UUID,
        issue_kind: Issue.Kind,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Add issue kind."""
        self._patch_field(target_id, "issue_kind", "add", issue_kind, actor=actor)

    def remove_issue_kind(
        self,
        target_id: uuid.UUID,
        issue_kind: Issue.Kind,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Remove issue kind."""
        self._patch_field(target_id, "issue_kind", "sub", issue_kind, actor=actor)

    def add_codechange(
        self,
        target_id: uuid.UUID,
        codechange_id: uuid.UUID,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Link one CodeChange to a node, race-free.

        Args:
          target_id: Node receiving the link.
          codechange_id: CodeChange to link.
          actor: Actor recorded on the event.

        """
        self._patch_field(
            target_id,
            "codechanges",
            "add",
            str(codechange_id),
            actor=actor,
        )

    def remove_codechange(
        self,
        target_id: uuid.UUID,
        codechange_id: uuid.UUID,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Unlink one CodeChange from a node, race-free.

        Args:
          target_id: Node losing the link.
          codechange_id: CodeChange to unlink.
          actor: Actor recorded on the event.

        """
        self._patch_field(
            target_id,
            "codechanges",
            "sub",
            str(codechange_id),
            actor=actor,
        )

    def add_author(
        self,
        target_id: uuid.UUID,
        author: str,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Atomically append one author to a Paper's byline, race-free.

        Args:
          target_id: Target id.
          author: Author.
          actor: Actor.

        """
        self._patch_field(target_id, "authors", "add", author, actor=actor)

    def remove_author(
        self,
        target_id: uuid.UUID,
        author: str,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Atomically remove one author from a Paper's byline, race-free.

        Args:
          target_id: Target id.
          author: Author.
          actor: Actor.

        """
        self._patch_field(target_id, "authors", "sub", author, actor=actor)

    def transition_owner(
        self,
        target_id: uuid.UUID,
        *,
        expected_from: Inquiry.Actor | None,
        to: Inquiry.Actor | None,
        actor: Inquiry.Actor,
    ) -> None:
        """Compare-and-set the owner; 409s if it is not ``expected_from``.

        Args:
          target_id: Inquiry ID to reassign.
          expected_from: Current owner (guard, raises 409 if mismatch).
          to: New owner (None = unowned).
          actor: Change actor for audit log.

        """
        self.put(
            _field_path(target_id, "owner"),
            body={
                "actor": actor,
                "value": to,
                "mode": "cas",
                "expected": expected_from,
            },
        )

    def transition_status(
        self,
        target_id: uuid.UUID,
        *,
        expected_from: str,
        to: str,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> None:
        """Compare-and-set the status; 409s if it isn't ``expected_from``.

        Sent as a PUT on the ``status`` field with ``mode='cas'`` and the
        ``expected`` guard.

        Args:
          target_id: Inquiry ID to transition.
          expected_from: Current status (guard, raises 409 if mismatch).
          to: New status.
          actor: Change actor for audit log.
          reason: Optional audit note.

        """
        self.put(
            _field_path(target_id, "status"),
            body={
                "actor": actor,
                "value": to,
                "mode": "cas",
                "expected": expected_from,
                "reason": reason,
            },
        )

    def transition_app(
        self,
        target_id: uuid.UUID,
        *,
        expected_from: dict[str, object] | None,
        to: dict[str, object] | None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> None:
        """Compare-and-set a row's ``app``; 409s if it isn't ``expected_from``.

        Sent as a PUT on the ``app`` field with ``mode='cas'`` and the whole
        object read before as the ``expected`` guard, so a field another writer
        set since is never overwritten: a 409 means read again and merge.

        Args:
          target_id: ID of the row to rewrite.
          expected_from: The whole ``app`` read before (guard, raises 409 if
            mismatch); ``None`` when it was unset.
          to: The whole new ``app``.
          actor: Change actor for audit log.
          reason: Optional audit note.

        """
        self.put(
            _field_path(target_id, "app"),
            body={
                "actor": actor,
                "value": to,
                "mode": "cas",
                "expected": expected_from,
                "reason": reason,
            },
        )

    def purge(
        self,
        target_id: uuid.UUID,
        *,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> None:
        """Delete an inquiry.

        Args:
          target_id: Target id.
          actor: Actor.
          reason: Reason.

        """
        self.delete(
            f"/api/inquiries/{target_id}",
            body={"actor": actor, "reason": reason},
        )

    def publish_artifact_content(
        self,
        issue_id: uuid.UUID,
        *,
        title: str,
        summary: str,
        html: str,
        previous_id: uuid.UUID | None = None,
    ) -> ArtifactRevision:
        """Publish one HTML document as an Artifact revision produced by an Issue.

        The server adds the Artifact ``produced_by`` the Issue and, with
        ``previous_id``, ``supersedes`` that Artifact, in one change.

        Args:
          issue_id: The Issue that produces the Artifact.
          title: The Artifact's title.
          summary: One sentence shown above the page.
          html: One complete document, every asset inline.
          previous_id: The Artifact this revision supersedes; ``None`` starts one.
          chat: The science chat the assistant publishes from, which the Artifact
            is then read as; None for none.

        Returns:
          revision: The Artifact and revision number the server stored.

        """
        body: dict[str, object] = {
            "issue_id": str(issue_id),
            "title": title,
            "summary": summary,
            "format": "html",
            "html": html,
        }
        if previous_id is not None:
            body["previous_artifact_id"] = str(previous_id)
        response = cast(
            Mapping[str, object],
            self.post("/api/artifacts/content", body=body),
        )
        return ArtifactRevision(
            artifact_id=uuid.UUID(str(response["artifact_id"])),
            revision=cast(int, response["revision"]),
        )

    def session_start(self, body: SessionStart) -> SessionStartResponse:
        """Open a capture session; return the server-minted identity.

        Mints an ``idempotency_key`` when the caller omits one, so a
        timed-out retry replays rather than minting a second session.

        Args:
          body: Session metadata (idempotency_key auto-minted if absent).

        Returns:
          result: SessionStartResponse with server-minted session ID.

        """
        if body.idempotency_key is None:
            body = body.model_copy(update={"idempotency_key": uuid.uuid4()})
        response = self._request(
            "POST",
            wire_sessions.SESSION_START_PATH,
            body=body.model_dump(mode="json"),
        )
        return _validate_model(
            wire_sessions.SessionStartResponse,
            response,
            wire_sessions.SESSION_START_PATH,
        )

    def append_records(
        self,
        session_id: uuid.UUID,
        *,
        name: str = "",
        manifest: ManifestBody | None = None,
        records: Sequence[RecordBody] = (),
    ) -> AppendRecordsResponse:
        """Append one file's records; idempotent on ``(session_id, part, idx)``.

        One part per request. The client names the FILE and the server
        resolves the part, so a restarted or resumed run cannot invent a
        conflicting number.

        Args:
          session_id: The session these records belong to.
          name: The source file's basename. The request body rejects records
            without it.
          manifest: What that file declares, re-sent every batch because it
            changes as the file grows. ``None`` exactly when ``name`` is empty.
          records: The records themselves, each carrying its derived position.

        Returns:
          response: The resolved part, and how many records were written
            versus already present.

        """
        req = wire_session_ir.AppendRecordsRequest(
            name=name,
            manifest=manifest,
            records=list(records),
        )
        where = wire_session_ir.session_records_path(session_id)
        response = self._request("POST", where, body=req.model_dump(mode="json"))
        return _validate_model(wire_session_ir.AppendRecordsResponse, response, where)

    def read_session_parts(self, session_id: uuid.UUID) -> list[PartBody]:
        """Return the files this session was captured from, in ``part`` order."""
        where = wire_session_ir.session_parts_path(session_id)
        response = self._request("GET", where)
        parsed = _validate_model(wire_session_ir.ReadPartsResponse, response, where)
        return parsed.parts

    def read_session_records(
        self,
        session_id: uuid.UUID,
        *,
        part: int = 0,
        after_idx: int = -1,
        limit: int = MAX_LIST_LIMIT,
        plaintext_only: bool = False,
    ) -> list[RecordBody]:
        """One part's records in ``idx`` order, paging until the part ends.

        Pages rather than trusting one request: a real transcript exceeds any
        single page, and a caller REPLAYING one needs all of it -- a truncated
        materialization is a file the provider rejects, or worse, accepts as a
        shorter conversation than the one that happened.

        ``plaintext_only`` skips the ciphertext, which is what a viewer wants;
        a replay needs the sealed half and leaves it false.

        Args:
          session_id: AgentSession ID to read from.
          part: File index within the session; -1 is the legacy backfill.
          after_idx: Exclusive lower bound (idx > this); -1 starts from 0.
          limit: Max rows per page request.
          plaintext_only: Omit ciphertext; set for viewers, not replays.

        Returns:
          found: All records from part, concatenated from pages.

        """
        where = wire_session_ir.session_records_path(session_id)
        found: list[RecordBody] = []
        cursor = after_idx
        while True:
            response = self._request(
                "GET",
                where,
                params={
                    "part": part,
                    "after_idx": cursor,
                    "limit": limit,
                    "plaintext_only": plaintext_only,
                },
            )
            page = _validate_model(wire_session_ir.ReadRecordsResponse, response, where)
            if not page.records:
                return found
            found.extend(page.records)
            cursor = page.records[-1].idx

    def set_cli_session_id(
        self,
        session_id: uuid.UUID,
        cli_session_id: str,
        *,
        actor: Inquiry.Actor = "agent",
    ) -> None:
        """Stamp the CLI's own session id, so a resumed run re-attaches.

        Sent BEFORE the resumed run opens its session: the server correlates a
        resume by finding the existing row whose stored id matches, so without
        this the run mints a second AgentSession and the transcript splits.

        Args:
          session_id: AgentSession ID to annotate.
          cli_session_id: CLI process session ID for resume correlation.
          actor: Change actor for audit log.

        """
        self.edit(
            session_id,
            "cli_session_id",
            cli_session_id,
            actor=actor,
            reason="resume: minted a fresh CLI session id",
        )

    def log_metrics(
        self,
        experiment_id: uuid.UUID,
        points: Sequence[MetricPoint],
    ) -> LogMetricsResponse:
        """Batch-log experiment metric points; idempotent on ``(key, step)``.

        A retried batch (same ``(key, step)`` pairs) reports ``logged=0``. The
        server rejects a non-Experiment id (409) or a missing one (404).

        Args:
          experiment_id: Experiment ID to log points to.
          points: (key, step, value) triples.

        Returns:
          result: LogMetricsResponse with count of newly written points.

        """
        req = wire_metrics.LogMetricsRequest(points=list(points))
        where = wire_metrics.experiment_metrics_path(experiment_id)
        response = self._request("POST", where, body=req.model_dump(mode="json"))
        return _validate_model(wire_metrics.LogMetricsResponse, response, where)

    def read_metrics(
        self,
        experiment_id: uuid.UUID,
        *,
        key: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        offset: int = 0,
    ) -> list[MetricPoint]:
        """Read one page of an experiment's metric points in ``(key, step)`` order.

        Paginated (``limit`` / ``offset`` / ``key``) so a caller never pulls a
        whole large run at once; ``key`` narrows to one metric.

        Args:
          experiment_id: Experiment ID to read from.
          key: Optional metric name to filter to single metric.
          limit: Max rows per page.
          offset: Rows to skip.

        Returns:
          result: Page of (key, step, value) points in order.

        """
        params: dict[str, object] = {"limit": limit, "offset": offset}
        if key is not None:
            params["key"] = key
        where = wire_metrics.experiment_metrics_path(experiment_id)
        response = self._request("GET", where, params=params)
        return _validate_model(wire_metrics.ReadMetricsResponse, response, where).points

    def query_metrics(
        self,
        experiment_id: uuid.UUID,
        *,
        masks: Sequence[MetricMaskClause],
        sort: Literal["asc", "desc"] | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[MetricPoint]:
        """Read one experiment's masked metric cells (the mask-query surface).

        Args:
          experiment_id: Experiment ID to query.
          masks: Field predicates selecting cells.
          sort: Asc/desc ordering by value.
          limit: Max rows, at most ``MAX_LIST_LIMIT`` (None = up to that cap).
          offset: Selected rows to skip, to page past ``limit``.

        Returns:
          result: (key, step, value) points matching the masks.

        """
        req = wire_metrics_query.MetricQueryRequest(
            masks=list(masks),
            sort=sort,
            limit=limit,
            offset=offset,
        )
        where = wire_metrics_query.experiment_metric_query_path(experiment_id)
        response = self._request("POST", where, body=req.model_dump(mode="json"))
        return _validate_model(
            wire_metrics_query.MetricQueryResponse,
            response,
            where,
        ).points

    def write_metrics_masked(
        self,
        experiment_id: uuid.UUID,
        *,
        masks: Sequence[MetricMaskClause],
        value: float,
    ) -> int:
        """Assign ``value`` to every cell the mask selects; return the count.

        Args:
          experiment_id: Experiment ID to write to.
          masks: Field predicates selecting cells to overwrite.
          value: Numeric value to assign to matched cells.

        Returns:
          result: Count of cells written.

        """
        req = wire_metrics_query.MetricQueryRequest(masks=list(masks), write=value)
        where = wire_metrics_query.experiment_metric_write_path(experiment_id)
        response = self._request("POST", where, body=req.model_dump(mode="json"))
        return _validate_model(
            wire_metrics_query.MetricWriteResponse,
            response,
            where,
        ).written

    def rank_metrics(
        self,
        experiment_ids: Sequence[uuid.UUID] | Sequence[Filter],
        *,
        masks: Sequence[MetricMaskClause],
        sort: Literal["asc", "desc"] | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[MetricRankRow]:
        """Cross-experiment masked read/rank over the given experiments.

        Args:
          experiment_ids: Experiment IDs to rank across, at most ``MAX_LIST_LIMIT``;
            or list filters selecting the Experiments, any number of them.
          masks: Field predicates selecting cells.
          sort: Asc/desc ordering by value.
          limit: Max rows, at most ``MAX_LIST_LIMIT`` (None = up to that cap).
          offset: Selected rows to skip, to page past ``limit``.

        Returns:
          result: Ranked rows with experiment ID and metric values.

        """
        query = wire_metrics_query.MetricQueryRequest(
            masks=list(masks),
            sort=sort,
            limit=limit,
            offset=offset,
        )
        ids = [item for item in experiment_ids if isinstance(item, uuid.UUID)]
        filters = [
            {"field": item.field, "op": item.op, "value": item.value}
            for item in experiment_ids
            if not isinstance(item, uuid.UUID)
        ]
        req = _build_body(
            wire_metrics_query.MetricRankRequest,
            "metric rank",
            experiment_ids=ids or None,
            filters=filters or None,
            query=query,
        )
        where = wire_metrics_query.METRIC_RANK_PATH
        response = self._request("POST", where, body=req.model_dump(mode="json"))
        return _validate_model(
            wire_metrics_query.MetricRankResponse,
            response,
            where,
        ).rows

    def session_end(
        self,
        session_id: uuid.UUID,
        body: SessionEnd | None = None,
    ) -> SessionEndResponse:
        """Close a capture session, optionally backfilling late-known fields.

        Args:
          session_id: Session id.
          body: Body.

        Returns:
          result: The SessionEndResponse.

        """
        payload = (body or wire_sessions.SessionEnd()).model_dump(mode="json")
        where = wire_sessions.session_end_path(session_id)
        response = self._request("POST", where, body=payload)
        return _validate_model(wire_sessions.SessionEndResponse, response, where)

    def send_message(
        self,
        actor: str,
        text: str,
        *,
        room: str | None = None,
    ) -> list[uuid.UUID]:
        """Send ``text`` to live sessions named by ``@actor[:room]``.

        Returns the session ids the server sent it to (empty = no live session
        matched: an honest undelivered signal).

        Args:
          actor: Target actor name (targets all live sessions for actor).
          text: Message text to broadcast.
          room: Optional room filter (targets actor+room pair).

        Returns:
          result: Session IDs the message was sent to.

        """
        return self._posted_message(
            wire_sessions.SendMessage(actor=actor, room=room, text=text),
        )

    def message_agent(
        self,
        to: wire_sessions.SessionAgent,
        text: str,
        *,
        from_session: uuid.UUID | None = None,
        from_label: str = "",
        booked: wire_sessions.MessageKind | None = None,
        key: uuid.UUID | None = None,
        extra: JSON | None = None,
    ) -> list[uuid.UUID]:
        """Send ``text`` to one agent of a session: ``label#412``, as AgentSend names it.

        Args:
          to: The agent, by its label and its session's number or UUID.
          text: What it says.
          from_session: An agent process's own session, whose socket its key holds:
            the server then names the sender ``from_label#<its number>``; ``None``
            sends as the key's account.
          from_label: The sending agent's label there.
          booked: How the sending agent's team booked it.
          key: The ``Idempotency-Key``: a send repeated under it is sent once and
            answered as the first was; a fresh one when ``None``.
          extra: What a Chat line's ``extra`` holds: the canvas it comes from, which
            the agent's canvas tools then act on, and app threads' action tokens;
            the process is handed them from the session's own account alone.

        Returns:
          delivered: The session's id when it took the message; empty when nothing
            serves it now, an honest undelivered signal.

        """
        sender = (
            {}
            if from_session is None
            else {
                "from_session": from_session,
                "from_label": from_label,
                "booked": booked,
            }
        )
        return self._posted_message(
            wire_sessions.SendMessage.model_validate(
                {
                    "to": to,
                    "text": text,
                    **sender,
                    **({} if extra is None else {"extra": extra}),
                },
            ),
            key=key,
        )

    def read_canvas(self, canvas_id: uuid.UUID) -> dict[str, PlainTree]:
        """Read a canvas: its revision, visuals and focus.

        Args:
          canvas_id: The canvas.

        Returns:
          state: The canvas state as the server returns it.

        """
        where = f"/api/canvases/{canvas_id}"
        return dict(_require_mapping(self.get(where), where))

    def list_canvases(self) -> list[dict[str, PlainTree]]:
        """List the account's canvases: each one's name, workspace and session.

        Returns:
          canvases: As the server lists them, the one changed last first.

        """
        where = "/api/canvases"
        return [
            dict(_require_mapping(each, where))
            for each in _require_list(self.get(where), where)
        ]

    def rename_canvas(self, canvas_id: uuid.UUID, *, name: str) -> dict[str, PlainTree]:
        """Rename one of the account's canvases, the tab its chat is in.

        Args:
          canvas_id: The canvas.
          name: Its new name, unique among the account's canvases.

        Returns:
          named: The canvas's name now, and nothing else of it.

        """
        where = f"/api/canvases/{canvas_id}/name"
        return dict(_require_mapping(self.put(where, body={"name": name}), where))

    def list_workspaces(self) -> list[dict[str, PlainTree]]:
        """List the account's workspaces, hidden ones too, in the bar's order.

        Returns:
          workspaces: Each workspace Issue's id, number and title, as the server
            lists them.

        """
        where = "/api/workspaces"
        return [
            dict(_require_mapping(each, where))
            for each in _require_list(self.get(where, params={"hidden": True}), where)
        ]

    def rename_workspace(
        self,
        workspace_id: uuid.UUID,
        *,
        title: str,
    ) -> dict[str, PlainTree]:
        """Rename one of the account's workspaces, as the tab bar does.

        Args:
          workspace_id: The workspace Issue.
          title: Its new title.

        Returns:
          workspace: The renamed workspace.

        """
        where = f"/api/workspaces/{workspace_id}"
        renamed = self.patch(where, body={"title": title})
        return dict(_require_mapping(renamed, where))

    def apply_canvas_operation(
        self,
        canvas_id: uuid.UUID,
        *,
        operation: Mapping[str, object],
    ) -> dict[str, PlainTree]:
        """Apply one canvas operation to the live revision, once more if it moved.

        Args:
          canvas_id: The canvas.
          operation: A ``show``, ``hide``, ``focus`` or ``place`` operation.

        Returns:
          state: The updated canvas state.

        """
        where = f"/api/canvases/{canvas_id}/operations"
        try:
            applied = self.post(
                where,
                body={
                    "revision": self._live_revision(canvas_id),
                    "operation": operation,
                },
            )
        except ClientError as error:
            if error.status_code != 409:
                raise
            # The 409 body names the live state, but the error text cuts it short.
            applied = self.post(
                where,
                body={
                    "revision": self._live_revision(canvas_id),
                    "operation": operation,
                },
            )
        return dict(_require_mapping(applied, where))

    def navigate(self, canvas_id: uuid.UUID, *, route: str) -> dict[str, PlainTree]:
        """Move a canvas's page to ``route``; it is an event, so no revision is read.

        Args:
          canvas_id: The canvas.
          route: A ``#/...`` hash.

        Returns:
          state: The canvas state, which a navigation does not change.

        """
        where = f"/api/canvases/{canvas_id}/operations"
        moved = self.post(
            where,
            body={"revision": 0, "operation": {"kind": "navigate", "route": route}},
        )
        return dict(_require_mapping(moved, where))

    def highlight(
        self,
        canvas_id: uuid.UUID,
        *,
        ids: Sequence[uuid.UUID],
    ) -> dict[str, PlainTree]:
        """Mark inquiries on a canvas's page; an event, so no revision is read.

        Args:
          canvas_id: The canvas.
          ids: The inquiries to mark, at most 50; empty clears the marks.

        Returns:
          state: The canvas state, which a highlight does not change.

        """
        where = f"/api/canvases/{canvas_id}/operations"
        marked = self.post(
            where,
            body={
                "revision": 0,
                "operation": {"kind": "highlight", "ids": [str(i) for i in ids]},
            },
        )
        return dict(_require_mapping(marked, where))

    def set_preferences(
        self,
        canvas_id: uuid.UUID,
        *,
        change: Mapping[str, object],
    ) -> dict[str, PlainTree]:
        """Change the canvas owner's preferences, as its agent; an event, so no revision is read.

        Args:
          canvas_id: The canvas, whose owner's preferences change.
          change: The keys to change; ``None`` puts a key back to its default.

        Returns:
          state: The canvas's state, carrying the owner's preferences after the change.

        """
        where = f"/api/canvases/{canvas_id}/operations"
        changed = self.post(
            where,
            body={
                "revision": 0,
                "operation": {"kind": "preferences", "change": dict(change)},
            },
        )
        return dict(_require_mapping(changed, where))

    def chat_window(
        self,
        canvas_id: uuid.UUID,
        *,
        hidden: bool,
    ) -> dict[str, PlainTree]:
        """Hide or show the browser tab's Chat window; an event, so no revision is read.

        Args:
          canvas_id: The canvas.
          hidden: True to hide Chat, False to show it again.

        Returns:
          state: The canvas state, which the window does not change.

        """
        where = f"/api/canvases/{canvas_id}/operations"
        windowed = self.post(
            where,
            body={"revision": 0, "operation": {"kind": "chat", "hidden": hidden}},
        )
        return dict(_require_mapping(windowed, where))

    def share_chat(
        self,
        conversation_id: uuid.UUID,
        email: str,
        *,
        writes: bool,
    ) -> list[str]:
        """Share a chat this key's account began with ``email``, who writes if ``writes``.

        Only a service account's own key shares by key; any other is refused 403.

        Args:
          conversation_id: The chat.
          email: The person.
          writes: Whether they post into the chat; False reads only.

        Returns:
          shared_with: The chat's shares after, oldest first.

        """
        where = wire_science_chat.CHAT_SHARE_PATH.format(
            conversation_id=conversation_id,
            email=email,
        )
        answer = self._request("PUT", where, params={"writes": writes})
        return [str(each) for each in _require_list(answer, where)]

    def capture_canvas(self, canvas_id: uuid.UUID) -> CaptureImage:
        """Ask the canvas owner's open page for a picture of the canvas.

        Args:
          canvas_id: The canvas.

        Returns:
          capture: The picture, the visuals left blank, the red boxes on it and
            where each visual's body stands. A 424 ``ClientError`` says why there
            is no picture.

        """
        where = wire_capture.CAPTURES_PATH.format(canvas_id=canvas_id)
        return _validate_model(wire_capture.CaptureImage, self.post(where), where)

    def _live_revision(self, canvas_id: uuid.UUID) -> int:
        """Return the canvas's live revision."""
        where = f"/api/canvases/{canvas_id}"
        revision = _require_field(self.read_canvas(canvas_id), "revision", where)
        if not isinstance(revision, int):
            raise ClientError(f"{where} returned a malformed revision {revision!r}")
        return revision

    def list_variables(self) -> list[Variable]:
        """Return the org's variables, sorted by name; a secret's value is ``None``."""
        where = wire_variables.VARIABLES_PATH
        response = self._request("GET", where)
        return _validate_model(wire_variables.VariableList, response, where).variables

    def put_variable(self, name: str, *, value: str, secret: bool) -> None:
        """Set one org variable; ``secret`` stores the value write-only.

        Args:
          name: Environment-variable name.
          value: The value to store.
          secret: Store ``value`` in the server's secret backend.

        """
        try:
            body = wire_variables.VariablePut(value=value, secret=secret)
        except pydantic.ValidationError:
            # Not chained: pydantic's message carries the rejected input.
            raise ClientError(f"variable {name!r} needs a non-empty value") from None
        self._request(
            "PUT",
            wire_variables.VARIABLE_PATH.format(name=quote(name, safe="")),
            body=body.model_dump(mode="json"),
        )

    def delete_variable(self, name: str) -> None:
        """Delete one org variable; the server answers 404 when it is absent."""
        self._request(
            "DELETE",
            wire_variables.VARIABLE_PATH.format(name=quote(name, safe="")),
        )

    def list_hosts(self) -> list[Host]:
        """Return every registered host, sorted by name."""
        where = wire_hosts.HOSTS_PATH
        response = self._request("GET", where)
        return _validate_model(wire_hosts.HostList, response, where).hosts

    def get_host(self, name: str) -> HostDetail:
        """Return one host; the server answers 404 when it is not registered."""
        where = wire_hosts.HOST_PATH.format(name=quote(name, safe=""))
        response = self._request("GET", where)
        return _validate_model(wire_hosts.HostDetail, response, where)

    def put_host(
        self,
        name: str,
        *,
        role: str | None = None,
        how: str | None = None,
    ) -> None:
        """Register a host, or change the fields named; ``""`` clears a field.

        Args:
          name: Host name.
          role: New role, or ``None`` to keep it.
          how: New how line, or ``None`` to keep it.

        """
        try:
            body = wire_hosts.HostPut(role=role, how=how)
        except pydantic.ValidationError as err:
            # Not chained: only the field and the rule are shown, never the input.
            problems = "; ".join(f"{e['loc'][0]}: {e['msg']}" for e in err.errors())
            raise ClientError(f"host {name!r} {problems}") from None
        self._request(
            "PUT",
            wire_hosts.HOST_PATH.format(name=quote(name, safe="")),
            body=body.model_dump(mode="json", exclude_none=True),
        )

    def change_host_labels(
        self,
        name: str,
        *,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
    ) -> None:
        """Add labels, then remove labels; the server answers 404 when absent.

        Args:
          name: Host name.
          add: Labels to add.
          remove: Labels to remove.

        """
        body = wire_hosts.HostLabels(add=list(add), remove=list(remove))
        self._request(
            "PATCH",
            wire_hosts.HOST_LABELS_PATH.format(name=quote(name, safe="")),
            body=body.model_dump(mode="json"),
        )

    def delete_host(self, name: str) -> None:
        """Unregister a host; the server answers 404 when it is absent."""
        self._request("DELETE", wire_hosts.HOST_PATH.format(name=quote(name, safe="")))

    def enroll_host(self, name: str) -> EnrollResponse:
        """Register a host if new and issue a one-use enrollment token.

        A writer's own new host is personal: only they and admins see it.

        Args:
          name: Host name.

        Returns:
          enrolled: The token, shown once, and when it expires.

        """
        where = wire_daemon.ENROLL_PATH
        response = self._request("POST", where, body={"name": name})
        return _validate_secret_model(wire_daemon.EnrollResponse, response, where)

    def join_host(
        self,
        name: str,
        *,
        token: str,
        instance: uuid.UUID,
        daemon_version: str,
        facts: Facts,
    ) -> JoinResponse:
        """Exchange an enrollment token for a host credential.

        The request is sent once: a retry after a lost answer would find the token
        used. No other credential is needed.

        Args:
          name: Host name the token was issued for.
          token: The enrollment token; never shown in an error.
          instance: The host's id, new each time ``connect`` starts.
          daemon_version: The host software's version.
          facts: What the host reports about itself.

        Returns:
          joined: The host id and the credential, shown once.

        """
        where = wire_daemon.JOIN_PATH
        body = _build_body(
            wire_daemon.JoinRequest,
            f"join of host {name!r}",
            name=name,
            token=token,
            instance=instance,
            daemon_version=daemon_version,
            facts=facts,
        )
        response = self._request(
            "POST",
            where,
            body=body.model_dump(mode="json"),
            retry_attempts=1,
        )
        return _validate_secret_model(wire_daemon.JoinResponse, response, where)

    def heartbeat_host(
        self,
        host_id: uuid.UUID,
        *,
        instance: uuid.UUID,
        daemon_version: str,
        facts: Facts | None = None,
        claim: Claim = "keep",
    ) -> HeartbeatResponse:
        """Report that the host is alive, authenticated by its host credential.

        Args:
          host_id: The host's id, from joining.
          instance: The host's id; ``keep`` refuses a second id until the first is
            silent.
          daemon_version: The host software's version.
          facts: What changed about the host, or ``None`` to keep the stored facts.
          claim: Keep the host, take it from another instance, or release it.

        Returns:
          beat: The server's clock at the heartbeat.

        """
        where = wire_daemon.HEARTBEAT_PATH.format(host_id=host_id)
        body = _build_body(
            wire_daemon.HeartbeatRequest,
            f"heartbeat of host {host_id}",
            instance=instance,
            daemon_version=daemon_version,
            facts=facts,
            claim=claim,
        )
        response = self._request(
            "POST",
            where,
            body=body.model_dump(mode="json", exclude_defaults=True),
        )
        return _validate_model(wire_daemon.HeartbeatResponse, response, where)

    def wait_terminals(
        self,
        host_id: uuid.UUID,
        *,
        instance: uuid.UUID,
        wait_sec: float,
    ) -> TerminalWait | None:
        """Hold up to ``wait_sec`` for a terminal to open, as the daemon.

        Args:
          host_id: The host's id, from joining.
          instance: The host's id, which must be the host's current one.
          wait_sec: How long the server may hold the request; the read timeout
            exceeds it, or the client would abort the very wait it asked for.

        Returns:
          terminal: The terminal to open, or ``None`` when none came in time.

        """
        where = wire_terminals.HOST_TERMINAL_WAIT_PATH.format(host_id=host_id)
        return self._consume(
            where,
            scope=f"{where}/{instance}",
            params={"instance": str(instance), "wait_sec": wait_sec},
            timeout=wire_sessions.held_read_timeout(wait_sec),
            decode=lambda response: (
                None
                if response is None
                else _validate_model(wire_terminals.TerminalWait, response, where)
            ),
        )

    def terminal_hosts(self, *, canvas: uuid.UUID | None = None) -> TerminalHosts:
        """List the caller's hosts, and the live terminals of one canvas.

        The server answers for the caller's own account alone, by its browser or a
        writer's key.

        Args:
          canvas: The canvas whose live terminals to list; ``None`` lists none.

        Returns:
          hosts: The caller's hosts, each with whether it can take a terminal
            now and the CLIs its facts list.

        """
        where = wire_terminals.TERMINAL_HOSTS_PATH
        response = self._request("GET", where, params={"canvas": canvas})
        return _validate_model(wire_terminals.TerminalHosts, response, where)

    def hosts_version(self, *, since: int | None, wait_sec: float) -> HostsVersion:
        """Hold up to ``wait_sec`` for the version of the host list to move.

        Args:
          since: The version held; ``None`` answers at once.
          wait_sec: How long the server may hold the request; the read timeout
            exceeds it, or the client would abort the very wait it asked for.

        Returns:
          version: The version now; ``since`` only when the hold ran out.

        """
        where = wire_terminals.TERMINAL_HOSTS_CHANGES_PATH
        response = self._request(
            "GET",
            where,
            params={"since": since, "wait_sec": wait_sec},
            retry_attempts=1,
            timeout=wire_sessions.held_read_timeout(wait_sec),
        )
        return _validate_model(wire_terminals.HostsVersion, response, where)

    def open_terminal(self, body: OpenTerminal) -> TerminalOpened:
        """Queue a terminal, or a detached agent run, on a caller's host.

        The server admits only the owner's browser here: an API key, a service
        account, or a request without the server's own ``Origin`` is refused.

        Args:
          body: The host, the terminal's size and canvas, and the run to start.

        Returns:
          opened: The terminal's id and its one-use attach ticket.

        """
        where = wire_terminals.TERMINALS_PATH
        # A server on an older wire refuses a key it does not know, so a field left at
        # its default, such as a shell's ``kind``, is not sent.
        response = self._request(
            "POST",
            where,
            body=body.model_dump(mode="json", exclude_defaults=True),
        )
        return _validate_model(wire_terminals.TerminalOpened, response, where)

    def wait_tools(
        self,
        host_id: uuid.UUID,
        *,
        instance: uuid.UUID,
        wait_sec: float,
    ) -> ToolOffer | None:
        """Hold up to ``wait_sec`` for an agent to ask for tools, as the daemon.

        Args:
          host_id: The host's id, from joining.
          instance: The host's id, which must be the host's current one.
          wait_sec: How long the server may hold the request; the read timeout
            exceeds it, or the client would abort the very wait it asked for.

        Returns:
          offer: The pipe to dial back for, or ``None`` when none came in time.

        """
        # A plain read: the server keeps no receipt of a wait, so a key would buy
        # nothing; an offer whose response is lost is lost, and its dial-back says so.
        where = wire_tools.HOST_TOOLS_WAIT_PATH.format(host_id=host_id)
        response = self._request(
            "GET",
            where,
            params={"instance": str(instance), "wait_sec": wait_sec},
            timeout=wire_sessions.held_read_timeout(wait_sec),
        )
        return (
            None
            if response is None
            else _validate_model(wire_tools.ToolOffer, response, where)
        )

    def start_process(self, session_id: uuid.UUID, spec: ProcessSpec) -> AgentProcess:
        """Bring up a session's agent process: on any host, with any host's login.

        Args:
          session_id: The session to serve.
          spec: The agent's host, its login's host, and the agent's flags.

        Returns:
          process: The process, starting; the one already serving when there is one.

        """
        where = wire_session_relay.SESSION_PROCESS_PATH.format(session_id=session_id)
        response = self._request(
            "PUT",
            where,
            # A server on an older wire refuses a key it does not know, so a field
            # left at its default, such as an unnamed login, is not sent.
            body=spec.model_dump(
                mode="json",  # pragma: no mutate -- each field is JSON in either mode.
                exclude_defaults=True,
            ),
        )
        return _validate_model(wire_session_relay.AgentProcess, response, where)

    def read_process(self, session_id: uuid.UUID) -> AgentProcess | None:
        """Return the agent process serving a session, or the last that did.

        Args:
          session_id: The session.

        Returns:
          process: The process; ``None`` for a session that has had none.

        """
        where = wire_session_relay.SESSION_PROCESS_PATH.format(session_id=session_id)
        response = self._request("GET", where)
        return (
            None
            if response is None
            else _validate_model(wire_session_relay.AgentProcess, response, where)
        )

    def stop_process(self, session_id: uuid.UUID) -> AgentProcess | None:
        """Stop a session's agent process.

        Args:
          session_id: The session.

        Returns:
          process: The process, stopped; ``None`` for a session that has had none.

        """
        where = wire_session_relay.SESSION_PROCESS_PATH.format(session_id=session_id)
        response = self._request("DELETE", where)
        return (
            None
            if response is None
            else _validate_model(wire_session_relay.AgentProcess, response, where)
        )

    def send_input(self, session_id: uuid.UUID, new: NewInput) -> uuid.UUID:
        """Send a session's root agent a line, a stop or a slash line; return its id.

        Args:
          session_id: The session whose agent process takes it.
          new: What to send.

        Returns:
          input_id: The id the input's effect is told back under.

        Raises:
          ClientError: 409 ``not_live`` when no process serves the session.

        """
        where = wire_session_relay.SESSION_INPUTS_PATH.format(session_id=session_id)
        # One attempt: an input is delivered at most once, and a retry after a lost
        # answer would say the line to the agent a second time.
        response = self._request(
            "POST",
            where,
            body=new.model_dump(
                mode="json",  # pragma: no mutate -- each field is JSON in either mode.
            ),
            retry_attempts=1,
        )
        return _validate_model(wire_session_relay.InputSent, response, where).id

    def open_lines(self, session_id: uuid.UUID) -> Iterator[ViewerFrame]:
        """Stream a session's lines as a viewer reads them, where it stands first.

        Not retried, unlike :meth:`_request`: the stream has no cursor, so a new
        connection starts again from where the session stands then.

        Args:
          session_id: The session to watch.

        Yields:
          frame: An ``Opened``, then each line as the server sends it.

        Raises:
          ClientError: The server refused the stream, it broke, or a frame was
            not one.

        """
        with self.lines_stream(session_id) as frames:
            yield from frames

    @contextmanager
    def lines_stream(self, session_id: uuid.UUID) -> Generator[Iterator[ViewerFrame]]:
        """Open viewer frames; close the HTTP response when the context exits.

        Args:
          session_id: The session to watch.

        Yields:
          frames: The live frame iterator, readable on a worker thread.

        """
        where = wire_session_relay.SESSION_LINES_PATH.format(session_id=session_id)
        self._check_route("GET", where)
        request = self._http.build_request(
            "GET",  # pragma: no mutate[case-insensitive] -- Methods are uppercased.
            where,
            # The read outlasts the server's keep-alive, or a quiet session would end it.
            timeout=2.5 * wire_session_relay.LINES_PING_SEC,
            # Never pooled: ``_Shared.end`` shuts its socket down, which broke whatever
            # request took the connection next once the stream was read to its end.
            headers={"Connection": "close"},
        )
        try:
            # Not ``stream()``, whose exit closes the response at once, under a read
            # another thread may be in: ``_Shared.end`` closes it.
            stream = _Shared(response=self._http.send(request, stream=True))
        except httpx2.TransportError as err:
            raise ClientError(f"GET {where} failed: {err}") from err
        try:
            response = stream.response
            if response.status_code >= 400:
                _ = response.read()
                raise ClientError(
                    f"GET {where} -> {response.status_code}: "
                    f"{_truncate(response.text)}",
                    status_code=response.status_code,
                )
            yield _line_frames(stream, where=where)
        except httpx2.TransportError as err:
            raise ClientError(f"GET {where} failed: {err}") from err
        finally:
            stream.end()

    def wait_session(
        self,
        host_id: uuid.UUID,
        *,
        instance: uuid.UUID,
        wait_sec: float,
    ) -> ServeSession | StopProcess | None:
        """Hold up to ``wait_sec`` for a session to start here, as the daemon.

        Args:
          host_id: The host's id, from joining.
          instance: The daemon's id, which must be the host's current one.
          wait_sec: How long the server may hold the request; the read timeout
            exceeds it, or the client would abort the very wait it asked for.

        Returns:
          serve: The start to run, a stop of a process it runs (a remote agent
            service's alone), or ``None`` when neither came in time.

        """
        # A plain read, as the tool wait is: the server hands a start once, so one
        # whose response is lost is lost, and its process stays ``starting``.
        where = wire_session_relay.HOST_SESSIONS_WAIT_PATH.format(host_id=host_id)
        response = self._request(
            "GET",
            where,
            params={"instance": str(instance), "wait_sec": wait_sec},
            timeout=wire_sessions.held_read_timeout(wait_sec),
        )
        if response is None:
            return None
        if (
            isinstance(response, dict)
            and cast("dict[str, object]", response).get("type") == "stop"
        ):
            return _validate_model(wire_session_relay.StopProcess, response, where)
        return _validate_model(wire_session_relay.ServeSession, response, where)

    def report_process_ended(self, host_id: uuid.UUID, ended: ProcessEnded) -> None:
        """Report that an agent process this daemon started exited, or never ran."""
        self._request(
            "POST",
            wire_session_relay.HOST_SESSIONS_ENDED_PATH.format(host_id=host_id),
            body=ended.model_dump(mode="json"),
        )

    def wait_exec(
        self,
        host_id: uuid.UUID,
        *,
        instance: uuid.UUID,
        wait_sec: float,
    ) -> ExecWait | None:
        """Hold up to ``wait_sec`` for a command to run, as the daemon.

        Args:
          host_id: The host's id, from joining.
          instance: The host's id, which must be the host's current one.
          wait_sec: How long the server may hold the request; the read timeout
            exceeds it, or the client would abort the very wait it asked for.

        Returns:
          command: The command to run, or ``None`` when none came in time.

        """
        where = wire_exec.HOST_EXEC_WAIT_PATH.format(host_id=host_id)
        return self._consume(
            where,
            scope=f"{where}/{instance}",
            params={"instance": str(instance), "wait_sec": wait_sec},
            timeout=wire_sessions.held_read_timeout(wait_sec),
            decode=lambda response: (
                None
                if response is None
                else _validate_model(wire_exec.ExecWait, response, where)
            ),
        )

    def post_exec_result(
        self,
        host_id: uuid.UUID,
        exec_id: uuid.UUID,
        result: ExecResult,
    ) -> None:
        """Report what a command produced, as the daemon.

        Args:
          host_id: The host's id, from joining.
          exec_id: The command, from :meth:`wait_exec`.
          result: What running it produced.

        Raises:
          ClientError: The server answered 404 when the command ended without a result
            (its caller timed out or its host was revoked), so the result is no use.
            A result sent again after the server accepted it is accepted again.

        """
        self._request(
            "POST",
            wire_exec.HOST_EXEC_RESULT_PATH.format(host_id=host_id, exec_id=exec_id),
            body=result.model_dump(mode="json"),
        )

    def revoke_host(self, name: str) -> None:
        """Take a host out of service (admin or owner); 404 when absent."""
        self._request("POST", wire_daemon.REVOKE_PATH.format(name=quote(name, safe="")))

    def host_runs(self, name: str) -> list[HostRun]:
        """Return the agent processes on the caller's host; 404 for another's."""
        where = wire_hosts.HOST_RUNS_PATH.format(name=quote(name, safe=""))
        response = self._request("GET", where)
        return _validate_model(wire_hosts.HostRuns, response, where).runs

    def stop_host_run(self, name: str, session_id: uuid.UUID) -> None:
        """Stop the agent process of a session on one of the caller's hosts.

        It is stopped as ``DELETE /api/sessions/{id}/process`` stops it: its socket
        closes, and its key is revoked a minute later.

        Args:
          name: The host the process runs on.
          session_id: The session the process serves.

        Raises:
          ClientError: 404 when the caller owns no such host, or no process on it
            serves that session.

        """
        self._request(
            "POST",
            wire_hosts.HOST_RUN_STOP_PATH.format(
                name=quote(name, safe=""),
                session_id=session_id,
            ),
        )

    def disconnect_host(self, name: str) -> list[HostRun]:
        """Revoke a daemon, stopping its host's agent processes; return those stopped."""
        where = wire_hosts.HOST_DISCONNECT_PATH.format(name=quote(name, safe=""))
        response = self._request("POST", where)
        return _validate_model(wire_hosts.HostRuns, response, where).runs

    def logout_host(self, name: str) -> HostLogout:
        """Disconnect one of the caller's hosts and revoke the keys it logged in with."""
        where = wire_hosts.HOST_LOGOUT_PATH.format(name=quote(name, safe=""))
        response = self._request("POST", where)
        return _validate_model(wire_hosts.HostLogout, response, where)

    def code_missing(self, owner: str, *, hashes: Sequence[str]) -> list[str]:
        """Return the blob hashes the code store lacks for ``owner``, in the order given.

        Args:
          owner: The email the blobs are filed under: the caller's, unless it holds
            ``staff``.
          hashes: Each blob's sha256 hex, at most ``MAX_MISSING_HASHES``.

        Returns:
          missing: The hashes to send with :meth:`code_put_blobs`, each once.

        """
        where = wire_code.CODE_MISSING_PATH
        body = _build_body(
            wire_code.CodeMissingRequest,
            "code blob check",
            owner=owner,
            sha256=list(hashes),
        )
        response = self._request("POST", where, body=body.model_dump(mode="json"))
        return _validate_model(wire_code.CodeMissing, response, where).missing

    def code_put_blobs(self, owner: str, *, blobs: Mapping[str, str]) -> int:
        """Store blobs for ``owner``; the server checks each hash against its text.

        Args:
          owner: The email the blobs are filed under: the caller's, unless it holds
            ``staff``.
          blobs: Each blob's sha256 hex to its text: at most
            ``MAX_BLOBS_PER_REQUEST`` blobs and ``MAX_REQUEST_TEXT_BYTES`` of UTF-8.

        Returns:
          stored: How many were new to the store.

        """
        where = wire_code.CODE_BLOBS_PATH
        body = _build_body(
            wire_code.CodeBlobsPut,
            "code blobs",
            owner=owner,
            blobs=[{"sha256": sha, "text": text} for sha, text in blobs.items()],
        )
        response = self._request("POST", where, body=body.model_dump(mode="json"))
        return _validate_model(wire_code.CodeBlobsStored, response, where).stored

    def code_put_snapshot(
        self,
        record_id: uuid.UUID,
        *,
        owner: str,
        private: bool,
        parent_record_id: uuid.UUID | None,
        files: Mapping[str, str],
        partial: str = "",
    ) -> CodeSnapshotHead:
        """File a record's code, replacing the snapshot it had.

        The server answers 409 ``code_blobs_missing`` while a blob is not stored for
        ``owner``, and 409 ``code_parent_missing`` while the parent record holds no
        snapshot of ``owner``.

        Args:
          record_id: The record the code belongs to.
          owner: The email the snapshot is filed under: the caller's, unless it holds
            ``staff``.
          private: Let ``owner`` alone read it.
          parent_record_id: The record whose snapshot this one builds on.
          files: Each path to its blob's sha256 hex.
          partial: One line saying what was left out, when the upload stopped short.

        Returns:
          head: The snapshot as stored.

        """
        where = wire_code.CODE_SNAPSHOT_PATH.format(record_id=record_id)
        body = _build_body(
            wire_code.CodeSnapshotPut,
            f"code snapshot of {record_id}",
            owner=owner,
            private=private,
            parent_record_id=parent_record_id,
            files=dict(files),
            partial=partial,
        )
        response = self._request("PUT", where, body=body.model_dump(mode="json"))
        return _validate_model(wire_code.CodeSnapshotHead, response, where)

    def code_snapshot(self, record_id: uuid.UUID) -> CodeSnapshot | None:
        """Return a record's code snapshot, its files sorted by path.

        Args:
          record_id: The record.

        Returns:
          snapshot: The snapshot; ``None`` when the record has none the caller reads,
            which the server answers 404 for alike.

        """
        where = wire_code.CODE_SNAPSHOT_PATH.format(record_id=record_id)
        try:
            response = self._request("GET", where)
        except ClientError as error:
            if error.status_code == 404:
                return None
            raise
        return _validate_model(wire_code.CodeSnapshot, response, where)

    # -- Direct GPU jobs. The server only brokers control messages; code and results
    # travel between the dev box and the node over ssh.

    def job_submit(self, body: SubmitBody) -> JobView:
        """Ask for a GPU job; the server answers 402 without credit, 429 over a cap.

        The request is sent once: a retry after a lost answer could hold the
        credit twice.

        Args:
          body: The command, its limits, the snapshot commit and a one-time key.

        Returns:
          job: The job as recorded, in state ``requested``.

        """
        where = wire_job.JOBS_PATH
        response = self._request(
            "POST",
            where,
            body=body.model_dump(mode="json"),
            retry_attempts=1,
        )
        return _validate_model(wire_job.JobView, response, where)

    def job_list(self) -> JobList:
        """Return the caller's GPU jobs, newest first."""
        where = wire_job.JOBS_PATH
        return _validate_model(wire_job.JobList, self._request("GET", where), where)

    def job_view(self, job_id: int) -> JobView:
        """Return one GPU job of the caller's."""
        where = wire_job.JOB_PATH.format(job_id=job_id)
        return _validate_model(wire_job.JobView, self._request("GET", where), where)

    def job_grant(self, job_id: int, *, wait: float) -> GrantStatus:
        """Hold up to ``wait`` seconds for the job's upload certificate.

        Args:
          job_id: The job.
          wait: How long the server may hold the request; the read timeout
            exceeds it, or the client would abort the very wait it asked for.

        Returns:
          status: ``pending``, ``refused`` with a reason, or ``ready`` with the grant.

        """
        where = wire_job.JOB_GRANT_PATH.format(job_id=job_id)
        response = self._request("GET", where, params={"wait": wait}, timeout=wait + 10)
        return _validate_secret_model(wire_job.GrantStatus, response, where)

    def job_read_grant(self, job_id: int, body: ReadGrantBody) -> GrantTicket:
        """Ask for a read certificate for the job's logs and results.

        Args:
          job_id: The job.
          body: A new one-time key.

        Returns:
          ticket: The serial to poll with :meth:`job_grant_serial`.

        """
        where = wire_job.JOB_GRANTS_PATH.format(job_id=job_id)
        response = self._request(
            "POST",
            where,
            body=body.model_dump(mode="json"),
            retry_attempts=1,
        )
        return _validate_model(wire_job.GrantTicket, response, where)

    def job_grant_serial(self, job_id: int, serial: int, *, wait: float) -> GrantStatus:
        """Hold up to ``wait`` seconds for a requested read certificate.

        Args:
          job_id: The job.
          serial: From :meth:`job_read_grant`.
          wait: How long the server may hold the request.

        Returns:
          status: ``pending``, ``refused`` with a reason, or ``ready`` with the grant.

        """
        where = wire_job.JOB_GRANT_SERIAL_PATH.format(job_id=job_id, serial=serial)
        response = self._request("GET", where, params={"wait": wait}, timeout=wait + 10)
        return _validate_secret_model(wire_job.GrantStatus, response, where)

    def job_start(self, job_id: int, body: StartBody) -> JobView:
        """Tell the server the code is on the node, so it queues the job."""
        where = wire_job.JOB_START_PATH.format(job_id=job_id)
        response = self._request("POST", where, body=body.model_dump(mode="json"))
        return _validate_model(wire_job.JobView, response, where)

    def job_cancel(self, job_id: int) -> JobView:
        """Cancel a GPU job; minutes that already ran are charged."""
        where = wire_job.JOB_CANCEL_PATH.format(job_id=job_id)
        return _validate_model(wire_job.JobView, self._request("POST", where), where)

    def job_secret_names(self) -> SecretNames:
        """Return the names of the caller's job secrets; values are never returned."""
        where = wire_job.JOB_SECRETS_PATH
        return _validate_model(wire_job.SecretNames, self._request("GET", where), where)

    def job_put_secret(self, name: str, value: str) -> None:
        """Set one of the caller's job secrets.

        Args:
          name: ``HF_TOKEN`` or ``WANDB_API_KEY``.
          value: The secret; never shown in an error.

        """
        body = _build_body(wire_job.SecretPut, f"secret {name!r}", value=value)
        try:
            self._request(
                "PUT",
                wire_job.JOB_SECRET_PATH.format(name=quote(name, safe="")),
                body=body.model_dump(mode="json"),
            )
        except ClientError as err:
            # A server may echo a rejected body back in its error text.
            raise ClientError(
                str(err).replace(value, "[redacted]"),
                status_code=err.status_code,
                code=err.code,
            ) from None

    def job_delete_secret(self, name: str) -> None:
        """Remove one of the caller's job secrets."""
        self._request(
            "DELETE",
            wire_job.JOB_SECRET_PATH.format(name=quote(name, safe="")),
        )

    # -- Jobs on a person's own host. The host fetches the code by git; the
    # server relays a read's bytes between the host and the reader and keeps none.

    def host_job_submit(self, body: HostJobSubmit) -> HostJobView:
        """Queue a job on one of the caller's hosts; sent once.

        A retry after a lost answer would queue the job twice.

        Args:
          body: The host, the command, its limits, and the pushed commit.

        Returns:
          job: The job as recorded, in state ``requested``.

        """
        where = wire_host_job.HOST_JOBS_PATH
        response = self._request(
            "POST",
            where,
            body=body.model_dump(mode="json"),
            retry_attempts=1,
        )
        return _validate_model(wire_host_job.HostJobView, response, where)

    def host_job_list(self) -> HostJobList:
        """Return the caller's host jobs, newest first."""
        where = wire_host_job.HOST_JOBS_PATH
        response = self._request("GET", where)
        return _validate_model(wire_host_job.HostJobList, response, where)

    def host_job_view(self, job_id: int) -> HostJobView:
        """Return one host job of the caller's; 404 for another's or none."""
        where = wire_host_job.HOST_JOB_PATH.format(job_id=job_id)
        response = self._request("GET", where)
        return _validate_model(wire_host_job.HostJobView, response, where)

    def host_job_cancel(self, job_id: int) -> HostJobView:
        """Stop a host job: at once if no host took it, else through its host."""
        where = wire_host_job.HOST_JOB_CANCEL_PATH.format(job_id=job_id)
        response = self._request("POST", where)
        return _validate_model(wire_host_job.HostJobView, response, where)

    def host_job_log(self, job_id: int, *, offset: int, wait: float) -> ReadReply:
        """Read a host job's log from byte ``offset``, relayed from the host.

        Args:
          job_id: The job.
          offset: The first byte wanted.
          wait: How long the host may hold for new bytes while the job runs.

        Returns:
          reply: At most 1 MiB of the log, or the host's refusal.

        """
        where = wire_host_job.HOST_JOB_LOG_PATH.format(job_id=job_id)
        return self._host_read(where, {"offset": offset, "wait": wait}, wait=wait)

    def host_job_manifest(self, job_id: int) -> ReadReply:
        """List a host job's result files with sizes and digests, or the refusal."""
        where = wire_host_job.HOST_JOB_MANIFEST_PATH.format(job_id=job_id)
        return self._host_read(where, {}, wait=0)

    def host_job_file(self, job_id: int, path: str, *, offset: int) -> ReadReply:
        """Read at most 1 MiB of one result file from ``offset``, or the refusal."""
        where = wire_host_job.HOST_JOB_FILE_PATH.format(job_id=job_id)
        return self._host_read(where, {"path": path, "offset": offset}, wait=0)

    def wait_host_work(
        self,
        host_id: uuid.UUID,
        *,
        instance: uuid.UUID,
        wait_sec: float,
    ) -> WorkOffer:
        """Hold up to ``wait_sec`` for a job to start or cancel, or a read, as the host.

        Args:
          host_id: The host's id, from joining.
          instance: The host's id, which must be the host's current one.
          wait_sec: How long the server may hold the request; the read timeout
            exceeds it, or the client would abort the very wait it asked for.

        Returns:
          offer: The work, or an offer of none when nothing came in time.

        """
        where = wire_host_job.HOST_WORK_PATH.format(host_id=host_id)
        response = self._request(
            "GET",
            where,
            params={"instance": str(instance), "wait_sec": wait_sec},
            retry_attempts=1,
            timeout=wire_sessions.held_read_timeout(wait_sec),
        )
        return _validate_model(wire_host_job.WorkOffer, response, where)

    def report_host_job(
        self,
        host_id: uuid.UUID,
        job_id: int,
        report: JobReport,
    ) -> None:
        """Report one of the host's jobs, as its host; the same report again is 204.

        Args:
          host_id: The host.
          job_id: The job.
          report: The job's new state.

        """
        self._request(
            "POST",
            wire_host_job.HOST_JOB_REPORT_PATH.format(host_id=host_id, job_id=job_id),
            body=report.model_dump(mode="json"),
        )

    def post_host_read(
        self,
        host_id: uuid.UUID,
        read_id: uuid.UUID,
        reply: ReadReply,
    ) -> None:
        """Answer a read the daemon was handed; 404 once its reader has gone.

        Args:
          host_id: The host.
          read_id: The read, as the work offer named it.
          reply: The bytes asked for, the listing, or the refusal.

        """
        self._request(
            "POST",
            wire_host_job.HOST_READ_REPLY_PATH.format(host_id=host_id, read_id=read_id),
            body=reply.model_dump(mode="json"),
        )

    def _host_read(
        self,
        where: str,
        params: Mapping[str, object],
        *,
        wait: float,
    ) -> ReadReply:
        """Send one relayed read, once: its caller decides whether to ask again."""
        # The server waits up to 10 s for the host to take the read, then the hold
        # and 15 s more for its answer.
        response = self._request(
            "GET",
            where,
            params=params,
            retry_attempts=1,
            timeout=wait + 35,
        )
        return _validate_model(wire_host_job.ReadReply, response, where)

    def _patch_field(
        self,
        target_id: uuid.UUID,
        field: str,
        op: str,
        value: object,
        *,
        actor: Inquiry.Actor,
    ) -> None:
        """Augment one list field with a PATCH ``add`` / ``sub`` op."""
        self.patch(
            _field_path(target_id, field),
            body={"op": op, "value": value, "actor": actor},
        )

    def _consume[T](
        self,
        path: str,
        *,
        scope: str,
        params: Mapping[str, object],
        timeout: float | None,
        decode: Callable[[PlainTree], T],
    ) -> T:
        """Keep a consuming read's identity until its response validates."""
        pending = (threading.get_ident(), scope)
        with self._request_count_lock:
            key = self._pending_reads.setdefault(pending, uuid.uuid4())
        result = decode(
            self._request("GET", path, params=params, timeout=timeout, change_id=key),
        )
        with self._request_count_lock:
            self._pending_reads.pop(pending, None)
        return result

    # Only the fields it names: an older server forbids one it does not know.
    def _posted_message(
        self,
        message: wire_sessions.SendMessage,
        *,
        key: uuid.UUID | None = None,
    ) -> list[uuid.UUID]:
        """Post ``message`` to ``/api/messages``; return the sessions it went to."""
        response = self._request(
            "POST",
            wire_sessions.SEND_MESSAGE_PATH,
            body=message.model_dump(mode="json", exclude_unset=True),
            change_id=key,
        )
        return _validate_model(
            wire_sessions.SendMessageResponse,
            response,
            wire_sessions.SEND_MESSAGE_PATH,
        ).delivered

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: object = None,
        params: Mapping[str, object] | None = None,
        change_id: uuid.UUID | None = None,
        retry_attempts: int = 3,
        timeout: float | None = None,
    ) -> PlainTree:
        self._check_route(method, path)
        # ``retry_attempts`` is how many tries a mutating request gets after a
        # 5xx or read timeout. Three bounds the worst-case wait (~1s) while
        # covering the common cases: one bad pool socket, one transient 502.
        # Consuming GETs supply their own key; ordinary reads need none.
        # Mint one for a mutation if the caller didn't, so every retry in this loop
        # reuses the *same* UUID and the server sees a replay rather than
        # a duplicate operation.
        with self._request_count_lock:
            self._request_count += 1
            request_index = self._request_count
        headers: dict[str, str] = {}
        if method != "GET" and change_id is None:
            change_id = uuid.uuid4()
        if change_id is not None:
            headers["Idempotency-Key"] = str(change_id)
        clean = _clean_params(params)
        for attempt in range(retry_attempts):
            try:
                response = self._http.request(
                    method,
                    path,
                    json=body,
                    params=clean,
                    headers=headers,
                    # A long-poll's read must outlast the hold it requested,
                    # or the client aborts the very wait it asked the server
                    # for. ``USE_CLIENT_DEFAULT`` keeps the transport's own
                    # timeout for every other request.
                    timeout=timeout
                    if timeout is not None
                    else httpx2.USE_CLIENT_DEFAULT,
                )
            except (
                httpx2.RemoteProtocolError,
                httpx2.ReadError,
                httpx2.ReadTimeout,
                httpx2.PoolTimeout,
            ) as err:
                self._log_transport_failure(
                    method,
                    path,
                    err,
                    request_index=request_index,
                    attempt=attempt + 1,
                )
                if attempt == retry_attempts - 1:
                    raise ClientError(f"{method} {path} failed: {err}") from err
                time.sleep(0.1 * (3.0**attempt))
                continue
            # Every other transport failure -- connect and write failures, a proxy
            # or protocol refusal -- is wrapped but not retried: a write may
            # already have reached the server, so a blind retry could duplicate
            # the operation, and a connect failure won't recover within this loop.
            # Catching the base class keeps any raw httpx2 error from escaping the
            # ClientError contract.
            except httpx2.TransportError as err:
                self._log_transport_failure(
                    method,
                    path,
                    err,
                    request_index=request_index,
                    attempt=attempt + 1,
                )
                raise ClientError(f"{method} {path} failed: {err}") from err
            if (
                response.status_code in (500, 502, 503, 504)
                and attempt < retry_attempts - 1
            ):
                time.sleep(0.1 * (3.0**attempt))
                continue
            break
        else:
            raise AssertionError("unreachable: retry_attempts >= 1")
        if response.status_code >= 400:
            raise ClientError(
                f"{method} {path} -> {response.status_code}: "
                f"{_truncate(response.text)}",
                status_code=response.status_code,
                code=_error_code(response),
            )
        if not response.content:
            return None
        # A 2xx with a non-empty but malformed body would otherwise leak a raw
        # ``json.JSONDecodeError`` (a ``ValueError``) past the ClientError
        # contract; wrap it so callers see one error type.
        try:
            return cast(PlainTree, response.json())
        except ValueError as err:
            raise ClientError(
                f"{method} {path}: malformed JSON in server response",
            ) from err

    # Checked on the root-relative path each sender holds, not in an httpx event hook:
    # a hook sees the full URL path, so a ``base_url`` mounted under a prefix would
    # match no listed template and refuse every request.
    def _check_route(self, method: str, path: str) -> None:
        """Refuse a request ``routes`` does not list, before it is sent."""
        if (
            self._routes is not None
            and listed_route(method, path, self._routes) is None
        ):
            raise ClientError(f"{method} {path} is not available to this client")

    def _log_transport_failure(
        self,
        method: str,
        path: str,
        error: httpx2.TransportError,
        *,
        request_index: int,
        attempt: int,
    ) -> None:
        """Log transport context without request bodies, queries, or tokens."""
        failure_class, failure_detail = _transport_failure(error)
        client_age_sec = time.monotonic() - self._created_at
        logger.warning(
            "event=trackinizer_transport_failure method=%s path=%s server=%s "
            "client_id=%s client_request_index=%d attempt=%d "
            "client_age_sec=%.6f failure_class=%s failure_detail=%s "
            "error_type=%s error=%s",
            method,
            path,
            self.base_url,
            self._client_id,
            request_index,
            attempt,
            client_age_sec,
            failure_class,
            failure_detail,
            type(error).__name__,
            error,
            extra={
                "event": "trackinizer_transport_failure",
                "method": method,
                "path": path,
                "server": self.base_url,
                "client_id": self._client_id,
                "client_request_index": request_index,
                "attempt": attempt,
                "client_age_sec": client_age_sec,
                "failure_class": failure_class,
                "failure_detail": failure_detail,
                "error_type": type(error).__name__,
            },
        )


# Loopback by address, not by name resolution: ``localhost`` is the one name kept, and
# ``localhost.example.com`` is someone else's host.
def _on_this_computer(host: str) -> bool:
    """Return whether ``host`` is a loopback address or ``localhost``."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# The template lives in :func:`wire.routes.inquiry_field_path`, so the client never
# spells the path itself; it only supplies the id.
def _field_path(target_id: uuid.UUID, field: str) -> str:
    """Fill in the inquiry field-route path for one inquiry."""
    return inquiry_field_path(field).format(target_id=target_id)


# ``limit`` caps how much server error text rides into a ``ClientError`` message: an
# unbounded body would balloon logs/memory and could echo a secret verbatim; a 2KB
# prefix keeps the diagnostic useful while bounding both.
def _truncate(text: str, limit: int = 2_048) -> str:
    """Return ``text`` capped at ``limit`` chars, with an ellipsis marker."""
    return text if len(text) <= limit else f"{text[:limit]}... (truncated)"


# A server response of the wrong JSON type would otherwise leak a raw ``TypeError`` when
# a caller subscripts it, past the ClientError contract.
def _error_code(response: httpx2.Response) -> str:
    """Return the structured code an error response names, or empty."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    payload_map = cast(Mapping[object, object], payload)
    # A route that answers with a coded detail nests the code there.
    detail = payload_map.get("detail")
    code = payload_map.get("code") or (
        cast(Mapping[object, object], detail).get("code")
        if isinstance(detail, dict)
        else None
    )
    return code if isinstance(code, str) else ""


@dataclass(slots=True, kw_only=True)
class _Shared:
    """A response two threads share: a reader reads it, its owner ends it.

    A socket closed under another thread's read frees its number to the next one
    opened: glibc's netlink socket took it in production, and every name lookup after
    hung. So whichever of the two is last out of a read closes the socket, and no read
    starts once the owner ended the stream. The owner never waits on a read: one its
    wake missed returns only at the read timeout, which each keep-alive restarts.
    """

    response: httpx2.Response
    reading: threading.Lock = field(default_factory=threading.Lock)
    """Held by the reader while it is in a read."""

    ended: threading.Event = field(default_factory=threading.Event)
    """Set once the owner ended the stream."""

    # Marked ended first, so the read the wake breaks reads as the end it is, not a
    # failure. The wake reaches the stream's own socket alone: it is never pooled
    # (``Connection: close``), so no other request holds it.
    def end(self) -> None:
        """Close the stream now if no read is in it; else wake the read, which closes it."""
        self.ended.set()
        if self.reading.acquire(blocking=False):
            try:
                self.response.close()
            finally:
                self.reading.release()
        else:
            _wake_reader(self.response)

    # A line at a time, a keep-alive's included: a read the wake missed then ends at
    # the next keep-alive, where one frame's read went on past every keep-alive.
    def lines(self) -> Iterator[str]:
        """Yield the stream's lines, each read under ``reading``, until it ends.

        Yields:
          line: Each line of the stream, a keep-alive's included.

        """
        lines = _lines(self.response)
        while True:
            with self.reading:
                line = None if self.ended.is_set() else self._next(lines)
                if self.ended.is_set():
                    self.response.close()
            if line is None:
                return
            yield line

    # The wake breaks the read it ends: a half-read chunk, or over TLS ``Broken pipe``,
    # as the gateway logged for each stream it stopped watching.
    def _next(self, lines: Iterator[str]) -> str | None:
        """Return the next line; ``None`` at the end, or the end its owner asked for."""
        try:
            return next(lines, None)
        except httpx2.TransportError:
            if self.ended.is_set():
                return None
            raise


def _line_frames(stream: _Shared, *, where: str) -> Iterator[ViewerFrame]:
    """Yield the stream's frames until it ends; close it if its owner ended it mid-read."""
    frames = pydantic.TypeAdapter(wire_session_relay.ViewerFrame)
    try:
        for data in _sse_data(stream.lines()):
            yield frames.validate_json(data)
    except httpx2.TransportError as error:
        raise ClientError(f"GET {where} failed: {error}") from error
    except pydantic.ValidationError as error:
        raise ClientError(f"{where} returned a malformed payload: {error}") from error


@runtime_checkable
class _NetworkStream(Protocol):
    """The part of an httpcore network stream that names its socket."""

    def get_extra_info(self, info: str) -> object:
        """Return the stream's ``info``, such as its ``socket``."""
        ...


# Closing a socket does not wake a recv another thread is blocked in: a reader on a
# worker thread waited out the 62.5 s read timeout, and its owner with it, joining
# that reader. A shutdown wakes it with the end of the stream; a socket the stream
# closed already refuses one.
def _wake_reader(response: httpx2.Response) -> None:
    """Shut down the socket under ``response`` so a read blocked on it returns."""
    stream = response.extensions.get("network_stream")
    sock = (
        stream.get_extra_info("socket") if isinstance(stream, _NetworkStream) else None
    )
    if isinstance(sock, socket.socket):
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)


# Not ``response.iter_lines()``: httpx2 2.18 caps a line at 1 MiB, and one record is
# a line however long it is, so the nightly export failed (2026-12-17). Nor does it
# split where ``str.splitlines`` would: the server writes JSON with ``ensure_ascii``
# off, so a record's U+2028 or U+0085 arrives raw, and only ``\n`` ends a line.
def _lines(response: httpx2.Response) -> Iterator[str]:
    r"""Yield each line of ``response`` as it arrives, without its ``\n`` or ``\r\n``."""
    pending = ""
    for text in response.iter_text():
        *done, pending = (pending + text).split("\n")
        yield from (line.removesuffix("\r") for line in done)
    if pending:
        yield pending.removesuffix("\r")


def _sse_data(lines: Iterator[str]) -> Iterator[str]:
    """Yield the data of each unnamed server-sent event in ``lines``."""
    # A named event is the keep-alive, which carries nothing; a comment has no field.
    named = False  # pragma: no mutate[truthiness] -- Only truth matters.
    for line in lines:
        if line.startswith("event:"):
            named = True
        elif not line:
            named = False  # pragma: no mutate[truthiness] -- Only truth matters.
        elif line.startswith("data:") and not named:
            yield line.removeprefix("data:").strip()


def _require_mapping(payload: object, where: str) -> Mapping[str, PlainTree]:
    """Return ``payload`` as a mapping, or raise a wrapped ``ClientError``."""
    if not isinstance(payload, Mapping):
        raise ClientError(f"{where} returned a malformed payload: {payload!r}")
    return cast(Mapping[str, PlainTree], payload)


def _require_list(payload: object, where: str) -> list[PlainTree]:
    """Return ``payload`` as a list, or raise a wrapped ``ClientError``."""
    if not isinstance(payload, list):
        raise ClientError(f"{where} returned a malformed payload: {payload!r}")
    return cast(list[PlainTree], payload)


def _require_field(payload: object, field: str, where: str) -> object:
    """Return ``payload[field]``, wrapping a missing key or wrong type."""
    mapping = _require_mapping(payload, where)
    if field not in mapping:
        raise ClientError(f"{where} returned a malformed payload: missing {field!r}")
    return mapping[field]


def _require_uuid(value: object, where: str) -> uuid.UUID:
    """Parse ``value`` into a ``UUID``, wrapping a bad value as ``ClientError``."""
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as err:
        raise ClientError(f"{where} returned a malformed id {value!r}: {err}") from err


# A malformed session-route response would otherwise leak a raw
# ``pydantic.ValidationError`` past the ClientError contract. A field the model does
# not know is ignored at any depth, whatever the model's own ``extra``: a model forbids
# one so that the server refuses it in a request, but a server newer than this client
# adds fields to its answers, and trackinizer 0.1.8's host refused every terminal wait
# once the server added ``canvas``.
def _validate_model[M: pydantic.BaseModel](
    model: type[M],
    response: object,
    where: str,
) -> M:
    """Validate ``response`` into ``model``, wrapping pydantic errors."""
    try:
        return model.model_validate(response, extra="ignore")
    except pydantic.ValidationError as err:
        raise ClientError(f"{where} returned a malformed payload: {err}") from err


def _build_body[M: pydantic.BaseModel](
    model: type[M],
    what: str,
    **fields: object,
) -> M:
    """Build a request body, or raise a ``ClientError`` that never quotes a field."""
    try:
        return model.model_validate(fields)
    except pydantic.ValidationError as err:
        # Not chained: only the field and the rule are shown, never the input. A
        # model validator's error names no field, so its ``loc`` is empty.
        problems = "; ".join(
            f"{e['loc'][0]}: {e['msg']}" if e["loc"] else e["msg"] for e in err.errors()
        )
        raise ClientError(f"{what} {problems}") from None


def _validate_secret_model[M: pydantic.BaseModel](
    model: type[M],
    response: object,
    where: str,
) -> M:
    """Validate as ``_validate_model``, but an error never quotes the payload."""
    try:
        return model.model_validate(response, extra="ignore")
    except pydantic.ValidationError:
        raise ClientError(f"{where} returned a malformed payload") from None


# A sequence-valued entry emits one repeated query param per element (``filter`` is the
# current consumer), with empty elements dropped just like empty scalars. Returns a
# tuple of ``(key, value)`` pairs, which matches httpx2's ``QueryParams`` signature
# without an unsafe cast.
def _clean_params(
    params: Mapping[str, object] | None,
) -> tuple[tuple[str, str], ...] | None:
    """Drop ``None`` and empty values, stringifying the rest for httpx2."""
    out: list[tuple[str, str]] = []
    for key, value in (params or {}).items():
        if value is None or value == "":
            continue
        if isinstance(value, (list, tuple)):
            for item in cast(Sequence[object], value):
                if item is None or item == "":
                    continue
                out.append((key, str(item)))
        else:
            out.append((key, str(value)))
    return tuple(out) or None


def _transport_failure(error: httpx2.TransportError) -> tuple[str, str]:
    """Return stable coarse and detailed transport classifications."""
    message = str(error).casefold()
    if isinstance(error, httpx2.ConnectTimeout):
        detail = (
            "tls_handshake_timeout"
            if "handshake operation timed out" in message
            else "connect_timeout"
        )
        return "connect_timeout", detail
    if isinstance(error, httpx2.ConnectError):
        if "connection refused" in message:
            return "connect_error", "connection_refused"
        if "connection reset" in message:
            return "connect_error", "connection_reset"
        return "connect_error", "connect_error"
    if isinstance(error, httpx2.ReadTimeout):
        return "read_timeout", "read_timeout"
    if isinstance(error, httpx2.ReadError):
        return "read_error", "read_error"
    if isinstance(error, httpx2.WriteTimeout):
        return "write_timeout", "write_timeout"
    if isinstance(error, httpx2.WriteError):
        return "write_error", "write_error"
    if isinstance(error, httpx2.PoolTimeout):
        return "pool_timeout", "pool_timeout"
    if isinstance(error, httpx2.RemoteProtocolError):
        return "remote_protocol_error", "remote_protocol_error"
    return "transport_error", "transport_error"
