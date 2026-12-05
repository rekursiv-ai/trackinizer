"""Guard that every mutating route asks the access policy or names the rule that owns it.

Each POST, PUT, PATCH or DELETE route the server serves either asks the policy
whether the caller may write its row (its handler calls ``checked_row_writes`` or
``check_row_write``), or is named in ``_NOT_ASKED`` with why it does not: ``core``,
a core rule that owns the decision, named with where it lives (paths relative to
``trackinizer/server``); ``create``, it files a new row, whose grants the
store's ``on_create`` records; or ``read``, it writes nothing and its body is a
query. A new route fails here until someone decides which, and a named route that
starts asking the policy fails too: a route has one rule, never two.

An addon's routes are its own and mount only with it; they are not scanned here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal, cast

import ast
import inspect
import textwrap

from fastapi import APIRouter
from fastapi.routing import APIRoute

from trackinizer.server import web
from trackinizer.server.api.app import app
from trackinizer.server.api.code_routes import code_missing_route
from trackinizer.server.api.edge import create_edge_route
from trackinizer.server.route_iter import iter_api_routes


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


type _Why = Literal["core", "create", "read"]

_ADMIN: Final = "admin role, require_role('admin') (auth.py:540); no policy resource"

_NOT_ASKED: Final[dict[tuple[str, str], tuple[_Why, str]]] = {
    ("PUT", "/api/admin/users/{user_id}/role"): ("core", _ADMIN),
    ("POST", "/api/admin/users/{user_id}/disable"): ("core", _ADMIN),
    ("POST", "/api/admin/users/{user_id}/enable"): ("core", _ADMIN),
    ("DELETE", "/api/admin/users/{user_id}/preferences"): ("core", _ADMIN),
    ("DELETE", "/api/admin/users/{user_id}"): ("core", _ADMIN),
    ("POST", "/api/admin/allowlist"): ("core", _ADMIN),
    ("PUT", "/api/admin/allowlist/{email_or_pattern}/role"): ("core", _ADMIN),
    ("DELETE", "/api/admin/allowlist/{email_or_pattern}"): ("core", _ADMIN),
    ("POST", "/api/admin/service-accounts"): ("core", _ADMIN),
    ("POST", "/api/admin/service-accounts/{user_id}/tokens"): ("core", _ADMIN),
    ("POST", "/api/admin/service-accounts/{user_id}/tokens/{key_id}/revoke"): (
        "core",
        _ADMIN,
    ),
    ("PUT", "/api/hosts/{name}"): ("core", _ADMIN),
    ("PATCH", "/api/hosts/{name}/labels"): ("core", _ADMIN),
    ("DELETE", "/api/hosts/{name}"): ("core", _ADMIN),
    ("PUT", "/api/variables/{name:path}"): ("core", _ADMIN),
    ("DELETE", "/api/variables/{name:path}"): ("core", _ADMIN),
    ("PATCH", "/api/me/preferences"): (
        "core",
        "the caller's own preferences, current_user (auth.py:397)",
    ),
    ("POST", "/api/me/tokens"): (
        "core",
        "a key for the caller alone, current_human (auth.py:559)",
    ),
    ("POST", "/api/me/tokens/{key_id}/revoke"): (
        "core",
        "the caller's own key, key_within_caller (auth.py:691)",
    ),
    ("PUT", "/api/me/tokens/{key_id}/role"): (
        "core",
        "the caller's own key, key_within_caller (auth.py:691)",
    ),
    ("POST", "/auth/device/code"): (
        "core",
        "device sign-in: a code for an unauthenticated device (api/device_routes.py)",
    ),
    ("POST", "/auth/device/token"): (
        "core",
        "device sign-in: the device redeems its own code (api/device_routes.py)",
    ),
    ("POST", "/auth/device/lookup"): (
        "core",
        "device sign-in: the signed-in user reads a code (api/device_routes.py)",
    ),
    ("POST", "/auth/device/approve"): (
        "core",
        "device sign-in: approves for the caller, claim_host (api/daemon_routes.py:471)",
    ),
    ("POST", "/auth/device/deny"): (
        "core",
        "device sign-in: the signed-in user denies a code (api/device_routes.py)",
    ),
    ("POST", "/auth/logout"): (
        "core",
        "the caller's own sign-in cookie, same origin (api/_origin.py:39)",
    ),
    ("POST", "/api/code/blobs/missing"): (
        "core",
        "blobs keyed by owner, caller or staff, _require_owner (api/code_routes.py:267)",
    ),
    ("POST", "/api/code/blobs"): (
        "core",
        "blobs keyed by owner, caller or staff, _require_owner (api/code_routes.py:267)",
    ),
    ("POST", "/api/hosts/enroll"): (
        "core",
        "a host owned by the caller, claim_host (api/daemon_routes.py:471)",
    ),
    ("POST", "/api/hosts/join"): (
        "core",
        "a daemon redeems its enrollment token (api/daemon_routes.py:174)",
    ),
    ("POST", "/api/hosts/{host_id}/heartbeat"): (
        "core",
        "the host's own credential, current_host (host_auth.py:153)",
    ),
    ("POST", "/api/hosts/{name}/revoke"): (
        "core",
        "the host's owner or an admin, revoke_host (api/daemon_routes.py:394)",
    ),
    ("POST", "/api/hosts/{name}/disconnect"): (
        "core",
        "the host's owner or an admin, revoke_host (api/daemon_routes.py:394)",
    ),
    ("POST", "/api/hosts/{name}/runs/{session_id}/stop"): (
        "core",
        "the host's owner, _host (api/host_runs_routes.py:305)",
    ),
    ("POST", "/api/hosts/{name}/logout"): (
        "core",
        "the host's owner, _host (api/host_runs_routes.py:305)",
    ),
    ("POST", "/api/hosts/{host_id}/sessions/ended"): (
        "core",
        "the host reports its own processes, current_host (host_auth.py:153)",
    ),
    ("POST", "/api/terminals"): (
        "core",
        "a browser on the caller's own host, _owned_host (api/terminal_routes.py:659)",
    ),
    ("POST", "/api/terminals/hosts/{name}/confirm"): (
        "core",
        "the host's owner in a browser (api/terminal_routes.py:329-337)",
    ),
    ("POST", "/api/terminals/{terminal_id}/attach"): (
        "core",
        "the caller's own terminal, _own_terminal (api/terminal_routes.py:644)",
    ),
    ("POST", "/api/terminals/{terminal_id}/close"): (
        "core",
        "the caller's own terminal, _own_terminal (api/terminal_routes.py:644)",
    ),
    ("POST", "/api/inquiries/next_issue"): (
        "core",
        (
            "the claim rule, writer role + readable + unowned + active "
            "(sql_fragments.py:83-96, CLAIM_NEXT_ISSUE_SQL); no write check, by JP's "
            "2026-12-05 decision: any reader may claim an unowned active Issue"
        ),
    ),
    ("POST", "/api/sessions/{session_id}/audience"): (
        "core",
        "the session's owners, may_hide (audience.py:569)",
    ),
    ("POST", "/api/sessions/{session_id}/records"): (
        "core",
        "session write and part writer (api/session_ir_routes.py:116-119)",
    ),
    ("POST", "/api/sessions/{session_id}/inputs"): (
        "core",
        'require_session_access mode="post" (api/session_relay_routes.py:268)',
    ),
    ("POST", "/api/sessions/{session_id}/process"): (
        "core",
        '_require_writer, mode="input" (api/session_relay_routes.py)',
    ),
    ("PUT", "/api/sessions/{session_id}/process"): (
        "core",
        '_require_writer, mode="input" (api/session_relay_routes.py:322, :856)',
    ),
    ("DELETE", "/api/sessions/{session_id}/process"): (
        "core",
        '_require_writer, mode="input" (api/session_relay_routes.py:452, :856)',
    ),
    ("POST", "/api/messages"): (
        "core",
        'require_session_access mode="post" (api/sessions_routes.py:324)',
    ),
    ("POST", "/api/sessions/{session_id}/end"): (
        "core",
        "session write (api/sessions_routes.py:396-397)",
    ),
    ("POST", "/api/sessions/start"): ("create", "store/session.py:228"),
    ("POST", "/api/inquiries/batch"): ("create", "store/submit.py:788"),
    ("POST", "/api/inquiries/{kind}"): ("create", "store/submit.py:456"),
    ("POST", "/api/artifacts/content"): ("create", "visuals/reports.py:233"),
    ("POST", "/api/experiments/{experiment_id}/metrics/query"): (
        "read",
        "read filter in Store.query_metrics",
    ),
    ("POST", "/api/metrics/rank"): ("read", "read filter in Store.query_metrics"),
    ("POST", "/api/inquiries/lookup"): ("read", "read filter in lookup_kinds"),
}
"""Each mutating route that does not ask the policy, why, and the rule that owns it."""

_MUTATING: Final = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_POLICY_CHECKS: Final = frozenset({"checked_row_writes", "check_row_write"})


def test_every_mutating_route_asks_the_policy_or_is_named() -> None:
    found = sorted(
        f"{method} {path}"
        for (method, path), asks in _mutating_routes()
        if not asks and (method, path) not in _NOT_ASKED
    )
    assert not found, (
        "These routes write without asking the access policy and are not named in "
        "_NOT_ASKED; use checked_row_writes, or name the rule that owns them:\n"
        + "\n".join(found)
    )


def test_a_named_route_is_served_and_asks_no_policy() -> None:
    served = dict(_mutating_routes())
    stale = sorted(f"{m} {p}" for m, p in _NOT_ASKED if (m, p) not in served)
    doubled = sorted(f"{m} {p}" for m, p in _NOT_ASKED if served.get((m, p), False))
    assert not stale, "_NOT_ASKED names routes no longer served:\n" + "\n".join(stale)
    assert not doubled, "_NOT_ASKED names routes that ask the policy:\n" + "\n".join(
        doubled,
    )


def test_a_handler_asks_the_policy_only_by_calling_a_check() -> None:
    assert _calls_check(
        ast.parse(
            "async with checked_row_writes(request, identity, rows):\n    pass\n",
        ),
    )
    assert _calls_check(ast.parse("await access.check_row_write(conn, policy)\n"))
    assert not _calls_check(ast.parse("check = checked_row_writes\n"))
    assert not _calls_check(ast.parse("await require_writable(request, identity)\n"))


def test_a_handler_is_read_as_written_even_when_a_factory_built_it() -> None:
    put_title = next(
        leaf.route.endpoint
        for leaf in iter_api_routes(app)
        if leaf.path == "/api/inquiries/{target_id}/title"
        and "PUT" in (leaf.route.methods or set[str]())
    )

    assert _asks_policy(put_title)
    assert _asks_policy(create_edge_route)
    assert not _asks_policy(code_missing_route)


def test_the_scan_reads_every_mutating_verb_of_a_route() -> None:
    router = APIRouter()
    router.get("/read")(code_missing_route)
    router.get("/page")(_Page())
    router.post("/made")(create_edge_route)
    router.api_route("/both", methods=["PUT", "DELETE"])(code_missing_route)

    assert sorted(
        verb for route, path in _router_routes(router) for verb in _verbs(path, route)
    ) == [
        (("DELETE", "/both"), False),
        (("POST", "/made"), True),
        (("PUT", "/both"), False),
    ]


def _mutating_routes() -> Iterator[tuple[tuple[str, str], bool]]:
    """Yield each served mutating route, by method and path, and whether it asks."""
    for leaf in iter_api_routes(app):
        yield from _verbs(leaf.path, leaf.route)
    # ``web.attach`` serves this router under ``/api/web`` on the running server.
    for route, path in _router_routes(web.router):
        yield from _verbs(f"/api/web{path}", route)


def _router_routes(router: APIRouter) -> Iterator[tuple[APIRoute, str]]:
    """Yield each HTTP route of one router that includes no other, with its path."""
    for route in router.routes:
        if isinstance(route, APIRoute):
            yield route, route.path


def _verbs(path: str, route: APIRoute) -> Iterator[tuple[tuple[str, str], bool]]:
    """Yield each mutating verb of ``route`` at ``path``, and whether it asks."""
    methods = sorted((route.methods or set[str]()) & _MUTATING)
    # Read only a writer's handler: a read route's endpoint may be an object with
    # no source (web.py's pages), and ``main()`` adds those to the shared app.
    if methods:
        asks = _asks_policy(route.endpoint)
        for method in methods:
            yield (method, path), asks


def _asks_policy(endpoint: Callable[..., object]) -> bool:
    """Say whether ``endpoint``'s own body calls one of the policy's write checks."""
    handler = cast("Callable[..., object]", inspect.unwrap(endpoint))
    return _calls_check(ast.parse(textwrap.dedent(inspect.getsource(handler))))


def _calls_check(tree: ast.AST) -> bool:
    """Say whether ``tree`` calls ``checked_row_writes`` or ``check_row_write``."""
    return any(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id in _POLICY_CHECKS)
            or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _POLICY_CHECKS
            )
        )
        for node in ast.walk(tree)
    )


class _Page:
    """A read route's endpoint as an object, which ``inspect`` finds no source for."""

    async def __call__(self) -> str:
        return "page"


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
