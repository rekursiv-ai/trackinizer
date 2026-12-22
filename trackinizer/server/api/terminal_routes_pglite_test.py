"""The terminal routes end to end over PGlite, with the real sign-in and credentials.

The HTTP routes are driven through the whole app. A WebSocket route is called as the
server calls it, with a Starlette ``WebSocket`` over a scripted ASGI channel, since the
test client cannot share the session event loop that owns the database.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, override

import asyncio
import uuid

from starlette.websockets import WebSocket, WebSocketDisconnect
from treekle import from_plain

import pytest

from trackinizer.lib.posix.host import Frame, decode_frame, encode_frame, encode_winsize
from trackinizer.server.api import terminal_routes
from trackinizer.server.api._deps import host_changes, terminal_relay
from trackinizer.server.api.app import app
from trackinizer.server.api.conftest import (
    TERMINAL_HOST,
    TERMINAL_INSTANCE,
    TERMINAL_ORIGIN,
    TERMINAL_SESSION_KEY,
    TerminalWorld,
    refusal_detail_code,
)
from trackinizer.server.api.daemon_routes import HostPresence, daemon_left
from trackinizer.server.config import Assistant, Config
from trackinizer.wire import wire_terminals
from trackinizer.wire.wire_daemon import (
    ENROLL_PATH,
    HEARTBEAT_PATH,
    JOIN_PATH,
    OFFLINE_AFTER_SEC,
    REVOKE_PATH,
)
from trackinizer.wire.wire_hosts import HOSTS_PATH
from trackinizer.wire.wire_terminals import HostsVersion, TerminalHosts


if TYPE_CHECKING:
    from collections.abc import Mapping

    from starlette.types import Message

    import httpx2


pytestmark = [
    pytest.mark.db_pglite,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.usefixtures("cheap_scrypt"),
]


class _Peer:
    """One side of a WebSocket, scripted: frames pushed in, messages read out."""

    def __init__(self, path: str, headers: Mapping[str, str], query: str = "") -> None:
        self._inbox: asyncio.Queue[Message] = asyncio.Queue()
        self._outbox: asyncio.Queue[Message] = asyncio.Queue()
        self._inbox.put_nowait({"type": "websocket.connect"})
        self._dropped = False
        self.websocket = WebSocket(
            {
                "type": "websocket",
                "app": app,
                "path": path,
                "query_string": query.encode(),
                "headers": [
                    (key.lower().encode(), value.encode())
                    for key, value in {"host": TERMINAL_HOST, **headers}.items()
                ],
            },
            self._inbox.get,
            self._send,
        )

    async def _send(self, message: Message) -> None:
        """Take what the handler sends; once the peer has left, raise as uvicorn does."""
        if self._dropped:
            raise WebSocketDisconnect(1006)
        await self._outbox.put(message)

    def push(self, kind: Frame, payload: bytes = b"") -> None:
        self._inbox.put_nowait(
            {"type": "websocket.receive", "bytes": encode_frame(kind, payload)},
        )

    def leave(self, code: int = 1000) -> None:
        """Make the peer go: the handler reads a disconnect, and later sends raise."""
        self._inbox.put_nowait({"type": "websocket.disconnect", "code": code})
        self._dropped = True

    async def frame(self) -> tuple[Frame, bytes]:
        """Return the next frame sent to this peer, skipping the handshake."""
        while True:
            message = await asyncio.wait_for(self._outbox.get(), 5)
            if message["type"] == "websocket.send":
                assert isinstance(message["bytes"], bytes)
                return decode_frame(message["bytes"])
            assert message["type"] == "websocket.accept", message

    async def sent(self) -> list[tuple[Frame, bytes]]:
        """Return each frame sent to this peer so far, without waiting for more."""
        await asyncio.sleep(0.05)  # house-ignore[sleep] -- The relay signals no send.
        frames: list[tuple[Frame, bytes]] = []
        while not self._outbox.empty():
            message = self._outbox.get_nowait()
            if message["type"] == "websocket.send":
                assert isinstance(message["bytes"], bytes)
                frames.append(decode_frame(message["bytes"]))
        return frames

    async def close_code(self) -> int:
        """Return the code this peer was closed with."""
        while True:
            message = await asyncio.wait_for(self._outbox.get(), 5)
            if message["type"] == "websocket.close":
                assert isinstance(message["code"], int)
                return message["code"]


class _HeldPeer(_Peer):
    """A peer that, once told to, holds each message of one type until released."""

    def __init__(self, path: str, headers: Mapping[str, str], *, hold: str) -> None:
        self.hold = hold
        self.holding = False
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        super().__init__(path, headers)

    @override
    async def _send(self, message: Message) -> None:
        if self.holding and message["type"] == self.hold:
            self.held.set()
            _ = await self.release.wait()
        await super()._send(message)


def _browser_peer(world: TerminalWorld, cookie: str, terminal_id: uuid.UUID) -> _Peer:
    return _Peer(
        wire_terminals.TERMINAL_WS_PATH.format(terminal_id=terminal_id),
        world.browser(cookie),
    )


def _daemon_peer(
    world: TerminalWorld,
    terminal_id: uuid.UUID,
    *,
    credential: str | None = None,
) -> _Peer:
    return _Peer(
        wire_terminals.HOST_TERMINAL_WS_PATH.format(
            host_id=world.host_id,
            terminal_id=terminal_id,
        ),
        {"Authorization": f"Bearer {credential or world.credential}"},
    )


def _attach(ticket: str, offset: int = 0) -> bytes:
    return ticket.encode() + offset.to_bytes(8)


def _opened(response: httpx2.Response) -> tuple[uuid.UUID, str]:
    assert response.status_code == 201, response.text
    body = from_plain(response.json(), dict[str, object])
    return uuid.UUID(from_plain(body["terminal_id"], str)), from_plain(
        body["ticket"],
        str,
    )


async def _run_browser(peer: _Peer, terminal_id: uuid.UUID) -> None:
    await terminal_routes.terminal_web_socket(peer.websocket, terminal_id)


async def _run_host(peer: _Peer, world: TerminalWorld, terminal_id: uuid.UUID) -> None:
    await terminal_routes.terminal_daemon_socket(
        peer.websocket,
        world.host_id,
        terminal_id,
        TERMINAL_INSTANCE,
    )


async def test_an_owner_opens_a_terminal_and_bytes_flow_both_ways_until_exit(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    placed = await world.canvas(ada)

    terminal_id, ticket = _opened(
        await world.open(cookie, canvas=placed[0], requested_by="helper-1"),
    )
    offered = from_plain((await world.wait()).json(), dict[str, object])
    assert offered["requested_by"] == "helper-1"
    assert offered["terminal_id"] == str(terminal_id)
    assert (offered["opener"], offered["rows"], offered["cols"]) == ("ada@x.y", 24, 80)
    assert offered["canvas"] == str(placed[0])
    browser = _browser_peer(world, cookie, terminal_id)
    daemon = _daemon_peer(world, terminal_id)
    tasks = [
        asyncio.create_task(_run_browser(browser, terminal_id)),
        asyncio.create_task(_run_host(daemon, world, terminal_id)),
    ]
    browser.push(Frame.ATTACH, _attach(ticket))
    assert await browser.frame() == (Frame.ACK, (0).to_bytes(8))

    daemon.push(Frame.OUTPUT, b"$ ")
    assert await browser.frame() == (Frame.OUTPUT, b"$ ")
    browser.push(Frame.INPUT, b"ls\n")
    assert await daemon.frame() == (Frame.INPUT, b"ls\n")
    browser.push(Frame.RESIZE, encode_winsize(40, 120))
    assert await daemon.frame() == (Frame.RESIZE, encode_winsize(40, 120))

    daemon.push(Frame.EXIT, (0).to_bytes(4))
    assert await browser.frame() == (Frame.EXIT, (0).to_bytes(4))
    assert await browser.close_code() == wire_terminals.CLOSE_ENDED
    daemon.leave()
    browser.leave()
    await asyncio.gather(*tasks)

    listed = await world.call(
        "GET",
        wire_terminals.TERMINAL_HOSTS_PATH,
        headers=world.browser(cookie),
    )
    assert from_plain(listed.json(), dict[str, object])["terminals"] == []


async def _stored(world: TerminalWorld) -> list[set[str]]:
    """Name what a session would leave behind: rows, manifests and records."""
    queries = (
        "SELECT id::text AS key FROM inquiries",
        "SELECT session_id::text AS key FROM session_manifests",
        (
            "SELECT session_id::text || '/' || part || '/' || idx AS key "
            "FROM session_records"
        ),
    )
    async with world.store.engine.acquire() as conn:
        return [
            {from_plain(each["key"], str) for each in await conn.fetch(query)}
            for query in queries
        ]


async def test_opening_and_using_a_terminal_stores_no_session_and_no_record(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    before = await _stored(world)

    opened = await world.open(cookie)
    terminal_id, ticket = _opened(opened)
    browser, daemon, tasks = await _connected(world, cookie, terminal_id, ticket)
    daemon.push(Frame.OUTPUT, b"echo hi\r\nhi\r\n")
    assert await browser.frame() == (Frame.OUTPUT, b"echo hi\r\nhi\r\n")
    browser.push(Frame.INPUT, b"ls\n")
    assert await daemon.frame() == (Frame.INPUT, b"ls\n")
    daemon.push(Frame.EXIT, (0).to_bytes(4))
    assert await browser.frame() == (Frame.EXIT, (0).to_bytes(4))
    daemon.leave()
    browser.leave()
    await asyncio.gather(*tasks)
    await asyncio.sleep(0)

    assert await _stored(world) == before
    assert set(from_plain(opened.json(), dict[str, object])) == {
        "terminal_id",
        "ticket",
        "ice_servers",
    }


async def _connected(
    world: TerminalWorld,
    cookie: str,
    terminal_id: uuid.UUID,
    ticket: str,
) -> tuple[_Peer, _Peer, list[asyncio.Task[None]]]:
    """Run a browser and a host on one terminal; return them once the browser is attached."""
    browser = _browser_peer(world, cookie, terminal_id)
    daemon = _daemon_peer(world, terminal_id)
    tasks: list[asyncio.Task[None]] = [
        asyncio.create_task(_run_browser(browser, terminal_id)),
        asyncio.create_task(_run_host(daemon, world, terminal_id)),
    ]
    browser.push(Frame.ATTACH, _attach(ticket))
    assert (await browser.frame())[0] is Frame.ACK
    return browser, daemon, tasks


async def test_an_abrupt_daemon_drop_keeps_the_terminal_for_the_daemon_that_resumes(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser, daemon, tasks = await _connected(world, cookie, terminal_id, ticket)
    daemon.push(Frame.OUTPUT, b"last words")
    assert (await browser.frame())[0] is Frame.OUTPUT

    daemon.leave(code=1006)
    await tasks[1]
    browser.push(Frame.INPUT, b"ls\n")
    resumed = _daemon_peer(world, terminal_id)
    resuming = asyncio.create_task(
        terminal_routes.terminal_daemon_socket(
            resumed.websocket,
            world.host_id,
            terminal_id,
            TERMINAL_INSTANCE,
            ready=True,
            resume=True,
        ),
    )
    resumed.push(Frame.ACK)
    assert await resumed.frame() == (Frame.ACK, len(b"last words").to_bytes(8))
    resumed.push(Frame.ACK)
    assert await resumed.frame() == (Frame.INPUT, b"ls\n")
    resumed.push(Frame.OUTPUT, b"$ ")
    assert await browser.frame() == (Frame.OUTPUT, b"$ ")
    resumed.leave()
    browser.leave()
    await asyncio.gather(tasks[0], resuming)

    assert terminal_relay(app).terminal(terminal_id) is not None


async def test_startup_negotiation_retries_without_losing_browser_input(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser = _browser_peer(world, cookie, terminal_id)
    browser_task = asyncio.create_task(_run_browser(browser, terminal_id))
    browser.push(Frame.ATTACH, _attach(ticket))
    assert (await browser.frame())[0] is Frame.ACK
    browser.push(Frame.INPUT, b"continue\n")

    async def connect(peer: _Peer) -> None:
        await terminal_routes.terminal_daemon_socket(
            peer.websocket,
            world.host_id,
            terminal_id,
            TERMINAL_INSTANCE,
            ready=True,
        )

    first = _daemon_peer(world, terminal_id)
    first_task = asyncio.create_task(connect(first))
    first.push(Frame.ACK)
    assert await first.frame() == (Frame.ACK, b"")
    first.leave()
    await first_task
    assert terminal_relay(app).terminal(terminal_id) is not None

    second = _daemon_peer(world, terminal_id)
    second_task = asyncio.create_task(connect(second))
    try:
        second.push(Frame.ACK)
        assert await second.frame() == (Frame.ACK, b"")
        second.push(Frame.ACK)
        assert await second.frame() == (Frame.INPUT, b"continue\n")
        second.push(Frame.EXIT, (0).to_bytes(4))
        assert await browser.frame() == (Frame.EXIT, (0).to_bytes(4))
    finally:
        second.leave()
        browser.leave()
        await asyncio.gather(browser_task, second_task)


async def test_a_browser_that_reconnects_with_an_offset_gets_only_what_it_missed(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    first, daemon, tasks = await _connected(world, cookie, terminal_id, ticket)
    daemon.push(Frame.OUTPUT, b"abcdef")
    assert await first.frame() == (Frame.OUTPUT, b"abcdef")
    first.leave()
    await tasks[0]
    minted = await world.call(
        "POST",
        wire_terminals.TERMINAL_ATTACH_PATH.format(terminal_id=terminal_id),
        headers=world.browser(cookie),
    )

    second = _browser_peer(world, cookie, terminal_id)
    task = asyncio.create_task(_run_browser(second, terminal_id))
    second.push(
        Frame.ATTACH,
        _attach(
            from_plain(from_plain(minted.json(), dict[str, object])["ticket"], str),
            2,
        ),
    )

    assert await second.frame() == (Frame.ACK, (2).to_bytes(8))
    assert await second.frame() == (Frame.OUTPUT, b"cdef")
    daemon.push(Frame.OUTPUT, b"g")
    assert await second.frame() == (Frame.OUTPUT, b"g")
    second.leave()
    daemon.leave()
    await asyncio.gather(task, tasks[1])


async def test_the_listing_names_every_live_terminal_of_the_canvas_with_its_surface(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    canvas, _ = await world.canvas(ada)
    path = f"{wire_terminals.TERMINAL_HOSTS_PATH}?canvas={canvas}"

    before = from_plain(
        (await world.call("GET", path, headers=world.browser(cookie))).json(),
        dict[str, object],
    )
    # When it was last seen is the join's time, which its own test reads.
    assert [
        {name: value for name, value in host.items() if name != "last_seen"}
        for host in from_plain(before["hosts"], list[dict[str, object]])
    ] == [
        {
            "name": "gx10",
            "status": "online",
            "terminal_ready": False,
            "confirmed": True,
            "clis": [],
            "runs": [],
            "daemon_outdated": False,
            "tools": False,
        },
    ]
    not_asked = await world.open(cookie, canvas=canvas)
    assert (not_asked.status_code, refusal_detail_code(not_asked)) == (
        409,
        "terminal_not_enabled",
    )

    await world.wait()
    first, _ = _opened(await world.open(cookie, canvas=canvas, surface="chat"))
    second, _ = _opened(await world.open(cookie, canvas=canvas, surface="tile-1"))
    after = from_plain(
        (await world.call("GET", path, headers=world.browser(cookie))).json(),
        dict[str, object],
    )
    other = from_plain(
        (
            await world.call("GET", path, headers=world.browser(world.cookie(bob)))
        ).json(),
        dict[str, object],
    )

    assert from_plain(after["hosts"], list[dict[str, object]])[0]["terminal_ready"]
    assert after["terminals"] == [
        {"terminal_id": str(first), "host": "gx10", "surface": "chat"},
        {"terminal_id": str(second), "host": "gx10", "surface": "tile-1"},
    ]
    assert (other["hosts"], other["terminals"]) == ([], [])


async def test_naming_an_owner_lists_the_callers_own_hosts_alone(
    world: TerminalWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not even the assistant's key lists the hosts of the person it names."""
    monkeypatch.setitem(
        app.state._state,
        "config",
        Config(
            session_secret=TERMINAL_SESSION_KEY,
            session_max_age_seconds=600,
            assistant=Assistant(actor="kb", email="kb@x.y"),
        ),
    )
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    assistant = {
        "Authorization": f"Bearer {await world.key(await world.person('kb@x.y'))}",
    }
    cookie = world.cookie(ada)
    await world.join(cookie, name="laptop")
    await world.join(cookie, name="gx10")
    named = f"{wire_terminals.TERMINAL_HOSTS_PATH}?owner=ada@x.y"
    callers = (assistant, world.browser(world.cookie(bob)), world.browser(cookie))

    listed = [
        _names(await world.call("GET", named, headers=headers)) for headers in callers
    ]

    assert listed == [[], [], ["gx10", "laptop"]]


