"""Tests for flattening a FastAPI app's lazily included route tree."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request, Response, WebSocket
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection
from starlette.routing import Host, Mount, Route, WebSocketRoute

import httpx2
import pytest

from trackinizer.server.route_iter import (
    iter_api_routes,
    iter_route_leaves,
    iter_routes,
    matched_route_path,
    registered_path_methods,
    registered_paths,
)


async def _ok() -> dict[str, str]:
    return {}


async def _socket(websocket: WebSocket) -> None:
    await websocket.close()


def _app() -> FastAPI:
    """Build an app with routes at the top, one include deep, and two deep."""
    inner = APIRouter()
    _ = inner.get("/leaf")(_ok)
    outer = APIRouter()
    _ = outer.post("/items")(_ok)
    _ = outer.put("/items")(_ok)
    outer.include_router(inner, prefix="/inner")
    app = FastAPI()
    _ = app.get("/health")(_ok)
    app.add_api_websocket_route("/ws", _socket)
    app.router.routes.append(Mount("/static", routes=[]))
    app.include_router(outer, prefix="/api")
    app.include_router(outer, prefix="/api")
    return app


def test_every_leaf_carries_its_full_prefix_and_verbs() -> None:
    routes = list(iter_routes(_app()))

    assert ("/health", frozenset({"GET"})) in routes
    assert ("/ws", frozenset()) in routes
    assert ("/static", frozenset()) in routes
    assert ("/api/inner/leaf", frozenset({"GET"})) in routes
    assert ("/api/items", frozenset({"POST"})) in routes


def test_a_host_route_has_no_path_and_is_skipped() -> None:
    app = FastAPI()
    # First: the routes after it are still walked.
    app.router.routes.insert(0, Host("docs.example.com", app=FastAPI()))

    assert [path for path, _ in iter_routes(app)] == [
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    ]


def test_a_router_included_twice_yields_its_routes_twice() -> None:
    routes = list(iter_routes(_app()))

    assert routes.count(("/api/inner/leaf", frozenset({"GET"}))) == 2


def test_api_routes_are_the_http_leaves_with_what_their_includes_add() -> None:
    guarded = APIRouter()
    _ = guarded.get("/guarded")(_ok)
    app = _app()
    app.include_router(guarded, prefix="/api", dependencies=[Depends(_ok)])

    leaves = {leaf.path: leaf for leaf in iter_api_routes(app)}

    assert {"/health", "/api/items", "/api/inner/leaf", "/api/guarded"} <= set(leaves)
    assert "/ws" not in leaves
    assert "/static" not in leaves
    assert leaves["/api/guarded"].route.endpoint is _ok
    assert [each.call for each in leaves["/api/guarded"].include_dependants] == [_ok]
    assert leaves["/health"].include_dependants == ()


def test_an_annotated_include_dependency_resolves_to_its_callable() -> None:
    guarded = APIRouter()
    _ = guarded.get("/guarded")(_ok)
    app = FastAPI()
    app.include_router(guarded, dependencies=[Annotated[dict[str, str], Depends(_ok)]])

    (leaf,) = (leaf for leaf in iter_api_routes(app) if leaf.path == "/guarded")

    assert [each.call for each in leaf.include_dependants] == [_ok]


def test_each_leaf_is_the_route_a_request_reaches_with_its_full_prefix() -> None:
    leaves = dict(iter_route_leaves(_app()))

    socket = leaves["/ws"]
    leaf = leaves["/api/inner/leaf"]
    assert isinstance(socket, APIWebSocketRoute)
    assert socket.endpoint is _socket
    assert isinstance(leaf, APIRoute)
    # The route keeps the path within its router; the leaf names it in full.
    assert (leaf.path, leaf.endpoint) == ("/leaf", _ok)
    assert isinstance(leaves["/static"], Mount)


def test_registered_paths_are_the_distinct_templates() -> None:
    paths = registered_paths(_app())

    assert {"/health", "/ws", "/static", "/api/items", "/api/inner/leaf"} <= paths
    assert all(path.startswith("/") for path in paths)


def test_registered_path_methods_pair_each_path_with_each_verb() -> None:
    pairs = registered_path_methods(_app())

    assert {("/api/items", "POST"), ("/api/items", "PUT")} <= pairs
    assert not any(path == "/ws" for path, _ in pairs)


@pytest.mark.asyncio
async def test_matched_path_uses_the_requested_inclusion() -> None:
    async def path(request: Request) -> Response:
        return Response(content=matched_route_path(request))

    inner = APIRouter()
    inner.add_api_route("/hosts/{host_id}", path)
    outer = APIRouter()
    outer.include_router(inner, prefix="/knowhost")
    app = FastAPI()
    app.include_router(outer, prefix="/api/addons")
    app.include_router(outer, prefix="/unlisted")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        for prefix in ("/api/addons", "/unlisted"):
            answer = await client.get(f"{prefix}/knowhost/hosts/7")
            assert answer.status_code == 200
            assert answer.text == f"{prefix}/knowhost/hosts/{{host_id}}"


@pytest.mark.parametrize("prefix", ["", "/api"])
def test_matched_path_of_a_websocket_is_its_full_template(prefix: str) -> None:
    """FastAPI's include context names no path for a socket; its route names it in full."""
    seen: list[str | None] = []

    async def socket(websocket: WebSocket, session_id: str) -> None:
        del session_id
        seen.append(matched_route_path(websocket))
        await websocket.accept()
        await websocket.close()

    inner = APIRouter()
    inner.add_api_websocket_route("/sessions/{session_id}/process/ws", socket)
    app = FastAPI()
    app.include_router(inner, prefix=prefix)
    with TestClient(app).websocket_connect(f"{prefix}/sessions/s1/process/ws"):
        pass

    assert seen == [f"{prefix}/sessions/{{session_id}}/process/ws"]


@pytest.mark.parametrize("kind", ["http", "websocket", "missing"])
def test_matched_path_without_an_include_context(kind: str) -> None:
    if kind == "missing":
        connection = Request({"type": "http"})
        assert matched_route_path(connection) is None
    elif kind == "websocket":
        connection = HTTPConnection(
            {"type": "websocket", "route": WebSocketRoute("/ws", _socket)},
        )
        assert matched_route_path(connection) == "/ws"
    else:
        connection = Request({"type": "http", "route": Route("/health", _ok)})
        assert matched_route_path(connection) == "/health"


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
