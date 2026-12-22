"""FastAPI app, lifespan, and exception handlers."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Final, cast
from urllib.parse import quote
from uuid import UUID, uuid4

import asyncio
import logging
import os
import time

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.types import Send
from treekle import from_plain

import asyncpg

from trackinizer.addons.addon import ServerContext
from trackinizer.addons.deployment import Deployment, supervise
from trackinizer.lib.postgres import PoolAcquireTimeoutError
from trackinizer.server.access_policy import AccessDeniedError
from trackinizer.server.api import (
    addons_routes,
    admin_routes,
    auth_routes,
    code_routes,
    daemon_routes,
    device_routes,
    edge,
    edit,
    export_routes,
    host_runs_routes,
    hosts_routes,
    locks,
    logout_routes,
    meta_routes,
    metrics_routes,
    query,
    reports_routes,
    service_account_routes,
    session_audience_routes,
    session_ir_routes,
    session_list_routes,
    session_relay_routes,
    sessions_routes,
    submit,
    terminal_routes,
    tool_routes,
    variables_routes,
)
from trackinizer.server.api._deps import (
    host_changes,
    host_closed,
    host_idle_sec,
    session_relay,
    terminal_relay,
    tool_relay,
)
from trackinizer.server.api.addons_routes import app_deployment
from trackinizer.server.api.daemon_routes import HostPresence
from trackinizer.server.api.idempotency import ChangeIdMiddleware
from trackinizer.server.api.session_relay_routes import ProcessKeySweep
from trackinizer.server.auth import seed_no_auth_user
from trackinizer.server.authority_sweep import authority_sweep_loop
from trackinizer.server.config import Config, ConfigError, build_engine
from trackinizer.server.secrets import parse_secrets
from trackinizer.server.service_keys import ensure_service_keys
from trackinizer.server.session_reaper import session_reaper_loop
from trackinizer.server.store.core import Store
from trackinizer.server.terminals import sweep_loop
from trackinizer.server.visuals.catalog import default_canvas
from trackinizer.types.errors import (
    ChatDeletedError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from trackinizer.wire.wire_daemon import JOIN_PATH
from trackinizer.wire.wire_variables import VARIABLES_PATH


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from starlette.types import ASGIApp, Message, Receive, Scope

    from trackinizer.server.secrets import SecretSchemes


_logger = logging.getLogger(__name__)


__all__ = [
    "ROUTERS",
    "RequestLoggingMiddleware",
    "access_denied_handler",
    "app",
    "check_violation_handler",
    "conflict_handler",
    "fk_violation_handler",
    "lifespan",
    "lock_not_available_handler",
    "not_found_handler",
    "pool_acquire_timeout_handler",
    "query_canceled_handler",
    "request_validation_handler",
    "unique_violation_handler",
    "validation_handler",
]


class RequestLoggingMiddleware:
    """Correlate and time every HTTP request without buffering responses."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Apply to the input."""
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        span = _RequestLogSpan.from_scope(scope, send=send)
        try:
            await self._app(scope, receive, span.send)
        except asyncio.CancelledError:
            span.log(outcome="cancelled", error_type="CancelledError")
            raise
        except BaseException as error:
            span.log(outcome="failure", error_type=type(error).__name__)
            raise
        else:
            span.log(outcome=_http_outcome(span.status_code))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Open the engine, build the ``Store``, and apply the schema for the app's lifetime.

    Args:
      app: FastAPI application instance.

    Yields:
      nothing: Yields control after startup, resumes on shutdown.

    """
    config: object = getattr(app.state, "config", None)
    if not isinstance(config, Config):
        config = Config.from_env()
    if config.auth_disabled:
        # ``--no-auth`` / ``TRACKINIZER_NO_AUTH`` collapses every request to a
        # synthetic admin -- anyone who can reach the port can edit everything.
        # It exists only for ephemeral local demos, so a server that reaches
        # the lifespan with it set must announce it loudly (API-47).
        _logger.critical(
            "AUTH IS DISABLED: every request resolves to a synthetic admin. "
            "This is for local demos only -- never expose this server to an "
            "untrusted network.",
        )
    # Parsed before the engine opens, so a mistyped backend stops the boot early.
    # A deployment that ships further backends sets ``state.secret_schemes``.
    attached: object = getattr(app.state, "secret_schemes", None)
    if attached is None:
        app.state.secrets = parse_secrets(config.secrets)
    elif isinstance(attached, Mapping):
        app.state.secrets = parse_secrets(
            config.secrets,
            schemes=cast("SecretSchemes", attached),
        )
    else:
        raise ConfigError("state.secret_schemes must map a scheme name to a factory")
    async with build_engine(config) as engine:
        app.state.engine = engine
        app.state.access_policy = app_deployment(app).access_policy
        app.state.agent_policy = app_deployment(app).agent_policy
        app.state.vector_search = app_deployment(app).vector_search
        app.state.store = Store(engine, access_policy=app.state.access_policy)
        # Keep the resolved config on app.state so the session-cookie path in
        # current_user, and any sign-in routes, can read the signing secret.
        # main() mounts the SPA separately.
        app.state.config = config
        await app.state.store.bootstrap(
            addon_migrations=app_deployment(app).migrations(),
        )
        if config.auth_disabled:
            # The synthetic no-auth principal must exist as an active user so
            # its submits pass the account-attribution gate; seed it here, once
            # the schema is in place.
            async with engine.acquire() as conn:
                await seed_no_auth_user(conn, policy=app.state.access_policy)
        if config.service_keys is not None:
            # The service accounts the deployment names, and their one live key each.
            async with engine.acquire() as conn:
                await ensure_service_keys(
                    conn,
                    keys=config.service_keys,
                    policy=app.state.access_policy,
                )
        tasks: list[asyncio.Task[None]] = []
        try:
            # Authority sweep: recomputes the derived load-bearing (PageRank)
            # columns off the request path, coalescing edge-change bursts.
            tasks.append(asyncio.create_task(authority_sweep_loop(app.state.store)))
            # Session reaper: closes sessions whose run went silent (killed, host
            # crashed), so a dead agent stops showing as live.
            tasks.append(asyncio.create_task(session_reaper_loop(app.state.store)))
            tasks.append(asyncio.create_task(sweep_loop(terminal_relay(app))))
            tasks.append(
                asyncio.create_task(
                    sweep_loop(
                        HostPresence(
                            engine=engine,
                            changes=host_changes(app),
                            terminals=terminal_relay(app),
                        ),
                        interval_sec=5.0,
                    ),
                ),
            )
            tasks.append(
                asyncio.create_task(
                    sweep_loop(tool_relay(app), interval_sec=config.tool_sweep_sec),
                ),
            )
            tasks.append(
                asyncio.create_task(
                    sweep_loop(
                        ProcessKeySweep(
                            relay=session_relay(app),
                            store=app.state.store,
                        ),
                    ),
                ),
            )
            tasks.extend(
                _start_addon_services(
                    app_deployment(app),
                    context=ServerContext(
                        store=app.state.store,
                        host_idle_sec=partial(host_idle_sec, app),
                        hosts_changed=host_changes(app).bump,
                        host_closed=partial(host_closed, app),
                    ),
                ),
            )
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task, outcome in zip(
                tasks,
                await asyncio.gather(*tasks, return_exceptions=True),
                strict=True,
            ):
                if isinstance(outcome, Exception):
                    _logger.error(
                        "background task %s failed",
                        task.get_name(),
                        exc_info=outcome,
                    )
        # Bracket the engine teardown so an operator (and the shutdown-latency
        # investigation) can see where time goes: a gap BEFORE this line is
        # uvicorn draining in-flight connections; a gap until "engine closed"
        # is the engine/PGlite teardown itself. info-level so it lands in the
        # server log alongside uvicorn's own "Shutting down" lines.
        _logger.info("shutdown: closing engine")
    _logger.info("shutdown: engine closed")


# Each addon service is supervised on its own: a crash is logged and the service
# restarted with backoff, so a failing addon never takes the API down with it.
def _start_addon_services(
    deployment: Deployment,
    context: ServerContext,
) -> list[asyncio.Task[None]]:
    """Start every server service of ``deployment``; return their tasks."""
    return [
        asyncio.create_task(
            supervise(f"{name}.{service.name}", run=partial(service.run, context)),
        )
        for name, manifest in deployment.manifests.items()
        for service in manifest.server_services
    ]


# Every public route module's router, in inclusion order. ``_build_app`` includes
# them, and the web app's schema dump builds its own app from the same tuple rather
# than copying the module-level ``app``, which tests reconfigure.
ROUTERS: Final = (
    addons_routes.router,
    admin_routes.router,
    auth_routes.router,
    code_routes.router,
    device_routes.router,
    session_list_routes.router,
    edge.router,
    edit.router,
    export_routes.router,
    locks.router,
    logout_routes.router,
    daemon_routes.router,
    host_runs_routes.router,
    hosts_routes.router,
    meta_routes.router,
    metrics_routes.router,
    query.router,
    reports_routes.router,
    service_account_routes.router,
    session_audience_routes.router,
    session_ir_routes.router,
    session_relay_routes.router,
    sessions_routes.router,
    submit.router,
    terminal_routes.router,
    tool_routes.router,
    variables_routes.router,
)


def _build_app() -> FastAPI:
    """Assemble the application: middleware, then every route module's router."""
    built = bare_app()
    for router in ROUTERS:
        built.include_router(router)
    return built