async def test_a_writers_key_lists_and_follows_its_own_accounts_hosts_alone(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    await world.join(world.cookie(ada), name="laptop")
    key = {"Authorization": f"Bearer {await world.key(ada)}"}
    bobs = {"Authorization": f"Bearer {await world.key(bob)}"}
    hosts, changes = (
        wire_terminals.TERMINAL_HOSTS_PATH,
        wire_terminals.TERMINAL_HOSTS_CHANGES_PATH,
    )

    listed = await world.call("GET", hosts, headers=key)
    version = await world.call("GET", changes, headers=key)
    naming_bob = await world.call("GET", f"{hosts}?owner=bob@x.y", headers=key)
    as_bob = await world.call("GET", hosts, headers=bobs)

    assert listed.status_code == 200, listed.text
    assert _names(listed) == _names(naming_bob) == ["laptop"]
    assert version.status_code == 200, version.text
    assert _names(as_bob) == []


async def test_a_wait_holds_on_the_callers_own_listing_whoever_it_names(
    world: TerminalWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ada's join wakes her own wait; the assistant's key naming her follows its own."""
    monkeypatch.setitem(
        app.state._state,
        "config",
        Config(
            session_secret=TERMINAL_SESSION_KEY,
            session_max_age_seconds=600,
            assistant=Assistant(actor="kb", email="kb@x.y"),
        ),
    )
    ada = await world.person("ada@x.y")
    assistant = {
        "Authorization": f"Bearer {await world.key(await world.person('kb@x.y'))}",
    }
    browser = world.browser(world.cookie(ada))
    path = f"{wire_terminals.TERMINAL_HOSTS_CHANGES_PATH}?owner=ada@x.y"

    async def version(headers: Mapping[str, str], query: str = "") -> int:
        answer = await world.call("GET", f"{path}{query}", headers=headers)
        assert answer.status_code == 200, answer.text
        return HostsVersion.model_validate(answer.json()).version

    now, kb_now = await version(browser), await version(assistant)
    held = asyncio.ensure_future(version(browser, f"&since={now}"))
    await asyncio.sleep(0.05)  # house-ignore[sleep] -- Proves the poll waits.
    assert not held.done()
    await world.join(world.cookie(ada), name="laptop")
    async with asyncio.timeout(5):
        woken = await held
    # A join writes the host more than once; the first write woke the wait.
    joined = await version(browser)
    unchanged = await version(browser, f"&since={joined}&wait_sec=0.01")
    for_kb = await version(assistant, f"&since={kb_now}&wait_sec=0.01")

    assert woken != now
    assert unchanged == joined
    assert for_kb == kb_now


async def test_the_assistant_opens_no_terminal_for_anyone(
    world: TerminalWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        app.state._state,
        "config",
        Config(
            session_secret=TERMINAL_SESSION_KEY,
            session_max_age_seconds=600,
            assistant=Assistant(actor="kb", email="kb@x.y"),
        ),
    )
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    _ = await world.person("vic@x.y", role="viewer")
    assistant = await world.person("kb@x.y")
    await world.join(world.cookie(bob), facts={"clis": ["claude"]})
    await world.wait()
    canvas, _ = await world.canvas(ada)
    body = {
        "host": "gx10",
        "rows": 40,
        "cols": 120,
        "canvas": str(canvas),
        "cwd": "~/work",
    }
    headers = {"Authorization": f"Bearer {await world.key(assistant)}"}

    foreign = await world.call(
        "POST",
        f"{wire_terminals.TERMINALS_PATH}?asker=ada@x.y",
        headers=headers,
        body=body,
    )
    viewer = await world.call(
        "POST",
        f"{wire_terminals.TERMINALS_PATH}?asker=vic@x.y",
        headers=headers,
        body=body,
    )
    shell = await world.call(
        "POST",
        f"{wire_terminals.TERMINALS_PATH}?asker=bob@x.y",
        headers=headers,
        body={"host": "gx10", "rows": 24, "cols": 80},
    )
    no_asker = await world.call(
        "POST",
        wire_terminals.TERMINALS_PATH,
        headers=headers,
        body=body,
    )

    assert [
        (each.status_code, refusal_detail_code(each))
        for each in (foreign, viewer, shell, no_asker)
    ] == [(403, "terminal_forbidden")] * 4


async def test_an_open_is_refused_unless_a_person_who_owns_an_online_enabled_host(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)

    assert (await world.open(cookie)).status_code == 409
    await world.wait()
    assert (await world.open(world.cookie(bob))).status_code == 404
    assert (await world.open(cookie, host="nope")).status_code == 404
    # A cookie's write without this site's Origin is refused before the route runs.
    assert (await world.open(cookie, origin=None)).status_code == 403
    assert (await world.open(cookie, origin="https://evil.test")).status_code == 403
    bad = await world.open(cookie, surface="has space")
    assert bad.status_code == 422
    key = await world.key(ada)
    keyed = await world.call(
        "POST",
        wire_terminals.TERMINALS_PATH,
        headers={"Authorization": f"Bearer {key}", "Origin": TERMINAL_ORIGIN},
        body={"host": "gx10", "rows": 24, "cols": 80},
    )
    assert keyed.status_code == 403
    for _ in range(wire_terminals.MAX_OPENS_PER_MIN_PER_USER):
        _opened(await world.open(cookie))
    over = await world.open(cookie)
    assert (over.status_code, refusal_detail_code(over)) == (429, "terminal_limit")

    async with world.store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE hosts SET last_heartbeat = now() - interval '1 hour'",
        )
    assert (await world.open(cookie)).status_code == 404
    async with world.store.engine.acquire() as conn:
        await conn.execute("UPDATE hosts SET last_heartbeat = now(), owner = NULL")
    assert (await world.open(cookie)).status_code == 404
    # A host that released the host on Ctrl-C leaves it offline at once.
    async with world.store.engine.acquire() as conn:
        await conn.execute("UPDATE hosts SET owner = 'ada@x.y', daemon_instance = NULL")
    assert (await world.open(cookie)).status_code == 404


async def _key_enrolled(world: TerminalWorld, key: str, name: str) -> uuid.UUID:
    """Enroll and join ``name`` as an agent holding ``key`` would; return its id."""
    enrolled = await world.call(
        "POST",
        ENROLL_PATH,
        headers={"Authorization": f"Bearer {key}"},
        body={"name": name},
    )
    assert enrolled.status_code == 201, enrolled.text
    joined = await world.call(
        "POST",
        JOIN_PATH,
        headers={},
        body={
            "name": name,
            "token": from_plain(enrolled.json(), dict[str, str])["token"],
            "instance": str(TERMINAL_INSTANCE),
            "daemon_version": "t",
        },
    )
    assert joined.status_code == 201, joined.text
    body = from_plain(joined.json(), dict[str, str])
    world.host_id = uuid.UUID(body["host_id"])
    world.credential = body["credential"]
    return world.host_id


async def test_a_host_an_agent_enrolled_opens_no_terminal_until_its_owner_confirms(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    cookie = world.cookie(ada)
    key = await world.key(ada)
    await _key_enrolled(world, key, "older")
    await _key_enrolled(world, key, "evilbox")
    await world.wait()
    confirm = wire_terminals.TERMINAL_CONFIRM_PATH.format(name="evilbox")

    unconfirmed = await world.open(cookie, host="evilbox")
    listed = from_plain(
        from_plain(
            (
                await world.call(
                    "GET",
                    wire_terminals.TERMINAL_HOSTS_PATH,
                    headers=world.browser(cookie),
                )
            ).json(),
            dict[str, object],
        )["hosts"],
        list[dict[str, object]],
    )
    by_key = await world.call(
        "POST",
        confirm,
        headers={"Authorization": f"Bearer {key}", "Origin": TERMINAL_ORIGIN},
    )
    no_origin = await world.call(
        "POST",
        confirm,
        headers=world.browser(cookie, origin=None),
    )
    stranger = await world.call(
        "POST",
        confirm,
        headers=world.browser(world.cookie(bob)),
    )
    assert (unconfirmed.status_code, by_key.status_code) == (409, 403)
    assert (no_origin.status_code, stranger.status_code) == (403, 404)
    assert refusal_detail_code(unconfirmed) == "terminal_unconfirmed"
    assert [(m["name"], m["confirmed"]) for m in listed] == [
        ("evilbox", False),
        ("older", False),
    ]

    before = host_changes(app).version("ada@x.y")
    mine = await world.call("POST", confirm, headers=world.browser(cookie))
    opened = await world.open(cookie, host="evilbox")

    assert (mine.status_code, opened.status_code) == (204, 201)
    assert host_changes(app).version("ada@x.y") == before + 1


async def test_a_hosts_first_terminal_wait_wakes_its_owners_wait(
    world: TerminalWorld,
) -> None:
    """Ready is the relay's memory: the wait that makes it moves the owner's version."""
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    since = host_changes(app).version("ada@x.y")
    changes = f"{wire_terminals.TERMINAL_HOSTS_CHANGES_PATH}?since={since}&wait_sec=20"
    held = asyncio.ensure_future(
        world.call("GET", changes, headers=world.browser(cookie)),
    )

    await world.wait()

    answered = await asyncio.wait_for(held, 10)
    assert from_plain(answered.json(), dict[str, int])["version"] == since + 1
    listed = await world.call(
        "GET",
        wire_terminals.TERMINAL_HOSTS_PATH,
        headers=world.browser(cookie),
    )
    hosts = from_plain(
        from_plain(listed.json(), dict[str, object])["hosts"],
        list[dict[str, object]],
    )
    assert [host["terminal_ready"] for host in hosts] == [True]
    await world.wait()
    assert host_changes(app).version("ada@x.y") == since + 1


async def test_the_presence_sweep_lets_a_silent_host_go_and_a_heartbeat_brings_it_back(
    world: TerminalWorld,
) -> None:
    """The sweep writes it offline once and tells its owner; its next beat re-claims it."""
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    async with world.store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE hosts SET last_heartbeat = now() - make_interval(secs => $2) "
            "WHERE id = $1",
            world.host_id,
            OFFLINE_AFTER_SEC + 1,
        )
    since = host_changes(app).version("ada@x.y")
    sweep = HostPresence(
        engine=world.store.engine,
        changes=host_changes(app),
        terminals=terminal_relay(app),
    )

    await sweep.sweep()
    await sweep.sweep()

    assert await _instance_and_status(world, cookie) == (None, "offline")
    assert host_changes(app).version("ada@x.y") == since + 1
    beat = await world.call(
        "POST",
        HEARTBEAT_PATH.format(host_id=world.host_id),
        headers=world.host_headers(),
        body={"instance": str(TERMINAL_INSTANCE), "daemon_version": "t"},
    )
    assert beat.status_code == 200, beat.text
    assert await _instance_and_status(world, cookie) == (TERMINAL_INSTANCE, "online")
    assert host_changes(app).version("ada@x.y") == since + 2


async def test_the_presence_sweep_tells_the_owner_a_terminal_lease_ran_out(
    world: TerminalWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    relay = terminal_relay(app)
    monkeypatch.setattr(relay, "lapsed", lambda: [world.host_id])
    since = host_changes(app).version("ada@x.y")

    await HostPresence(
        engine=world.store.engine,
        changes=host_changes(app),
        terminals=relay,
    ).sweep()

    assert host_changes(app).version("ada@x.y") == since + 1
    assert await _instance_and_status(world, cookie) == (TERMINAL_INSTANCE, "online")


async def test_a_daemon_that_left_lets_its_host_go_unless_another_instance_holds_it(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    since = host_changes(app).version("ada@x.y")
    newer = uuid.uuid4()
    async with world.store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE hosts SET daemon_instance = $2 WHERE id = $1",
            world.host_id,
            newer,
        )

    await daemon_left(
        world.store.engine,
        host_changes(app),
        world.host_id,
        instance=TERMINAL_INSTANCE,
    )

    assert await _instance_and_status(world, cookie) == (newer, "online")
    assert host_changes(app).version("ada@x.y") == since
    await daemon_left(
        world.store.engine,
        host_changes(app),
        world.host_id,
        instance=newer,
    )
    assert await _instance_and_status(world, cookie) == (None, "offline")
    assert host_changes(app).version("ada@x.y") == since + 1


async def test_the_listing_says_when_each_host_was_last_seen(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    async with world.store.engine.acquire() as conn:
        seen = await conn.fetchval(
            "SELECT last_heartbeat FROM hosts WHERE id = $1",
            world.host_id,
        )

    (host,) = from_plain(
        from_plain(
            (
                await world.call(
                    "GET",
                    wire_terminals.TERMINAL_HOSTS_PATH,
                    headers=world.browser(cookie),
                )
            ).json(),
            dict[str, object],
        )["hosts"],
        list[dict[str, object]],
    )
    assert datetime.fromisoformat(from_plain(host["last_seen"], str)) == seen


async def _instance_and_status(
    world: TerminalWorld,
    cookie: str,
) -> tuple[uuid.UUID | None, object]:
    """Return the host's stored daemon instance and the status its listing says."""
    async with world.store.engine.acquire() as conn:
        instance = await conn.fetchval(
            "SELECT daemon_instance FROM hosts WHERE id = $1",
            world.host_id,
        )
    listed = await world.call(
        "GET",
        wire_terminals.TERMINAL_HOSTS_PATH,
        headers=world.browser(cookie),
    )
    (host,) = from_plain(
        from_plain(listed.json(), dict[str, object])["hosts"],
        list[dict[str, object]],
    )
    return from_plain(instance, uuid.UUID, default=None), host["status"]


async def test_every_terminal_route_and_both_sockets_refuse_a_server_without_auth(
    world: TerminalWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, _ = _opened(await world.open(cookie))
    monkeypatch.setitem(app.state._state, "config", Config(auth_disabled=True))
    rebound = {"Host": "evil.example:8765", "Origin": "http://evil.example:8765"}
    host = wire_terminals.TERMINAL_HOSTS_PATH
    paths = [
        (
            "POST",
            wire_terminals.TERMINALS_PATH,
            {"host": "gx10", "rows": 24, "cols": 80},
        ),
        ("GET", host, None),
        ("GET", wire_terminals.TERMINAL_HOSTS_CHANGES_PATH, None),
        ("POST", wire_terminals.TERMINAL_CONFIRM_PATH.format(name="gx10"), None),
        (
            "POST",
            wire_terminals.TERMINAL_ATTACH_PATH.format(terminal_id=terminal_id),
            None,
        ),
        (
            "POST",
            wire_terminals.TERMINAL_CLOSE_PATH.format(terminal_id=terminal_id),
            None,
        ),
    ]

    answers = [
        (await world.call(method, path, headers=rebound, body=body)).status_code
        for method, path, body in paths
    ]
    waited = await world.wait()
    browser = _Peer(
        wire_terminals.TERMINAL_WS_PATH.format(terminal_id=terminal_id),
        rebound,
    )
    browser.push(Frame.ATTACH, _attach("x" * wire_terminals.TICKET_CHARS))
    await _run_browser(browser, terminal_id)
    daemon = _daemon_peer(world, terminal_id)
    await _run_host(daemon, world, terminal_id)

    assert answers == [403] * 6
    assert waited.status_code == 403
    assert await browser.close_code() == wire_terminals.CLOSE_REFUSED
    assert await daemon.close_code() == wire_terminals.CLOSE_REFUSED


async def test_the_sweep_ends_a_terminal_whose_owner_is_no_longer_a_writer(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, _ = _opened(await world.open(cookie))
    relay = terminal_relay(app)
    await relay.sweep()
    assert relay.terminal(terminal_id) is not None

    async with world.store.engine.acquire() as conn:
        await conn.execute("UPDATE users SET role = 'viewer'")
    await relay.sweep()

    assert relay.terminal(terminal_id) is None


async def test_a_browser_signed_out_types_no_more_into_its_shell(
    world: TerminalWorld,
) -> None:
    """A sign-out ends the browser's socket at the next sweep; the shell waits for her.

    ``auth.end_session`` refuses every cookie signed before it on each route and
    socket, and a tool connection's sweep asks its browser again; so does this one.
    """
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser, daemon, tasks = await _connected(world, cookie, terminal_id, ticket)
    browser.push(Frame.INPUT, b"before\n")
    assert await daemon.frame() == (Frame.INPUT, b"before\n")
    relay = terminal_relay(app)
    await relay.sweep()
    async with world.store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE users SET session_generation = session_generation + 1 "
            "WHERE id = $1",
            ada,
        )

    await relay.sweep()
    browser.push(Frame.INPUT, b"id\n")
    typed = [payload for kind, payload in await daemon.sent() if kind is Frame.INPUT]
    daemon.leave()
    browser.leave()
    await asyncio.gather(*tasks)

    assert typed == []
    assert await browser.close_code() == wire_terminals.CLOSE_REFUSED
    term = relay.terminal(terminal_id)
    assert term is not None
    assert term.browser is None


async def test_a_signed_out_browsers_direct_link_is_taken_back_from_the_daemon(
    world: TerminalWorld,
) -> None:
    """The sweep that closes a signed-out browser sends the daemon ``ROUTE`` relay.

    Input also comes on a direct (WebRTC) channel the browser negotiated over this
    socket; the daemon drops it on ``ROUTE`` relay, as a new attach sends
    (``terminal_direct.DirectRouter._return_to_relay``).
    """
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser, daemon, tasks = await _connected(world, cookie, terminal_id, ticket)
    browser.push(Frame.INPUT, b"before\n")
    assert await daemon.frame() == (Frame.INPUT, b"before\n")
    async with world.store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE users SET session_generation = session_generation + 1 "
            "WHERE id = $1",
            ada,
        )

    await terminal_relay(app).sweep()
    told = await daemon.sent()
    daemon.leave()
    browser.leave()
    await asyncio.gather(*tasks)

    assert await browser.close_code() == wire_terminals.CLOSE_REFUSED
    assert [
        wire_terminals.decode_route(payload)[0]
        for kind, payload in told
        if kind is Frame.ROUTE
    ] == [wire_terminals.ROUTE_RELAY]


async def test_a_stalled_daemon_delays_no_browser_close(world: TerminalWorld) -> None:
    """The leaving browser is closed while its ROUTE still waits on the daemon's socket."""
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser = _browser_peer(world, cookie, terminal_id)
    daemon = _HeldPeer(
        wire_terminals.HOST_TERMINAL_WS_PATH.format(
            host_id=world.host_id,
            terminal_id=terminal_id,
        ),
        {"Authorization": f"Bearer {world.credential}"},
        hold="websocket.send",
    )
    tasks = [
        asyncio.create_task(_run_browser(browser, terminal_id)),
        asyncio.create_task(_run_host(daemon, world, terminal_id)),
    ]
    browser.push(Frame.ATTACH, _attach(ticket))
    assert (await browser.frame())[0] is Frame.ACK
    browser.push(Frame.INPUT, b"before\n")
    assert await daemon.frame() == (Frame.INPUT, b"before\n")
    daemon.holding = True

    # A second ATTACH breaks the protocol, so the route leaves its loop.
    browser.push(Frame.ATTACH, _attach(ticket))
    try:
        code = await asyncio.wait_for(browser.close_code(), 0.5)
    except TimeoutError:
        code = None
    daemon.release.set()
    await tasks[0]
    told = await daemon.sent()
    daemon.leave()
    await tasks[1]

    assert code == wire_terminals.CLOSE_REFUSED
    assert [
        wire_terminals.decode_route(payload)[0]
        for kind, payload in told
        if kind is Frame.ROUTE
    ] == [wire_terminals.ROUTE_RELAY]


async def test_a_browser_whose_socket_left_has_its_direct_link_taken_back(
    world: TerminalWorld,
) -> None:
    """A client that drops its socket and keeps its direct channel types no more.

    Attached to nothing, it is asked no sign-in; its socket's leaving itself sends the
    daemon ``ROUTE`` relay, on which the daemon drops the channel.
    """
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser, daemon, tasks = await _connected(world, cookie, terminal_id, ticket)
    browser.push(Frame.INPUT, b"before\n")
    assert await daemon.frame() == (Frame.INPUT, b"before\n")

    browser.leave()
    await tasks[0]
    told = await daemon.sent()
    term = terminal_relay(app).terminal(terminal_id)
    daemon.leave()
    await tasks[1]

    assert term is not None
    assert term.browser is None
    assert [
        wire_terminals.decode_route(payload)[0]
        for kind, payload in told
        if kind is Frame.ROUTE
    ] == [wire_terminals.ROUTE_RELAY]


async def test_the_host_socket_refuses_another_hosts_credential(
    world: TerminalWorld,
) -> None:
    """Bob's live host credential on ada's host closes refused and claims nothing."""
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    hers = world.host_id
    terminal_id, _ = _opened(await world.open(cookie))
    await world.join(world.cookie(await world.person("bob@x.y")), name="bobs")
    peer = _Peer(
        wire_terminals.HOST_TERMINAL_WS_PATH.format(
            host_id=hers,
            terminal_id=terminal_id,
        ),
        {"Authorization": f"Bearer {world.credential}"},
    )

    await terminal_routes.terminal_daemon_socket(
        peer.websocket,
        hers,
        terminal_id,
        TERMINAL_INSTANCE,
    )

    assert await peer.close_code() == wire_terminals.CLOSE_REFUSED
    term = terminal_relay(app).terminal(terminal_id)
    assert term is not None
    assert term.daemon is None


async def test_a_wait_is_clamped_to_its_ceiling_and_needs_the_current_instance(
    world: TerminalWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await world.person("ada@x.y")
    await world.join(world.cookie(ada))
    monkeypatch.setattr(wire_terminals, "WAIT_MAX_SEC", 0.01)

    clamped = await asyncio.wait_for(world.wait(wait_sec=1000), 10)
    stale = await world.wait(instance=uuid.uuid4())

    assert (clamped.status_code, clamped.json()) == (200, None)
    assert stale.status_code == 403


async def test_the_browser_socket_refuses_a_bad_ticket_a_reuse_a_stranger_and_a_key(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))

    async def refused(peer: _Peer, first: bytes) -> int:
        peer.push(Frame.ATTACH, first)
        await _run_browser(peer, terminal_id)
        return await peer.close_code()

    bad = _browser_peer(world, cookie, terminal_id)
    foreign_origin = _Peer(
        wire_terminals.TERMINAL_WS_PATH.format(terminal_id=terminal_id),
        world.browser(cookie, origin="https://evil.test"),
    )
    stranger = _browser_peer(world, world.cookie(bob), terminal_id)
    keyed = _Peer(
        wire_terminals.TERMINAL_WS_PATH.format(terminal_id=terminal_id),
        {"Authorization": f"Bearer {await world.key(ada)}", "Origin": TERMINAL_ORIGIN},
    )
    codes = [
        await refused(bad, _attach("x" * wire_terminals.TICKET_CHARS)),
        await refused(foreign_origin, _attach(ticket)),
        await refused(stranger, _attach(ticket)),
        await refused(keyed, _attach(ticket)),
    ]

    assert codes == [wire_terminals.CLOSE_REFUSED] * 4
    # A ticket is spent by any attempt that names it, so the opener asks for another.
    minted = await world.call(
        "POST",
        wire_terminals.TERMINAL_ATTACH_PATH.format(terminal_id=terminal_id),
        headers=world.browser(cookie),
    )
    ticket = from_plain(from_plain(minted.json(), dict[str, object])["ticket"], str)
    good = _browser_peer(world, cookie, terminal_id)
    task = asyncio.create_task(_run_browser(good, terminal_id))
    good.push(Frame.ATTACH, _attach(ticket))
    assert (await good.frame())[0] is Frame.ACK
    again = _browser_peer(world, cookie, terminal_id)
    assert await refused(again, _attach(ticket)) == wire_terminals.CLOSE_REFUSED
    good.leave()
    await task


async def test_the_host_socket_refuses_an_unknown_credential_a_stale_instance_and_a_second_claim(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, _ = _opened(await world.open(cookie))

    async def code(peer: _Peer, instance: uuid.UUID = TERMINAL_INSTANCE) -> int:
        await terminal_routes.terminal_daemon_socket(
            peer.websocket,
            world.host_id,
            terminal_id,
            instance,
        )
        return await peer.close_code()

    unknown = _daemon_peer(world, terminal_id, credential="trax_machine_x")
    stale = _daemon_peer(world, terminal_id)
    claimed = _daemon_peer(world, terminal_id)
    holder = _daemon_peer(world, terminal_id)
    task = asyncio.create_task(_run_host(holder, world, terminal_id))
    await asyncio.sleep(0.05)  # house-ignore[sleep] -- The relay signals no attach.
    codes = [await code(unknown), await code(stale, uuid.uuid4()), await code(claimed)]
    holder.leave()
    await task

    assert codes == [wire_terminals.CLOSE_REFUSED] * 3
    term = terminal_relay(app).terminal(terminal_id)
    assert term is not None
    assert term.daemon is None


async def test_a_revoke_closes_both_sockets_with_4410(world: TerminalWorld) -> None:
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser = _browser_peer(world, cookie, terminal_id)
    daemon = _daemon_peer(world, terminal_id)
    tasks = [
        asyncio.create_task(_run_browser(browser, terminal_id)),
        asyncio.create_task(_run_host(daemon, world, terminal_id)),
    ]
    browser.push(Frame.ATTACH, _attach(ticket))
    assert (await browser.frame())[0] is Frame.ACK

    path = REVOKE_PATH.format(name="gx10")
    assert (
        await world.call("POST", path, headers=world.browser(world.cookie(bob)))
    ).status_code == 403
    assert (
        await world.call("POST", path, headers=world.browser(cookie))
    ).status_code == 204
    codes = [await browser.close_code(), await daemon.close_code()]
    daemon.leave()
    browser.leave()
    await asyncio.gather(*tasks)

    assert codes == [wire_terminals.CLOSE_HOST_REVOKED] * 2
    revoked = _daemon_peer(world, terminal_id)
    await terminal_routes.terminal_daemon_socket(
        revoked.websocket,
        world.host_id,
        terminal_id,
        TERMINAL_INSTANCE,
    )
    assert await revoked.close_code() == wire_terminals.CLOSE_HOST_REVOKED


async def test_attach_mints_a_ticket_for_the_opener_and_close_stops_the_shell(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, _ = _opened(await world.open(cookie))
    daemon = _daemon_peer(world, terminal_id)
    task = asyncio.create_task(_run_host(daemon, world, terminal_id))
    await asyncio.sleep(0.05)  # house-ignore[sleep] -- The relay signals no attach.
    attach = wire_terminals.TERMINAL_ATTACH_PATH.format(terminal_id=terminal_id)
    close = wire_terminals.TERMINAL_CLOSE_PATH.format(terminal_id=terminal_id)

    stranger = await world.call(
        "POST",
        attach,
        headers=world.browser(world.cookie(bob)),
    )
    no_origin = await world.call(
        "POST",
        close,
        headers=world.browser(cookie, origin=None),
    )
    minted = await world.call("POST", attach, headers=world.browser(cookie))
    closed = await world.call("POST", close, headers=world.browser(cookie))

    assert (stranger.status_code, no_origin.status_code) == (404, 403)
    assert (
        len(from_plain(from_plain(minted.json(), dict[str, object])["ticket"], str))
        == 43
    )
    assert closed.status_code == 204
    assert await daemon.frame() == (Frame.STOP, b"")
    daemon.leave()
    await task


async def test_a_writer_enrolls_a_personal_host_only_its_owner_sees(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    bob = await world.person("bob@x.y")
    boss = await world.person("boss@x.y", role="admin")
    await world.join(world.cookie(ada), name="laptop")

    seen = {
        name: from_plain(
            (
                await world.call(
                    "GET",
                    HOSTS_PATH,
                    headers={"Cookie": world.cookie(user)},
                )
            ).json(),
            dict[str, list[dict[str, object]]],
        )["hosts"]
        for name, user in (("ada", ada), ("bob", bob), ("boss", boss))
    }

    assert [(m["name"], m["role"], m["owner"]) for m in seen["ada"]] == [
        ("laptop", "personal", "ada@x.y"),
    ]
    assert seen["bob"] == []
    assert seen["boss"] == []
    # An admin never lists it, but still takes it out of service by name.
    revoked = await world.call(
        "POST",
        REVOKE_PATH.format(name="laptop"),
        headers=world.browser(world.cookie(boss)),
    )
    assert revoked.status_code == 204
    taken = await world.call(
        "POST",
        ENROLL_PATH,
        headers=world.browser(world.cookie(bob)),
        body={"name": "laptop"},
    )
    assert taken.status_code == 403


async def test_a_token_joins_while_its_owner_is_active_and_not_after(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    enrolled = await world.call(
        "POST",
        ENROLL_PATH,
        headers=world.browser(cookie),
        body={"name": "laptop"},
    )
    token = from_plain(enrolled.json(), dict[str, str])["token"]
    async with world.store.engine.acquire() as conn:
        await conn.execute("UPDATE users SET status = 'disabled'")

    refused = await world.call(
        "POST",
        JOIN_PATH,
        headers={},
        body={
            "name": "laptop",
            "token": token,
            "instance": str(TERMINAL_INSTANCE),
            "daemon_version": "t",
        },
    )

    assert refused.status_code == 401


async def test_a_terminal_is_a_shell_and_an_open_that_asks_for_files_is_refused(
    world: TerminalWorld,
) -> None:
    """A host's files are read with its tools now, as an agent's are."""
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie, facts={"files": True})
    await world.wait()

    refused = await world.open(cookie, kind="files")
    _opened(await world.open(cookie))
    shell = from_plain((await world.wait()).json(), dict[str, object])

    assert refused.status_code == 422
    assert "kind" not in shell


async def test_the_listing_says_which_hosts_serve_tools(world: TerminalWorld) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie, name="served", facts={"tools": True})
    await world.join(cookie, name="bare")

    listed = from_plain(
        (
            await world.call(
                "GET",
                wire_terminals.TERMINAL_HOSTS_PATH,
                headers=world.browser(cookie),
            )
        ).json(),
        dict[str, object],
    )

    hosts = from_plain(listed["hosts"], list[dict[str, object]])
    assert {m["name"]: m["tools"] for m in hosts} == {"served": True, "bare": False}


async def test_the_host_is_handed_the_folder_each_shell_starts_in_as_named(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()

    refused = await world.open(cookie, cwd="project")
    assert refused.status_code == 422
    _opened(await world.open(cookie, cwd="~/project"))
    named = from_plain((await world.wait()).json(), dict[str, object])
    _opened(await world.open(cookie))
    plain = from_plain((await world.wait()).json(), dict[str, object])

    # A shell's wait names no folder unless asked, so a host on an older wire, which
    # refuses a key it does not know, opens it.
    assert (named["cwd"], "cwd" in plain) == ("~/project", False)


async def test_a_host_listing_keeps_the_folder_its_owner_named(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie, facts={"clis": ["claude"]})
    async with world.store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE hosts SET last_run_cwd = '~/work' WHERE name = 'gx10'",
        )
    listed = await world.call(
        "GET",
        wire_terminals.TERMINAL_HOSTS_PATH,
        headers=world.browser(cookie),
    )

    hosts = from_plain(
        from_plain(listed.json(), dict[str, object])["hosts"],
        list[dict[str, object]],
    )
    assert hosts[0]["cwd"] == "~/work"


async def test_the_host_list_names_the_clis_its_facts_list(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie, facts={"clis": ["claude", "git"]})

    listed = from_plain(
        (
            await world.call(
                "GET",
                wire_terminals.TERMINAL_HOSTS_PATH,
                headers=world.browser(cookie),
            )
        ).json(),
        dict[str, object],
    )

    hosts = from_plain(listed["hosts"], list[dict[str, object]])
    assert hosts[0]["clis"] == ["claude", "git"]


async def test_the_host_list_names_a_host_older_than_the_wire_supports(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie, name="old", daemon_version="0.1.8")
    await world.join(cookie, name="new", daemon_version="0.1.10")
    await world.join(cookie, name="source", daemon_version="")

    listed = from_plain(
        (
            await world.call(
                "GET",
                wire_terminals.TERMINAL_HOSTS_PATH,
                headers=world.browser(cookie),
            )
        ).json(),
        dict[str, object],
    )

    assert {
        from_plain(each["name"], str): each["daemon_outdated"]
        for each in from_plain(listed["hosts"], list[dict[str, object]])
    } == {"old": True, "new": False, "source": False}


async def test_the_servers_stun_list_reaches_the_open_the_attach_and_the_host_wait(
    world: TerminalWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    monkeypatch.setattr(terminal_relay(app), "ice_servers", ("stun:s.test:3478",))

    opened = await world.open(cookie)
    offered = await world.wait()
    attach = wire_terminals.TERMINAL_ATTACH_PATH.format(terminal_id=_opened(opened)[0])
    minted = await world.call("POST", attach, headers=world.browser(cookie))

    for response in (opened, offered, minted):
        assert from_plain(response.json(), dict[str, object])["ice_servers"] == [
            "stun:s.test:3478",
        ]


async def test_a_retried_open_of_a_terminal_that_ended_is_gone(
    world: TerminalWorld,
) -> None:
    """The retry gets the first try's terminal back, and that one has ended."""
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    headers = {**world.browser(cookie), "Idempotency-Key": str(uuid.uuid4())}
    body = {"host": "gx10", "rows": 24, "cols": 80}
    terminal_id, _ticket = _opened(
        await world.call(
            "POST",
            wire_terminals.TERMINALS_PATH,
            headers=headers,
            body=body,
        ),
    )
    closed = await world.call(
        "POST",
        wire_terminals.TERMINAL_CLOSE_PATH.format(terminal_id=terminal_id),
        headers=world.browser(cookie),
    )

    retried = await world.call(
        "POST",
        wire_terminals.TERMINALS_PATH,
        headers=headers,
        body=body,
    )

    assert closed.status_code == 204
    assert (retried.status_code, retried.json()) == (
        410,
        {"detail": "The terminal opened by this request has ended"},
    )


async def test_a_browser_socket_with_no_valid_sign_in_is_refused(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser = _Peer(
        wire_terminals.TERMINAL_WS_PATH.format(terminal_id=terminal_id),
        world.browser("trax_session=forged"),
    )
    browser.push(Frame.ATTACH, _attach(ticket))

    await _run_browser(browser, terminal_id)

    assert await browser.close_code() == wire_terminals.CLOSE_REFUSED
    assert terminal_relay(app).terminal(terminal_id) is not None


async def test_a_browser_that_breaks_a_frame_rule_is_closed(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser, daemon, tasks = await _connected(world, cookie, terminal_id, ticket)

    browser.push(Frame.RESIZE, b"not a winsize")
    closed = await browser.close_code()
    browser.leave()
    await tasks[0]
    daemon.leave()
    await tasks[1]

    assert closed == wire_terminals.CLOSE_REFUSED


async def test_a_browser_taken_over_by_another_reads_no_more_of_its_own(
    world: TerminalWorld,
) -> None:
    """Its next frame finds another browser holds the terminal, and it closes."""
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    first, daemon, tasks = await _connected(world, cookie, terminal_id, ticket)
    minted = await world.call(
        "POST",
        wire_terminals.TERMINAL_ATTACH_PATH.format(terminal_id=terminal_id),
        headers=world.browser(cookie),
    )
    second = _browser_peer(world, cookie, terminal_id)
    second_task = asyncio.create_task(_run_browser(second, terminal_id))
    second.push(
        Frame.ATTACH,
        _attach(
            from_plain(from_plain(minted.json(), dict[str, object])["ticket"], str),
        ),
    )
    assert (await second.frame())[0] is Frame.ACK
    assert await first.close_code() == wire_terminals.CLOSE_TAKEN_OVER

    first.push(Frame.INPUT, b"stale\n")
    await tasks[0]
    second.push(Frame.INPUT, b"live\n")

    typed = await daemon.frame()
    while typed[0] is Frame.ROUTE:
        typed = await daemon.frame()
    assert typed == (Frame.INPUT, b"live\n")
    second.leave()
    daemon.leave()
    await asyncio.gather(second_task, tasks[1])


async def _ready_host(
    peer: _Peer,
    world: TerminalWorld,
    terminal_id: uuid.UUID,
) -> None:
    """Run a host socket that acknowledges its start before it claims the terminal."""
    await terminal_routes.terminal_daemon_socket(
        peer.websocket,
        world.host_id,
        terminal_id,
        TERMINAL_INSTANCE,
        ready=True,
    )


async def test_a_ready_host_whose_first_frame_is_no_ack_is_refused(
    world: TerminalWorld,
) -> None:
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, _ticket = _opened(await world.open(cookie))
    daemon = _daemon_peer(world, terminal_id)
    daemon.push(Frame.OUTPUT, b"$ ")

    await _ready_host(daemon, world, terminal_id)

    assert await daemon.close_code() == wire_terminals.CLOSE_REFUSED
    term = terminal_relay(app).terminal(terminal_id)
    assert term is not None
    assert term.daemon is None


async def test_a_host_socket_taken_over_while_starting_relays_no_more(
    world: TerminalWorld,
) -> None:
    """A second ready socket takes the start; the first one's next frame ends its relay."""
    ada = await world.person("ada@x.y")
    cookie = world.cookie(ada)
    await world.join(cookie)
    await world.wait()
    terminal_id, ticket = _opened(await world.open(cookie))
    browser = _browser_peer(world, cookie, terminal_id)
    browser_task = asyncio.create_task(_run_browser(browser, terminal_id))
    browser.push(Frame.ATTACH, _attach(ticket))
    assert (await browser.frame())[0] is Frame.ACK
    first = _daemon_peer(world, terminal_id)
    first_task = asyncio.create_task(_ready_host(first, world, terminal_id))
    first.push(Frame.ACK)
    assert await first.frame() == (Frame.ACK, b"")
    second = _daemon_peer(world, terminal_id)
    second_task = asyncio.create_task(_ready_host(second, world, terminal_id))
    second.push(Frame.ACK)
    assert await second.frame() == (Frame.ACK, b"")
    assert await first.close_code() == wire_terminals.CLOSE_TAKEN_OVER

    first.push(Frame.OUTPUT, b"stale")
    await first_task
    second.push(Frame.ACK)
    second.push(Frame.OUTPUT, b"live")

    assert await browser.frame() == (Frame.OUTPUT, b"live")
    second.leave()
    browser.leave()
    await asyncio.gather(browser_task, second_task)


def _names(listing: httpx2.Response) -> list[str]:
    """Return the name of each host a listing answered."""
    return [host.name for host in TerminalHosts.model_validate(listing.json()).hosts]


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