def bare_app() -> FastAPI:
    """Return the application's middleware, error handling and state, with no routes.

    Serving an addon's routers on it, as ``attach_deployment`` mounts them, answers
    them as the whole server does: FastAPI readies each route the first time a
    request is matched past it, ~1.7 ms for each of the core routes before them.

    Returns:
      app: The application without a router.

    """
    # No public /docs or /redoc, and the schema is read signed in (`meta_routes`): this
    # server is reachable from the internet, and its full route map need not be.
    built = FastAPI(
        title="Trackinizer",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    built.add_middleware(ChangeIdMiddleware)
    built.add_middleware(RequestLoggingMiddleware)
    built.exception_handler(ConflictError)(conflict_handler)
    built.exception_handler(AccessDeniedError)(access_denied_handler)
    built.exception_handler(ChatDeletedError)(chat_deleted_handler)
    built.exception_handler(ValidationError)(validation_handler)
    built.exception_handler(RequestValidationError)(request_validation_handler)
    built.exception_handler(NotFoundError)(not_found_handler)
    built.exception_handler(asyncpg.ForeignKeyViolationError)(fk_violation_handler)
    built.exception_handler(asyncpg.CheckViolationError)(check_violation_handler)
    built.exception_handler(asyncpg.DataError)(data_error_handler)
    built.exception_handler(asyncpg.UniqueViolationError)(unique_violation_handler)
    built.exception_handler(asyncpg.QueryCanceledError)(query_canceled_handler)
    built.exception_handler(asyncpg.LockNotAvailableError)(lock_not_available_handler)
    built.exception_handler(PoolAcquireTimeoutError)(pool_acquire_timeout_handler)
    # The visual routes read the catalog from ``app.state.visual_catalog``, so it
    # is set on every app; ``attach_deployment`` swaps in a configured one.
    built.state.deployment = Deployment.Config().make()
    built.state.visual_catalog = default_canvas()
    return built


def _request_id_from_scope(scope: Scope) -> str:
    raw_headers = cast(list[tuple[bytes, bytes]], scope.get("headers", []))
    raw = next(
        (
            value.decode("ascii", errors="ignore")
            for name, value in raw_headers
            if name.lower() == b"x-request-id"
        ),
        "",
    )
    try:
        return str(UUID(raw))
    except ValueError:
        return str(uuid4())


@dataclass(slots=True, kw_only=True)
class _RequestLogSpan:
    downstream: Send
    request_id: str
    method: str
    path: str
    started: float
    status_code: int = 0
    response_start_sec: float = 0.0
    logged: bool = False

    @classmethod
    def from_scope(cls, scope: Scope, *, send: Send) -> _RequestLogSpan:
        request_id = _request_id_from_scope(scope)
        state = cast(dict[str, object], scope.setdefault("state", {}))
        state["request_id"] = request_id
        return cls(
            downstream=send,
            request_id=request_id,
            method=cast(str, scope.get("method", "")),
            path=cast(str, scope.get("path", "")),
            started=time.perf_counter(),
        )

    async def send(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            # ASGI's typed message union exposes status as Any here.
            status = cast(object, message["status"])
            self.status_code = from_plain(status, int)
            self.response_start_sec = time.perf_counter() - self.started
            headers = list(cast(list[tuple[bytes, bytes]], message.get("headers", [])))
            headers = [
                (name, value)
                for name, value in headers
                if name.lower() != b"x-request-id"
            ]
            headers.append((b"x-request-id", self.request_id.encode("ascii")))
            message["headers"] = headers
        await self.downstream(message)

    def log(self, *, outcome: str, error_type: str = "") -> None:
        if self.logged:
            return
        self.logged = True
        duration_sec = time.perf_counter() - self.started
        # Percent-encode what the client sent, as uvicorn's access log does:
        # decoded, a newline in it forges a whole log line and a space forges a
        # field, from any request, authenticated or not (S6-06).
        method = quote(self.method)
        path = quote(self.path)
        # A failure is logged at WARNING, the level a deployment that keeps its
        # logs small runs at, with the request id the web app shows beside the
        # error, so a user's report finds this line. Every other request stays
        # INFO: a line per request is volume such a deployment turns off.
        _logger.log(
            logging.WARNING if outcome == "failure" else logging.INFO,
            "event=trackinizer_request_completed stage=http_request "
            "outcome=%s method=%s path=%s status_code=%d "
            "response_start_sec=%.6f duration_sec=%.6f request_id=%s "
            "worker_pid=%d error_type=%s",
            outcome,
            method,
            path,
            self.status_code,
            self.response_start_sec,
            duration_sec,
            self.request_id,
            os.getpid(),
            error_type,
            extra={
                "event": "trackinizer_request_completed",
                "stage": "http_request",
                "outcome": outcome,
                "method": method,
                "path": path,
                "status_code": self.status_code,
                "response_start_sec": self.response_start_sec,
                "duration_sec": duration_sec,
                "request_id": self.request_id,
                "worker_pid": os.getpid(),
                "error_type": error_type,
            },
        )


def _http_outcome(status_code: int) -> str:
    if status_code < 400:
        return "success"
    if status_code < 500:
        return "rejected"
    return "failure"


async def conflict_handler(request: Request, exc: ConflictError) -> JSONResponse:
    """Translate a ``ConflictError`` into HTTP 409."""
    del request
    return JSONResponse(status_code=409, content={"detail": str(exc), "code": exc.code})


async def access_denied_handler(
    request: Request,
    exc: AccessDeniedError,
) -> JSONResponse:
    """Translate the access policy's refusal into HTTP 403."""
    del request
    return JSONResponse(status_code=403, content={"detail": str(exc)})


async def chat_deleted_handler(request: Request, exc: ChatDeletedError) -> JSONResponse:
    """Translate a ``ChatDeletedError`` into HTTP 410 ``chat_deleted``.

    Args:
      request: FastAPI Request object (unused).
      exc: The refusal, whose text is the readable message.

    Returns:
      response: JSON response with 410 status and the code and message.

    """
    del request
    return JSONResponse(
        status_code=410,
        content={"detail": {"code": exc.code, "message": str(exc)}},
    )


async def validation_handler(request: Request, exc: ValidationError) -> JSONResponse:
    """Translate a ``ValidationError`` into HTTP 422 (Unprocessable Content).

    A malformed request -- semantically invalid on its own terms (per RFC 9110
    422) -- distinct from a ``ConflictError`` (409) clash with existing state.

    Args:
      request: FastAPI Request object (unused).
      exc: ValidationError with detail and code fields.

    Returns:
      response: JSON response with 422 status, detail, and code.

    """
    del request
    return JSONResponse(status_code=422, content={"detail": str(exc), "code": exc.code})


async def request_validation_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Answer 422 for a body or parameter that fails its model.

    FastAPI's default answer echoes the rejected input in each error. Under
    ``/api/variables`` that input can be a secret's value, and on the host join
    route it is an enrollment token, so the answer there names only each error's
    type, location and message. An unexpected body key is also the rejected input,
    so its location names the field as ``extra``. The route is the matched one, not
    the URL, which a path prefix changes. An input that JSON cannot carry back, such
    as the ``Infinity`` Python's encoder writes, is dropped the same way on any route.

    Args:
      request: FastAPI Request object.
      exc: The validation failure, with the rejected input in each error.

    Returns:
      response: JSON response with 422 status and the errors.

    """
    route = request.scope.get("route")
    if not (
        isinstance(route, APIRoute)
        and (route.path.startswith(VARIABLES_PATH) or route.path == JOIN_PATH)
    ):
        # Rendering refuses a non-finite number with ValueError, which would make
        # the refusal of a bad body a 500.
        with suppress(ValueError):
            return await request_validation_exception_handler(request, exc)
    errors = from_plain(exc.errors(), list[dict[str, object]])
    return JSONResponse(
        status_code=422,
        content={
            "detail": [
                {
                    "type": error["type"],
                    "loc": _redacted_location(error),
                    "msg": error["msg"],
                }
                for error in errors
            ],
        },
    )


async def not_found_handler(request: Request, exc: NotFoundError) -> JSONResponse:
    """Translate a ``NotFoundError`` into HTTP 404.

    ``NotFoundError`` subclasses ``ConflictError``; FastAPI dispatches to
    the most specific registered handler, so a not-found mutation gets 404
    while a genuine state clash still falls through to 409.

    Args:
      request: FastAPI Request object (unused).
      exc: NotFoundError with detail and code fields.

    Returns:
      response: JSON response with 404 status, detail, and code.

    """
    del request
    return JSONResponse(status_code=404, content={"detail": str(exc), "code": exc.code})


async def fk_violation_handler(
    request: Request,
    exc: asyncpg.ForeignKeyViolationError,
) -> JSONResponse:
    """Translate a foreign-key violation (bogus edge target id) into HTTP 409.

    Without this, the violation leaks as a raw asyncpg exception and
    surfaces as 500, leaving the client unable to tell a server bug from
    a bad reference. ``exc.detail`` is dropped: it names internal columns /
    constraints (``Key (from_id)=(...) is not present``), which must not
    reach the client (REV-OPUS-03). The generic message is enough for the
    caller to know the reference was bad; the log keeps the cause
    (:func:`_log_refused`).

    Args:
      request: FastAPI Request object, for its request id.
      exc: ForeignKeyViolationError from asyncpg.

    Returns:
      response: JSON response with 409 status and generic detail message.

    """
    _log_refused(request, exc, status_code=409)
    return JSONResponse(
        status_code=409,
        content={"detail": "A related record is missing or still in use."},
    )


async def check_violation_handler(
    request: Request,
    exc: asyncpg.CheckViolationError,
) -> JSONResponse:
    """Translate a schema CHECK violation into HTTP 409.

    These come from the per-kind CHECK constraints on ``inquiries`` and
    the kind-vs-column gates on ``change_log``: the client supplied a
    value the database refused, which is a client error, not a server bug.
    ``exc.detail`` is dropped: it names the violated constraint / column,
    internal schema detail the client must not see (REV-OPUS-03); the log
    keeps the cause (:func:`_log_refused`).

    Args:
      request: FastAPI Request object, for its request id.
      exc: CheckViolationError from asyncpg.

    Returns:
      response: JSON response with 409 status and generic detail message.

    """
    _log_refused(request, exc, status_code=409)
    return JSONResponse(
        status_code=409,
        content={"detail": "Check the values and try again."},
    )


async def data_error_handler(request: Request, exc: asyncpg.DataError) -> JSONResponse:
    """Translate a value the database cannot store into HTTP 422.

    SQLSTATE class 22 is the data itself: a NUL byte in text, a number out of
    range, a malformed timestamp. A resend fails the same way, so as a 500 it read
    as an outage, and an uploader retried it forever. The message can quote the
    value, which may be a secret, so only the SQLSTATE is returned, and the log
    keeps the column it came for (:func:`_log_refused`).

    Args:
      request: FastAPI Request object, for its request id.
      exc: The DataError from asyncpg, read for its SQLSTATE and its names.

    Returns:
      response: JSON response with 422 status, a generic detail and a code.

    """
    _log_refused(request, exc, status_code=422)
    return JSONResponse(
        status_code=422,
        content={
            "detail": f"A value could not be saved (SQLSTATE {exc.sqlstate}).",
            "code": "unstorable_value",
        },
    )


async def unique_violation_handler(
    request: Request,
    exc: asyncpg.UniqueViolationError,
) -> JSONResponse:
    """Translate a unique-constraint violation into HTTP 409.

    ``exc.detail`` is dropped: it names the conflicting key / column
    values, internal detail the client must not see (REV-OPUS-03); the log
    keeps the cause (:func:`_log_refused`).

    Args:
      request: FastAPI Request object, for its request id.
      exc: UniqueViolationError from asyncpg.

    Returns:
      response: JSON response with 409 status and generic detail message.

    """
    _log_refused(request, exc, status_code=409)
    return JSONResponse(
        status_code=409,
        content={"detail": "This entry already exists."},
    )


async def query_canceled_handler(
    request: Request,
    exc: asyncpg.QueryCanceledError,
) -> JSONResponse:
    """Translate an uncaught Postgres statement cancellation into HTTP 504.

    Routes with caller-supplied filters wrap their query in
    :func:`~trackinizer.server.api._regex_guard.regex_failures_as_400`,
    which maps timeouts to 400. Any other query hitting the server's default
    ``statement_timeout`` lands here as 504 instead of leaking as a 500.

    Args:
      request: FastAPI Request object (unused).
      exc: QueryCanceledError from asyncpg (unused).

    Returns:
      response: JSON response with 504 status.

    """
    del request, exc
    return JSONResponse(
        status_code=504,
        content={"detail": "The request timed out. Try again."},
    )


async def lock_not_available_handler(
    request: Request,
    exc: asyncpg.LockNotAvailableError,
) -> JSONResponse:
    """Translate a Postgres ``lock_timeout`` failure into HTTP 503.

    Args:
      request: FastAPI Request object (unused).
      exc: LockNotAvailableError from asyncpg (unused).

    Returns:
      response: JSON response with 503 status and Retry-After header.

    """
    del request, exc
    return JSONResponse(
        status_code=503,
        content={"detail": "The server is busy. Try again in a moment."},
        headers={"Retry-After": "2"},
    )


async def pool_acquire_timeout_handler(
    request: Request,
    exc: PoolAcquireTimeoutError,
) -> JSONResponse:
    """Translate Postgres pool saturation into HTTP 503 instead of hanging.

    Args:
      request: FastAPI Request object (unused).
      exc: PoolAcquireTimeoutError from PostgresEngine.acquire (unused).

    Returns:
      response: JSON response with 503 status and Retry-After header.

    """
    del request, exc
    return JSONResponse(
        status_code=503,
        content={"detail": "The server is busy. Try again in a moment."},
        headers={"Retry-After": "2"},
    )


def _redacted_location(error: dict[str, object]) -> list[str | int]:
    """Return an error's location, without the client's key for an extra field."""
    location = from_plain(error["loc"], list[str | int])
    if error["type"] == "extra_forbidden":
        return [*location[:-1], "extra"]
    return location


# A refused write answers 4xx, which the request's own line logs at INFO, below what
# production keeps; this line, at WARNING, keeps the cause the answer hides. Never
# its message or detail, which quote the row's values.
def _log_refused(
    request: Request,
    exc: asyncpg.PostgresError,
    *,
    status_code: int,
) -> None:
    """Log what the database refused, by request id, naming the schema, not values."""
    fields = {
        "request_id": str(getattr(request.state, "request_id", "")),
        "status_code": status_code,
        "sqlstate": exc.sqlstate,
        "error_type": type(exc).__name__,
        "schema": exc.schema_name,
        "table": exc.table_name,
        "column": exc.column_name,
        "constraint": exc.constraint_name,
    }
    _logger.warning(
        "event=trackinizer_database_refused request_id=%s status_code=%s sqlstate=%s "
        "error_type=%s schema=%s table=%s column=%s constraint=%s",
        *fields.values(),
        extra={"event": "trackinizer_database_refused", **fields},
    )


app = _build_app()
