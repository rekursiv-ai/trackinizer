"""The session relay, rule by rule: a scripted process socket, scripted viewers, no server."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Final, override
from uuid import UUID

import asyncio
import logging

from treekle import from_plain

import pydantic
import pytest

from trackinizer.sagent.journal.types import AgentMessage, stored_names
from trackinizer.server import session_relay
from trackinizer.server.session_relay import (
    BAD_FRAME,
    NOT_UP,
    Allowed,
    HostRevokedError,
    InputRefusedError,
    NotLiveError,
    SessionRelay,
    process_frame,
)
from trackinizer.wire import wire_terminals
from trackinizer.wire.wire_session_ir import RecordBody
from trackinizer.wire.wire_session_relay import (
    MAX_FRAME_BYTES,
    AgentProcess,
    AgentState,
    EventLine,
    Hello,
    Input,
    NewInput,
    Opened,
    ProcessEnded,
    ProcessLine,
    ProcessSpec,
    RecordLine,
    ServeSession,
    Setting,
    SettingsLine,
    StateLine,
    StopProcess,
)


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from trackinizer.server.session_relay import Fallback
    from trackinizer.wire.wire_session_relay import ViewerFrame


pytestmark = pytest.mark.asyncio

_SESSION: Final = UUID(int=1)
_PROCESS: Final = UUID(int=2)
_OTHER: Final = UUID(int=3)
_HOST: Final = UUID(int=4)
_LAPTOP: Final = UUID(int=5)
_ENDED: Final = UUID(int=6)
_SINCE: Final = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
_STATE: Final = StateLine(state=AgentState(line="[3s]", busy=True, since=_SINCE))
_SETTINGS: Final = SettingsLine(settings=(Setting(name=("model",), help_short="M"),))
_HALT: Final = NewInput(kind="ModelHalt", payload={"py/object": "ModelHalt"})
_AUTHOR: Final = "ada@x.y"


class _Socket:
    """A process socket the test scripts: what it reads pushed in, what it was sent read out."""

    def __init__(self) -> None:
        self._received: asyncio.Queue[str | bytes | int] = asyncio.Queue()
        self._sent: asyncio.Queue[str] = asyncio.Queue()
        self.closed: asyncio.Future[tuple[int, str]] = (
            asyncio.get_running_loop().create_future()
        )

    def push(self, frame: pydantic.BaseModel | str | bytes | int) -> None:
        """Have the process send ``frame``, or close with it when it is a code."""
        self._received.put_nowait(
            frame.model_dump_json() if isinstance(frame, pydantic.BaseModel) else frame,
        )

    async def receive(self) -> str | bytes | int:
        return await self._received.get()

    async def send_text(self, text: str) -> None:
        if self.closed.done():
            raise ConnectionError
        self._sent.put_nowait(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if not self.closed.done():
            self.closed.set_result((code, reason))

    async def input(self) -> Input:
        """Return the next input the relay sent the process."""
        return Input.model_validate_json(await asyncio.wait_for(self._sent.get(), 1))

    def sent(self) -> int:
        """Return how many inputs wait unread."""
        return self._sent.qsize()

    async def close_code(self) -> int:
        """Return the code the relay closed this socket with."""
        code, _ = await asyncio.wait_for(asyncio.shield(self.closed), 1)
        return code


async def _always() -> bool:
    """Answer yes: a rule that always holds."""
    return True


async def _here() -> bool:
    """Answer no: a wait's caller that is still there."""
    return False


async def _gone() -> bool:
    """Answer yes: a wait's caller that has gone."""
    return True


class _Viewer:
    """One viewer's stream, read a frame at a time."""

    def __init__(
        self,
        relay: SessionRelay,
        session_id: UUID = _SESSION,
        *,
        allowed: Allowed = _always,
    ) -> None:
        self._frames: AsyncIterator[ViewerFrame] = relay.lines(
            session_id,
            allowed=allowed,
        )

    async def next(self) -> ViewerFrame:
        return await asyncio.wait_for(anext(self._frames), 1)

    async def process(self) -> AgentProcess:
        """Return the next frame, which must be a process change."""
        frame = await self.next()
        assert isinstance(frame, ProcessLine), frame
        return frame.process

    async def ended(self) -> bool:
        """Say whether the stream ends next."""
        try:
            _ = await self.next()
        except StopAsyncIteration:
            return True
        return False


def _hello(
    process: UUID = _PROCESS,
    *,
    host: str = "laptop",
    version: str = "1.2",
) -> Hello:
    return Hello(process_id=process, version=version, host=host)


def _serve(
    relay: SessionRelay,
    socket: _Socket,
    *,
    session_id: UUID = _SESSION,
    process: UUID = _PROCESS,
    host: str = "laptop",
    version: str = "1.2",
    host_id: UUID | None = None,
    remote: bool = False,
    allowed: Allowed = _always,
    key: UUID | None = None,
    minted: bool = False,
) -> asyncio.Future[None]:
    """Run the process socket's route, as the server runs it, in a task of its own."""
    return asyncio.ensure_future(
        relay.serve_process(
            session_id,
            socket,
            _hello(process, host=host, version=version),
            host_id=host_id,
            remote=remote,
            allowed=allowed,
            key=key,
            minted=minted,
        ),
    )


def _start(
    relay: SessionRelay,
    *,
    session_id: UUID = _SESSION,
    process: UUID = _PROCESS,
    spec: ProcessSpec | None = None,
    host_id: UUID = _HOST,
    remote: bool = False,
    watcher: bool = False,
    fallback: Fallback | None = None,
    told: Input | None = None,
) -> AgentProcess:
    return relay.start(
        session_id,
        ProcessSpec(login_host="laptop") if spec is None else spec,
        process_id=process,
        host_id=host_id,
        host="lab-box",
        token=f"key-{process.hex}",
        remote=remote,
        watcher=watcher,
        fallback=fallback,
        told=told,
    )


def _event(kind: str = "ModelResponseTextStreamed", text: str = "hi") -> EventLine:
    return EventLine(kind=kind, payload={"text": text})


async def _attached(
    relay: SessionRelay,
    viewer: _Viewer,
    socket: _Socket,
    *,
    allowed: Allowed = _always,
) -> asyncio.Future[None]:
    """Serve ``socket`` and return once the viewer is told it attached."""
    served = _serve(relay, socket, allowed=allowed)
    assert (await viewer.process()).state == "attached"
    return served


async def _ready(viewer: _Viewer, socket: _Socket) -> None:
    """Have the process say what its agent does, as one whose agent is built first does."""
    socket.push(_STATE)
    assert await viewer.next() == _STATE


def _line(text: str) -> NewInput:
    """Return a person's line, as Chat posts it."""
    return NewInput(
        kind="UserMessage",
        payload={"py/object": "UserMessage", "content": text},
    )


def _told(text: str) -> Input:
    """Return the line the server tells the agent a start brings up."""
    return Input(
        id=UUID(int=77),
        author=_AUTHOR,
        kind="UserMessage",
        payload={"py/object": "UserMessage", "content": text},
    )


def _words(sent: Input) -> str:
    """Return the words of a line the process was sent."""
    return from_plain(sent.payload, dict[str, str])["content"]


async def test_a_started_process_attaches_on_the_hosts_the_relay_holds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = _start(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()

    _ = _serve(relay, _Socket(), host="somewhere-else", host_id=_LAPTOP)
    process = await viewer.process()

    assert (process.process_id, process.host, process.login_host) == (
        _PROCESS,
        "lab-box",
        "laptop",
    )
    assert (process.state, process.reason, process.version) == ("attached", "", "1.2")
    assert (
        f"process attached: session={_SESSION} process={_PROCESS} host=lab-box"
        in _said(caplog)
    )
    # The host is the start's, not the Hello's: a revoke of the Hello's host stops nothing.
    assert await relay.stop_host(_LAPTOP) == []
    assert relay.process(_SESSION) == process


async def test_a_process_whose_socket_dropped_attaches_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tick(monkeypatch)
    relay = SessionRelay()
    _ = _start(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    await _ready(viewer, socket)

    socket.push(1006)
    await served
    dropped = await viewer.process()
    _ = await _attached(relay, viewer, _Socket())

    process = relay.process(_SESSION)
    assert process is not None
    assert (process.process_id, process.host, process.state) == (
        _PROCESS,
        "lab-box",
        "attached",
    )
    # Attached again from now, with no reason left of its drop.
    assert (dropped.reason, process.reason) == ("disconnected", "")
    assert process.since > dropped.since


async def test_a_process_nobody_started_here_is_one_a_person_started() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    assert await viewer.next() == Opened()

    _ = _serve(relay, _Socket(), process=_OTHER, host="laptop", host_id=_LAPTOP)
    process = await viewer.process()

    assert (process.process_id, process.host, process.login_host, process.state) == (
        _OTHER,
        "laptop",
        "",
        "attached",
    )
    assert process.version == "1.2"
    # It is known by the host the route found for it.
    await relay.stop_host(_LAPTOP)
    assert (await viewer.process()).reason == "host revoked"


async def test_a_hello_from_a_process_that_was_stopped_is_told_it_ended() -> None:
    relay = SessionRelay()
    _ = _start(relay)
    _ = await relay.stop(_SESSION)

    socket = _Socket()
    await _serve(relay, socket)

    assert await socket.close_code() == wire_terminals.CLOSE_ENDED
    process = relay.process(_SESSION)
    assert process is not None
    assert (process.state, process.reason) == ("detached", "stopped")


@pytest.mark.parametrize("minted", [True, False], ids=["a start's", "a person's"])
async def test_a_process_a_start_replaced_is_told_it_ended_once_its_successor_fails(
    *,
    minted: bool,
) -> None:
    """A move stops its source, which keeps its key a minute to upload its last records.

    Its successor failing leaves the session detached, which a person's own process
    may then take; a process whose key a start minted serves only as that start.
    """
    relay = SessionRelay()
    _ = _start(relay)
    _ = await relay.stop(_SESSION)
    _ = _start(relay, process=_OTHER)
    assert relay.give_up(_SESSION, process_id=_OTHER, taken=False)
    socket = _Socket()
    viewer = _Viewer(relay)
    _ = await viewer.next()

    served = _serve(relay, socket, minted=minted)
    if minted:
        assert await socket.close_code() == wire_terminals.CLOSE_ENDED
        await asyncio.wait_for(served, 1)
    else:
        _ = await viewer.process()

    process = relay.process(_SESSION)
    assert process is not None
    if minted:
        assert (process.process_id, process.state) == (_OTHER, "detached")
    else:
        assert (process.process_id, process.state) == (_PROCESS, "attached")


@pytest.mark.parametrize(
    "frame",
    [
        "not json",
        b"{}",
        '{"type": "record", "part": 0, "record": {"idx": 0, "kind": "X"}}',
        _hello().model_dump_json(),
        EventLine(kind="X", payload={"text": "x" * MAX_FRAME_BYTES}).model_dump_json(),
    ],
    ids=[
        "not JSON",
        "binary",
        "a line only the server writes",
        "a second Hello",
        "too long",
    ],
)
async def test_a_frame_the_wire_does_not_allow_closes_the_socket_as_a_bad_one(
    caplog: pytest.LogCaptureFixture,
    frame: str | bytes,
) -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)

    socket.push(frame)
    await served

    assert socket.closed.result() == (
        BAD_FRAME,
        "the server reads one JSON line a frame",
    )
    assert (await viewer.process()).reason == "disconnected"
    assert f"process sent a bad frame: session={_SESSION} bytes={len(frame)}" in [
        record.getMessage() for record in caplog.records
    ]


@pytest.mark.parametrize(
    ("received", "frame"),
    [
        (_STATE.model_dump_json(), _STATE),
        (1000, None),
        (b"{}", None),
        ("x" * (MAX_FRAME_BYTES + 1), None),
        ('{"type": "hello"}', None),
    ],
)
async def test_a_frame_is_read_whole_or_not_at_all(
    received: str | bytes | int,
    frame: StateLine | None,
) -> None:
    assert process_frame(received) == frame


async def test_another_process_is_refused_while_one_starts_or_serves(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = _start(relay)
    starting = _Socket()
    await _serve(relay, starting, process=_OTHER)
    assert await starting.close_code() == wire_terminals.CLOSE_TAKEN_OVER
    assert (
        f"process refused: session={_SESSION} process={_OTHER} "
        f"code={wire_terminals.CLOSE_TAKEN_OVER}"
    ) in _said(caplog)

    viewer = _Viewer(relay)
    _ = await viewer.next()
    _ = await _attached(relay, viewer, _Socket())
    attached = _Socket()
    await _serve(relay, attached, process=_OTHER)

    assert await attached.close_code() == wire_terminals.CLOSE_TAKEN_OVER
    process = relay.process(_SESSION)
    assert process is not None
    assert (process.process_id, process.state) == (_PROCESS, "attached")


async def test_what_a_socket_does_while_attached_runs_once_taken_and_ends_with_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refused socket starts none of it; a failure is logged, the socket served on."""
    relay = SessionRelay()
    _ = _start(relay)
    ran: list[str] = []
    ended = asyncio.Event()

    async def attached(name: str, *, fails: bool = False) -> None:
        ran.append(name)
        if fails:
            raise RuntimeError(name)
        try:
            _ = await asyncio.Event().wait()
        finally:
            ended.set()

    refused = _Socket()
    await relay.serve_process(
        _SESSION,
        refused,
        _hello(_OTHER),
        host_id=None,
        remote=False,
        allowed=_always,
        attached=partial(attached, "refused"),
    )
    viewer = _Viewer(relay)
    _ = await viewer.next()
    taken = _Socket()
    serving = asyncio.ensure_future(
        relay.serve_process(
            _SESSION,
            taken,
            _hello(),
            host_id=None,
            remote=False,
            allowed=_always,
            attached=partial(attached, "taken"),
        ),
    )
    assert (await viewer.process()).state == "attached"
    await _ready(viewer, taken)
    taken.push(1000)
    await asyncio.wait_for(serving, 1)
    failing = _Socket()
    serving = asyncio.ensure_future(
        relay.serve_process(
            _SESSION,
            failing,
            _hello(_OTHER),
            host_id=None,
            remote=False,
            allowed=_always,
            attached=partial(attached, "failing", fails=True),
        ),
    )
    assert (await viewer.process()).state == "detached"
    assert (await viewer.process()).state == "attached"
    failing.push(_event().model_dump_json())
    assert isinstance(await viewer.next(), EventLine)
    failing.push(1000)
    await asyncio.wait_for(serving, 1)

    assert await refused.close_code() == wire_terminals.CLOSE_TAKEN_OVER
    assert ran == ["taken", "failing"]
    assert ended.is_set()
    [failed] = [
        record
        for record in caplog.records
        if record.getMessage() == f"work while attached failed: session={_SESSION}"
    ]
    assert isinstance(failed.exc_info, tuple)
    assert repr(failed.exc_info[1]) == repr(RuntimeError("failing"))


async def test_the_same_process_again_replaces_its_old_socket_closing_it_without_a_code() -> (
    None
):
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    old = _Socket()
    first = await _attached(relay, viewer, old)

    new = _Socket()
    _ = _serve(relay, new, version="1.3")
    await first

    assert await old.close_code() == 1000
    assert relay.send_input(_SESSION, _HALT, author="ada@x.y") == _HALT.id
    assert (await new.input()).id == _HALT.id
    process = relay.process(_SESSION)
    assert process is not None
    # Its client may have been upgraded meanwhile: the new socket's Hello says so.
    assert (process.state, process.version) == ("attached", "1.3")


async def test_once_the_process_is_detached_the_next_to_attach_holds_the_session() -> (
    None
):
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    socket.push(1000)
    await served
    _ = await viewer.process()

    _ = _serve(relay, _Socket(), process=_OTHER)
    process = await viewer.process()

    assert (process.process_id, process.state) == (_OTHER, "attached")


async def test_each_line_reaches_every_viewer_as_it_arrives_unread() -> None:
    relay = SessionRelay()
    first, second = _Viewer(relay), _Viewer(relay)
    _ = await first.next(), await second.next()
    socket = _Socket()
    _ = await _attached(relay, first, socket)
    _ = await second.process()
    # A payload of any JSON shape passes as it came: the relay reads none of it.
    event = EventLine(
        kind="Unknown",
        payload={"py/object": "X", "nested": [1, {"a": None}]},
    )

    for line in (event, _STATE, _SETTINGS):
        socket.push(line)
        assert await first.next() == line
        assert await second.next() == line


async def test_the_last_state_and_settings_are_kept_for_the_next_viewer() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    later = StateLine(state=AgentState(line="[4s]", busy=False, since=_SINCE))
    for line in (_STATE, _SETTINGS, later):
        socket.push(line)
        _ = await viewer.next()

    opened = await _Viewer(relay).next()

    assert isinstance(opened, Opened)
    assert (opened.state, opened.settings) == (later.state, _SETTINGS.settings)
    assert opened.process == relay.process(_SESSION)


async def test_the_state_is_the_attached_process_s_last_and_goes_with_it() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    before = relay.state(_SESSION)
    socket.push(_STATE)
    _ = await viewer.next()
    sent = relay.state(_SESSION)
    socket.push(1000)
    await served
    assert (await viewer.process()).state == "detached"

    assert (before, sent, relay.state(_SESSION)) == (None, _STATE.state, None)
    assert relay.state(_OTHER) is None


async def test_stored_records_reach_viewers_and_are_not_kept() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    records = [RecordBody(idx=4, kind="UserMessage"), RecordBody(idx=5, kind="X")]

    relay.publish_records(_SESSION, part=2, records=records)

    assert [await viewer.next(), await viewer.next()] == [
        RecordLine(part=2, record=record) for record in records
    ]
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    socket.push(_event("ModelResponseStarted"))
    _ = await viewer.next()
    late = _Viewer(relay)
    assert isinstance(await late.next(), Opened)
    assert await late.next() == _event("ModelResponseStarted")


# A process started before a record class was renamed, or after it against a server
# not yet renamed, names an agent's line to the user by the class's other name; a
# viewer knows the class by the one name it bears here, as it does a stored record's.
async def test_an_event_named_by_a_renamed_class_s_other_name_is_told_by_the_name_it_bears() -> (
    None
):
    name = AgentMessage.__name__
    (other,) = (n for n in stored_names(name) if n != name)
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)

    socket.push(_event(other, "to the user"))
    socket.push(_event("ModelIdle"))

    assert [await viewer.next(), await viewer.next()] == [
        _event(name, "to the user"),
        _event("ModelIdle"),
    ]


async def test_a_session_is_watched_while_a_viewer_follows_it() -> None:
    relay = SessionRelay()
    assert not relay.watched(_SESSION)
    _ = _start(relay)
    assert not relay.watched(_SESSION)

    viewer = _Viewer(relay)
    _ = await viewer.next()

    assert relay.watched(_SESSION)


async def test_records_for_a_session_nobody_watches_go_nowhere() -> None:
    relay = SessionRelay()

    relay.publish_records(_SESSION, part=0, records=[RecordBody(idx=0, kind="X")])

    assert relay.process(_SESSION) is None


async def test_what_the_server_says_reaches_each_viewer_now_and_is_not_kept() -> None:
    relay = SessionRelay()
    said = _event("CommandOutput")
    relay.tell(_SESSION, said)
    viewer = _Viewer(relay)
    _ = await viewer.next()

    relay.tell(_SESSION, said)

    assert await viewer.next() == said
    late = _Viewer(relay)
    assert isinstance(await late.next(), Opened)
    relay.tell(_SESSION, _event("ModelResponseStarted"))
    assert await late.next() == _event("ModelResponseStarted")


async def test_a_late_viewer_gets_the_reply_since_its_model_call_then_live_lines() -> (
    None
):
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    sent = [
        _event("ModelResponseTextStreamed", "before any call"),
        _event("ModelResponseStarted", "first"),
        _event("ModelResponseTextStreamed", "of the first call"),
        _event("ModelResponseStarted", "second"),
        _event("ModelResponseTextStreamed", "a"),
        _STATE,
        _event("ModelResponseTextStreamed", "b"),
    ]
    for line in sent:
        socket.push(line)
        _ = await viewer.next()

    late = _Viewer(relay)
    opened = await late.next()
    kept = [await late.next() for _ in range(3)]
    socket.push(_event("ModelResponseTextStreamed", "c"))

    assert isinstance(opened, Opened)
    assert opened.state == _STATE.state
    assert kept == [sent[3], sent[4], sent[6]]
    assert await late.next() == _event("ModelResponseTextStreamed", "c")


async def test_every_connect_starts_again_with_no_cursor() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    for line in (_event("ModelResponseStarted"), _event()):
        socket.push(line)
        _ = await viewer.next()

    for _ in range(2):
        again = _Viewer(relay)
        assert isinstance(await again.next(), Opened)
        assert [await again.next(), await again.next()] == [
            _event("ModelResponseStarted"),
            _event(),
        ]


async def test_past_its_budget_the_reply_is_kept_no_more_until_the_next_call() -> None:
    call = _event("ModelResponseStarted")
    budget = len(call.model_dump_json().encode()) + len(
        _event().model_dump_json().encode(),
    )
    relay = SessionRelay(kept_bytes=budget)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)

    async def kept_after(*lines: EventLine) -> list[ViewerFrame]:
        for line in lines:
            socket.push(line)
            _ = await viewer.next()
        late = _Viewer(relay)
        _ = await late.next()
        socket.push(_STATE)
        _ = await viewer.next()
        return [frame async for frame in _until_state(late)]

    assert await kept_after(call, _event()) == [call, _event()]
    assert await kept_after(_event()) == []
    assert await kept_after(_event()) == []
    assert await kept_after(call) == [call]


async def test_a_finished_reply_is_kept_no_more_until_the_next_model_call() -> None:
    """It is a record once complete, stored or about to be: replayed, it shows twice."""
    end = "ModelResponseCompleted"
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    call = _event("ModelResponseStarted")
    for line in (call, _event(), _event(end), _event("ToolCallStarted")):
        socket.push(line)
        _ = await viewer.next()

    finished = _Viewer(relay)
    _ = await finished.next()
    socket.push(_STATE)
    _ = await viewer.next()
    replayed = [frame async for frame in _until_state(finished)]
    socket.push(call)
    _ = await viewer.next()
    again = _Viewer(relay)
    _ = await again.next()

    assert replayed == []
    assert await again.next() == call


async def _until_state(viewer: _Viewer) -> AsyncIterator[ViewerFrame]:
    """Yield a viewer's frames up to the next state line, which marks the end."""
    while not isinstance(frame := await viewer.next(), StateLine):
        yield frame


async def test_a_viewer_too_far_behind_is_closed_and_others_go_on() -> None:
    relay = SessionRelay(viewer_lag=2)
    slow, quick = _Viewer(relay), _Viewer(relay)
    _ = await slow.next(), await quick.next()
    records = [RecordBody(idx=index, kind="X") for index in range(3)]

    for record in records[:2]:
        relay.publish_records(_SESSION, part=0, records=[record])
        _ = await quick.next()
    relay.publish_records(_SESSION, part=0, records=records[2:] * 2)

    assert await slow.ended()
    assert [await quick.next(), await quick.next()] == [
        RecordLine(part=0, record=records[2]),
    ] * 2


async def test_a_viewer_just_within_its_lag_is_kept() -> None:
    relay = SessionRelay(viewer_lag=2)
    viewer = _Viewer(relay)
    _ = await viewer.next()

    relay.publish_records(
        _SESSION,
        part=0,
        records=[RecordBody(idx=index, kind="X") for index in range(2)],
    )

    assert [(await viewer.next()).type for _ in range(2)] == ["record", "record"]


async def test_a_viewer_one_line_past_its_lag_is_closed_and_reads_none_of_them() -> (
    None
):
    relay = SessionRelay(viewer_lag=2)
    viewer = _Viewer(relay)
    _ = await viewer.next()

    relay.publish_records(
        _SESSION,
        part=0,
        records=[RecordBody(idx=index, kind="X") for index in range(3)],
    )

    assert await viewer.ended()


def _sized_line(size: int) -> EventLine:
    """Return an event line that is ``size`` bytes as the process sends it."""
    pad = size - len(_event(text="").model_dump_json().encode())
    return _event(text="x" * pad)


async def test_a_viewer_whose_unread_lines_pass_their_bytes_is_closed() -> None:
    """Lines, not their bytes, were the only bound: 1024 frames of 2 MiB each."""
    relay = SessionRelay(viewer_bytes=1_000)
    slow, reading = _Viewer(relay), _Viewer(relay)
    _ = await slow.next(), await reading.next()
    socket = _Socket()
    _ = _serve(relay, socket)
    _ = await slow.process(), await reading.process()

    for _ in range(2):
        socket.push(_sized_line(450))
        assert isinstance(await reading.next(), EventLine)
    # A record counts as it is read: what the viewer is sent.
    relay.publish_records(_SESSION, part=0, records=[RecordBody(idx=0, kind="X")])
    assert isinstance(await reading.next(), RecordLine)

    # Two lines and the record pass 1,000 bytes: it is closed, reading none of them.
    assert await slow.ended()


async def test_a_viewer_that_reads_its_lines_has_their_bytes_back() -> None:
    relay = SessionRelay(viewer_bytes=1_000)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = _serve(relay, socket)
    _ = await viewer.process()

    for _ in range(3):
        socket.push(_sized_line(450))
        assert isinstance(await viewer.next(), EventLine)
    # All it read is its own again: a line of the whole budget, unread, still fits.
    socket.push(_sized_line(1_000))
    assert await viewer.next() == _sized_line(1_000)
    socket.push(_STATE)

    assert await viewer.next() == _STATE


async def test_an_input_reaches_the_process_with_its_author_once() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    new = NewInput(kind="UserMessage", payload={"content": "hi"})

    assert relay.send_input(_SESSION, new, author="ada@x.y") == new.id
    sent = await socket.input()

    assert (sent.id, sent.author, sent.kind, sent.payload) == (
        new.id,
        "ada@x.y",
        "UserMessage",
        {"content": "hi"},
    )
    assert socket.sent() == 0
    assert (sent.recipient, sent.booked) == ("", None)


async def test_an_input_names_the_agent_it_is_for_and_how_it_was_booked() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    new = NewInput(kind="UserMessage", payload={"content": "status?"})

    _ = relay.send_input(
        _SESSION,
        new,
        author="worker#415",
        recipient="lead",
        booked="ask",
    )
    sent = await socket.input()

    assert (sent.author, sent.recipient, sent.booked) == ("worker#415", "lead", "ask")


async def test_the_key_a_process_holds_its_socket_with_is_told_while_attached() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    key = UUID(int=70)
    socket = _Socket()
    served = _serve(relay, socket, key=key)
    _ = await viewer.process()
    keyless = _serve(relay, _Socket(), session_id=_OTHER, process=_ENDED)
    await asyncio.sleep(0)

    other = relay.process(_OTHER)
    assert other is not None
    assert other.state == "attached"
    attached = (relay.socket_key(_SESSION), relay.socket_key(_OTHER))
    socket.push(1000)
    await served
    _ = keyless.cancel()

    assert attached == (key, None)
    assert (relay.socket_key(_SESSION), relay.socket_key(_LAPTOP)) == (None, None)


async def test_inputs_are_held_while_the_process_starts_then_sent_in_order() -> None:
    relay = SessionRelay(held_inputs=2)
    _ = _start(relay)
    held = [NewInput(kind="UserMessage", payload={"n": n}) for n in range(2)]
    for new in held:
        _ = relay.send_input(_SESSION, new, author="ada@x.y")

    with pytest.raises(
        InputRefusedError,
        match=r"^The queue is full \(2 pending\)\. Try again when the agent starts\.$",
    ):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")
    socket = _Socket()
    _ = _serve(relay, socket)
    socket.push(_STATE)

    assert [(await socket.input()).id for _ in held] == [new.id for new in held]


async def test_by_default_a_start_holds_256_inputs_and_a_viewer_lags_1024_lines() -> (
    None
):
    relay = SessionRelay()
    _ = _start(relay)
    for _ in range(256):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")
    with pytest.raises(InputRefusedError, match=r"queue is full \(256 pending\)"):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")
    viewer = _Viewer(relay)
    _ = await viewer.next()

    records = [RecordBody(idx=index, kind="X") for index in range(1024)]
    relay.publish_records(_SESSION, part=0, records=records)
    kept = [await viewer.next() for _ in range(1024)]
    relay.publish_records(_SESSION, part=0, records=[*records, records[0]])

    assert len(kept) == 1024
    assert await viewer.ended()


def _sized(size: int) -> NewInput:
    """Return a line whose input, as the relay sends it, is ``size`` bytes."""
    empty = Input(
        id=_HALT.id,
        author="ada@x.y",
        kind="UserMessage",
        payload={"content": ""},
    )
    pad = size - len(empty.model_dump_json().encode())
    return NewInput(id=_HALT.id, kind="UserMessage", payload={"content": "x" * pad})


async def test_an_input_larger_than_a_frame_is_refused_whole() -> None:
    """The process reads no frame past it: sent, it would end the process's socket."""
    relay = SessionRelay()
    _ = _start(relay)

    with pytest.raises(
        InputRefusedError,
        match=rf"^This message is {MAX_FRAME_BYTES + 1:,} bytes\. "
        rf"Reduce it to {MAX_FRAME_BYTES:,} bytes or less\.$",
    ):
        _ = relay.send_input(_SESSION, _sized(MAX_FRAME_BYTES + 1), author="ada@x.y")

    assert relay.send_input(_SESSION, _sized(MAX_FRAME_BYTES), author="ada@x.y")


async def test_inputs_held_while_the_process_starts_stop_at_their_bytes() -> None:
    relay = SessionRelay(input_bytes=1_000)
    _ = _start(relay)
    _ = relay.send_input(_SESSION, _sized(600), author="ada@x.y")

    with pytest.raises(
        InputRefusedError,
        match=r"^The queue has 600 of 1,000 bytes in use\. Try again in a moment\.$",
    ):
        _ = relay.send_input(_SESSION, _sized(401), author="ada@x.y")
    _ = relay.send_input(_SESSION, _sized(400), author="ada@x.y")
    socket = _Unread()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    _ = await _attached(relay, viewer, socket)
    await _ready(viewer, socket)

    # Once its agent is up they wait on its socket, unread, and still count.
    with pytest.raises(
        InputRefusedError,
        match=r"^The queue has 1,000 of 1,000 bytes in use\.",
    ):
        _ = relay.send_input(_SESSION, _sized(1), author="ada@x.y")
    socket.reading.set()
    assert [len((await socket.input()).model_dump_json()) for _ in range(2)] == [
        600,
        400,
    ]


class _Unread(_Socket):
    """A process socket whose peer reads nothing until the test lets it."""

    def __init__(self) -> None:
        super().__init__()
        self.reading = asyncio.Event()

    @override
    async def send_text(self, text: str) -> None:
        _ = await self.reading.wait()
        await super().send_text(text)


async def test_inputs_a_process_has_not_read_stop_at_their_bytes_until_it_reads() -> (
    None
):
    relay = SessionRelay(input_bytes=1_000)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Unread()
    _ = await _attached(relay, viewer, socket)
    for _ in range(2):
        _ = relay.send_input(_SESSION, _sized(500), author="ada@x.y")
    await asyncio.sleep(0)

    with pytest.raises(
        InputRefusedError,
        match=r"^The queue has 1,000 of 1,000 bytes in use\.",
    ):
        _ = relay.send_input(_SESSION, _sized(1), author="ada@x.y")
    socket.reading.set()
    _ = [await socket.input() for _ in range(2)]

    assert relay.send_input(_SESSION, _sized(1_000), author="ada@x.y")
    assert len((await socket.input()).model_dump_json()) == 1_000


async def test_an_input_nobody_serves_is_refused() -> None:
    relay = SessionRelay()
    with pytest.raises(
        NotLiveError,
        match=rf"^no agent process serves session {_SESSION}$",
    ):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")

    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    socket.push(1006)
    await served

    with pytest.raises(NotLiveError):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")


async def test_an_input_too_large_for_one_frame_is_refused_and_one_that_fits_goes() -> (
    None
):
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    fits = _sized(MAX_FRAME_BYTES)

    with pytest.raises(
        InputRefusedError,
        match=r"^This message is 2,097,153 bytes\. "
        r"Reduce it to 2,097,152 bytes or less\.$",
    ):
        _ = relay.send_input(_SESSION, _sized(MAX_FRAME_BYTES + 1), author=_AUTHOR)
    assert relay.send_input(_SESSION, fits, author=_AUTHOR) == fits.id

    assert (await socket.input()).id == fits.id
    assert socket.sent() == 0


async def test_an_input_too_large_for_one_frame_is_not_held_for_a_starting_process() -> (
    None
):
    relay = SessionRelay()
    _ = _start(relay)

    with pytest.raises(InputRefusedError, match=r"^This message is 3,145,728 bytes\."):
        _ = relay.send_input(_SESSION, _sized(3 << 20), author=_AUTHOR)
    socket = _Socket()
    _ = _serve(relay, socket)
    await asyncio.sleep(0)

    assert socket.sent() == 0


async def test_an_input_sent_on_a_socket_that_was_replaced_is_not_sent_again() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    old = _Socket()
    first = await _attached(relay, viewer, old)
    _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")
    assert (await old.input()).id == _HALT.id

    new = _Socket()
    _ = _serve(relay, new)
    await first

    assert new.sent() == 0


async def test_a_start_wakes_its_hosts_wait_and_is_handed_out_once() -> None:
    relay = SessionRelay()
    waiting = asyncio.ensure_future(relay.wait(_HOST, wait_sec=5, dropped=_here))
    await asyncio.sleep(0)

    process = _start(relay, spec=ProcessSpec(cwd="/w", args=("--model", "opus")))
    serve = await asyncio.wait_for(waiting, 1)

    assert (process.state, process.host, process.process_id) == (
        "starting",
        "lab-box",
        _PROCESS,
    )
    assert isinstance(serve, ServeSession)
    assert (serve.session_id, serve.process_id, serve.token) == (
        _SESSION,
        _PROCESS,
        f"key-{_PROCESS.hex}",
    )
    assert serve.spec == ProcessSpec(host="lab-box", cwd="/w", args=("--model", "opus"))
    assert (serve.remote, serve.watcher) == (False, False)
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None


async def test_a_start_for_remote_agents_tells_its_daemon_so() -> None:
    """A daemon that confines nothing then refuses it."""
    relay = SessionRelay()
    _ = _start(relay, remote=True)

    serve = await relay.wait(_HOST, wait_sec=0, dropped=_here)

    assert isinstance(serve, ServeSession)
    assert serve.remote is True


async def test_a_start_tells_its_daemon_the_persons_watcher_setting_is_on() -> None:
    relay = SessionRelay()
    _ = _start(relay, watcher=True)

    serve = await relay.wait(_HOST, wait_sec=0, dropped=_here)

    assert isinstance(serve, ServeSession)
    assert serve.watcher is True


@pytest.mark.parametrize("remote", [True, False], ids=["remote agent", "own host"])
async def test_a_process_says_whether_a_remote_agent_runs_it_until_it_ends(
    *,
    remote: bool,
) -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    started = _start(relay, remote=remote)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    _ = await viewer.process()

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is True

    told = await viewer.process()
    assert (started.remote, told.failed, told.remote) == (remote, True, remote)


async def test_a_start_is_offered_to_its_own_host_alone() -> None:
    relay = SessionRelay()
    _ = _start(relay)

    assert await relay.wait(_LAPTOP, wait_sec=0, dropped=_here) is None
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is not None


async def test_a_start_while_one_starts_or_serves_changes_nothing() -> None:
    relay = SessionRelay()
    first = _start(relay)

    assert _start(relay, process=_OTHER) == first
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is not None
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None


async def test_a_start_once_the_process_is_detached_starts_another() -> None:
    relay = SessionRelay()
    _ = _start(relay)
    stopped = await relay.stop(_SESSION)

    again = _start(relay, process=_OTHER)

    assert stopped is not None
    assert stopped.state == "detached"
    assert (again.process_id, again.state) == (_OTHER, "starting")


async def test_starts_on_one_host_are_handed_out_in_turn_and_a_stop_takes_its_own_back() -> (
    None
):
    relay = SessionRelay()
    waiting = asyncio.ensure_future(relay.wait(_HOST, wait_sec=1, dropped=_here))
    await asyncio.sleep(0)
    sessions = [UUID(int=10 + n) for n in range(3)]
    for number, session in enumerate(sessions):
        _ = relay.start(
            session,
            ProcessSpec(),
            process_id=UUID(int=20 + number),
            host_id=_HOST,
            host="lab-box",
            token=f"key-{number}",
            remote=False,
            watcher=False,
        )

    first = await asyncio.wait_for(waiting, 1)
    _ = await relay.stop(sessions[2])

    assert isinstance(first, ServeSession)
    assert first.session_id == sessions[0]
    second = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    assert isinstance(second, ServeSession)
    assert second.session_id == sessions[1]
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None


async def test_a_stop_of_a_process_a_remote_agent_service_took_is_handed_to_its_wait() -> (
    None
):
    """An agent broken into need not heed its socket's close: its service ends it."""
    relay = SessionRelay()
    _ = _start(relay, remote=True)
    taken = await relay.wait(_HOST, wait_sec=0, dropped=_here)

    _ = await relay.stop(_SESSION)

    assert isinstance(taken, ServeSession)
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) == StopProcess(
        process_id=_PROCESS,
    )
    # Handed once.
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None


@pytest.mark.parametrize(
    "remote",
    [True, False],
    ids=["a remote agent service's", "a person's own host's"],
)
async def test_a_process_the_relay_does_not_know_is_as_remote_as_its_host_says(
    *,
    remote: bool,
) -> None:
    """After a restart a process attaches unstarted: its host says how it is stopped."""
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    served = _serve(relay, _Socket(), host_id=_HOST, remote=remote)
    attached = await viewer.process()

    _ = await relay.stop(_SESSION)

    assert (attached.state, attached.remote) == ("attached", remote)
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) == (
        StopProcess(process_id=_PROCESS) if remote else None
    )
    await served


async def test_a_process_the_relay_does_not_know_drops_a_remote_one_s_before_it() -> (
    None
):
    """A person's own process after a service's is stopped by its own daemon alone."""
    relay = SessionRelay()
    _ = _start(relay, remote=True)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    _ = await relay.stop(_SESSION)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    served = _serve(relay, _Socket(), process=_ENDED, host_id=_LAPTOP)
    attached = await viewer.process()

    _ = await relay.stop(_SESSION)

    assert (attached.process_id, attached.remote) == (_ENDED, False)
    assert await relay.wait(_LAPTOP, wait_sec=0, dropped=_here) is None
    await served


async def test_a_stop_reaches_no_person_s_host_nor_a_start_no_service_took() -> None:
    """A person's own daemon ends its agents itself; an untaken start runs nowhere."""
    relay = SessionRelay()
    _ = _start(relay)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    _ = _start(relay, session_id=_OTHER, process=_ENDED, host_id=_LAPTOP, remote=True)

    _ = await relay.stop(_SESSION)
    _ = await relay.stop(_OTHER)

    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None
    assert await relay.wait(_LAPTOP, wait_sec=0, dropped=_here) is None


async def test_a_held_wait_is_handed_a_stop_at_once() -> None:
    relay = SessionRelay()
    _ = _start(relay, remote=True)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    waiting = asyncio.ensure_future(relay.wait(_HOST, wait_sec=1, dropped=_here))
    await asyncio.sleep(0)

    _ = await relay.stop(_SESSION)

    assert await asyncio.wait_for(waiting, 0.5) == StopProcess(process_id=_PROCESS)


async def test_a_stop_goes_to_no_wait_whose_caller_left() -> None:
    relay = SessionRelay()
    _ = _start(relay, remote=True)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    _ = await relay.stop(_SESSION)

    assert await relay.wait(_HOST, wait_sec=0, dropped=_gone) is None
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) == StopProcess(
        process_id=_PROCESS,
    )


async def test_of_two_waits_on_one_host_one_takes_the_start() -> None:
    relay = SessionRelay()
    waits = [
        asyncio.ensure_future(relay.wait(_HOST, wait_sec=sec, dropped=_here))
        for sec in (1, 0.01)
    ]
    await asyncio.sleep(0)

    _ = _start(relay)
    taken = await asyncio.wait_for(asyncio.gather(*waits), 1)

    assert [serve is not None for serve in taken] == [True, False]


class _Asked:
    """Whether a wait's caller has gone, answered after a turn of the loop.

    The turn lets every other wait woken by the same start ask too, as a request's
    disconnect check, which reads the socket, lets them.
    """

    def __init__(self, *, gone: bool) -> None:
        self.gone = gone
        self.asked = 0

    async def __call__(self) -> bool:
        self.asked += 1
        await asyncio.sleep(0)
        return self.gone


async def test_a_wait_whose_caller_dropped_takes_no_start_and_the_next_wait_gets_it() -> (
    None
):
    """A daemon killed while its wait is held leaves that wait held on the server."""
    relay = SessionRelay()
    dropped = _Asked(gone=True)
    held = asyncio.ensure_future(relay.wait(_HOST, wait_sec=5, dropped=dropped))
    await asyncio.sleep(0)

    _ = _start(relay)
    left = await asyncio.wait_for(held, 1)
    serve = await relay.wait(_HOST, wait_sec=0, dropped=_here)

    assert (left, dropped.asked) == (None, 1)
    assert isinstance(serve, ServeSession)
    assert serve.process_id == _PROCESS


async def test_a_wait_whose_caller_drops_with_no_start_queued_just_ends() -> None:
    relay = SessionRelay()
    dropped = _Asked(gone=True)

    assert await relay.wait(_HOST, wait_sec=0, dropped=dropped) is None
    # Asked only with a start to take: it takes nothing, and leaves nothing held.
    assert dropped.asked == 0
    assert relay._waiters == {}


async def test_two_live_waits_and_one_start_hand_it_out_once() -> None:
    """Each asks after the start woke both; the one that answers second finds none."""
    relay = SessionRelay()
    first, second = _Asked(gone=False), _Asked(gone=False)
    waits = [
        asyncio.ensure_future(relay.wait(_HOST, wait_sec=5, dropped=asked))
        for asked in (first, second)
    ]
    await asyncio.sleep(0)

    _ = _start(relay)
    done, held = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    _ = _start(relay, session_id=_ENDED, process=_OTHER)
    taken = [await asyncio.wait_for(wait, 1) for wait in (*done, *held)]

    assert (first.asked, second.asked) == (1, 2)
    assert [serve.process_id if serve else None for serve in taken] == [
        _PROCESS,
        _OTHER,
    ]


async def test_two_live_waits_and_one_stop_hand_it_out_once() -> None:
    """Each asks after the stop woke both; the one that answers second waits on."""
    relay = SessionRelay()
    _ = _start(relay, remote=True)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    first, second = _Asked(gone=False), _Asked(gone=False)
    waits = [
        asyncio.ensure_future(relay.wait(_HOST, wait_sec=5, dropped=asked))
        for asked in (first, second)
    ]
    await asyncio.sleep(0)

    _ = await relay.stop(_SESSION)
    done, held = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    _ = _start(relay, session_id=_ENDED, process=_OTHER)
    taken = [await asyncio.wait_for(wait, 1) for wait in (*done, *held)]

    assert (first.asked, second.asked) == (1, 2)
    assert taken[0] == StopProcess(process_id=_PROCESS)
    assert isinstance(taken[1], ServeSession)
    assert taken[1].process_id == _OTHER


async def _taken(relay: SessionRelay, *, process: UUID = _PROCESS) -> AgentProcess:
    """Start ``process`` and have its host's daemon take the start."""
    started = _start(relay, process=process)
    serve = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    assert isinstance(serve, ServeSession)
    return started


async def test_a_start_taken_and_never_answered_is_detached_as_not_started(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its daemon died, or its answer was lost, between the take and the start."""
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    _ = await _taken(relay)
    _ = await viewer.process()

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is True

    told = await viewer.process()
    assert (told.process_id, told.state, told.reason, told.failed) == (
        _PROCESS,
        "detached",
        "not started",
        True,
    )
    assert _warned(caplog) == [_failed_said("not started")]
    # Never offered again: run twice, each would cut the other's socket.
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None
    with pytest.raises(NotLiveError):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")


async def test_a_start_still_queued_is_given_up_on_as_one_its_host_did_not_take(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its host's daemon is away: it holds no start, no input and no offer for good."""
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    started = _start(relay)
    _ = await viewer.process()
    _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")

    # A give-up of a start taken leaves one still queued.
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is False
    assert relay.process(_SESSION) == started
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=False) is True

    told = await viewer.process()
    assert (told.process_id, told.state, told.reason, told.failed) == (
        _PROCESS,
        "detached",
        "its host did not take it",
        True,
    )
    assert _warned(caplog) == [_failed_said("its host did not take it")]
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None
    with pytest.raises(NotLiveError):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")
    # Its daemon's late wait finds nothing to start.
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=False) is False


async def test_a_start_its_daemon_took_is_not_given_up_on_as_still_queued() -> None:
    """It has had its time to attach since the take, not since the start."""
    relay = SessionRelay()
    started = await _taken(relay)

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=False) is False

    assert relay.process(_SESSION) == started


async def test_a_start_whose_agent_said_what_it_does_first_stays_attached() -> None:
    relay = SessionRelay()
    _ = await _taken(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = _serve(relay, socket)
    attached = await viewer.process()
    await _ready(viewer, socket)

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True, hello=True) is False

    assert relay.process(_SESSION) == attached
    assert attached.state == "attached"
    assert not socket.closed.done()


@pytest.mark.parametrize("remote", [False, True])
async def test_a_start_that_said_hello_but_never_what_it_does_is_given_up_on(
    remote: bool,
) -> None:
    """Its ``Hello`` buys it time to restore and build its agent; not forever."""
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, remote=remote, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)

    # Its time to say ``Hello`` ran out after it said it: it is restoring.
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is False
    assert not socket.closed.done()
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True, hello=True) is True

    told = await viewer.process()
    assert (told.state, told.reason, told.failed) == ("detached", NOT_UP, True)
    assert await socket.close_code() == wire_terminals.CLOSE_ENDED
    assert socket.closed.result() == (wire_terminals.CLOSE_ENDED, NOT_UP)
    assert fell.ran == [(_PROCESS, NOT_UP, True, "")]
    # A remote agent service ends what it runs whole; a person's daemon its own.
    stop = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    assert stop == (StopProcess(process_id=_PROCESS) if remote else None)


async def test_a_start_that_said_hello_and_lost_its_socket_still_has_its_time() -> None:
    relay = SessionRelay()
    _ = await _taken(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    socket.push(1006)
    await served

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is False
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True, hello=True) is True


async def test_a_start_whose_agent_came_up_is_given_up_on_at_neither_time() -> None:
    relay = SessionRelay()
    _ = await _taken(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    await _ready(viewer, socket)

    gave_up = [
        relay.give_up(_SESSION, process_id=_PROCESS, taken=True, hello=hello)
        for hello in (False, True)
    ]

    assert gave_up == [False, False]
    assert not socket.closed.done()


async def test_a_start_a_person_stopped_first_is_left_as_the_stop_left_it() -> None:
    relay = SessionRelay()
    _ = await _taken(relay)
    stopped = await relay.stop(_SESSION)
    viewer = _Viewer(relay)
    _ = await viewer.next()

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is False

    assert relay.process(_SESSION) == stopped
    assert stopped is not None
    assert stopped.reason == "stopped"
    # No second detach reaches a viewer: the next line is the record after it.
    relay.publish_records(_SESSION, part=0, records=[RecordBody(idx=0, kind="X")])
    assert isinstance(await viewer.next(), RecordLine)


async def test_a_start_a_newer_start_replaced_is_left_alone() -> None:
    relay = SessionRelay()
    _ = await _taken(relay)
    _ = await relay.stop(_SESSION)
    newer = _start(relay, process=_OTHER)

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is False

    assert relay.process(_SESSION) == newer
    assert newer.state == "starting"


async def test_a_daemons_report_after_the_give_up_says_why_and_changes_nothing_else() -> (
    None
):
    relay = SessionRelay()
    _ = await _taken(relay)
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is True
    given_up = relay.process(_SESSION)

    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=None, reason="no folder"),
        host_id=_HOST,
    )

    process = relay.process(_SESSION)
    assert given_up is not None
    assert process == given_up.model_copy(update={"reason": "no folder"})


async def test_a_late_hello_after_the_give_up_is_refused_and_a_new_start_runs() -> None:
    relay = SessionRelay()
    _ = await _taken(relay)
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is True

    late = _Socket()
    await _serve(relay, late)
    again = _start(relay, process=_OTHER)

    assert await late.close_code() == wire_terminals.CLOSE_ENDED
    assert (again.process_id, again.state) == (_OTHER, "starting")
    serve = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    assert isinstance(serve, ServeSession)
    assert (serve.process_id, serve.token) == (_OTHER, f"key-{_OTHER.hex}")


class _Fell:
    """A start's fallback, as a route gives one: each failure it was run for."""

    def __init__(self) -> None:
        self.ran: list[tuple[UUID, str, bool, str]] = []

    def __call__(self, failed: AgentProcess, output: str) -> None:
        self.ran.append((failed.process_id, failed.reason, failed.failed, output))


async def test_a_start_that_ends_before_its_hello_falls_back_once_told_why() -> None:
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    report = ProcessEnded(
        process_id=_PROCESS,
        exit_code=1,
        reason="exited with code 1",
        output="booting\nError: no provider",
    )

    relay.ended(report, host_id=_HOST)
    relay.ended(report, host_id=_HOST)

    assert fell.ran == [
        (_PROCESS, "exited with code 1", True, "booting\nError: no provider"),
    ]


async def test_a_start_given_up_on_falls_back_and_its_late_report_not_again() -> None:
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is True
    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=1, reason="x", output="late"),
        host_id=_HOST,
    )

    assert fell.ran == [(_PROCESS, "not started", True, "")]


async def test_a_start_whose_agent_was_ready_falls_back_no_more() -> None:
    """A process that crashes once its agent said what it does started: no failed start."""
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket)
    await _ready(viewer, socket)

    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=1, reason="exited with code 1"),
        host_id=_HOST,
    )

    assert fell.ran == []


@pytest.mark.parametrize(
    "close",
    [1000, 1006, None],
    ids=["socket-closed-first", "socket-dropped-first", "report-first"],
)
# No code is a daemon that restarted while it ran; 0 an agent that quit before it
# was up. Neither came up, so each falls back as a failure does.
@pytest.mark.parametrize("exit_code", [1, 0, None], ids=["1", "0", "no-code"])
async def test_a_start_that_said_hello_then_exited_falls_back_once_told_why(
    close: int | None,
    exit_code: int | None,
) -> None:
    """A start says ``Hello``, then ends before its agent says what it does.

    Its socket's close and its daemon's report reach the relay in either order.
    """
    reason = "ended" if exit_code is None else f"exited with code {exit_code}"
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    report = ProcessEnded(
        process_id=_PROCESS,
        exit_code=exit_code,
        reason=reason,
        output="Error: unknown provider 'anthropic'",
    )

    if close is not None:
        socket.push(close)
        await served
    relay.ended(report, host_id=_HOST)
    await served
    relay.ended(report, host_id=_HOST)

    assert fell.ran == [(_PROCESS, reason, True, "Error: unknown provider 'anthropic'")]


async def test_a_start_is_coming_up_until_its_agent_says_what_it_does(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A drop leaves it coming up; only its agent's word, or its end, settles it."""
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    _tick(monkeypatch)
    relay = SessionRelay()
    assert relay.coming_up(_SESSION) is None
    _ = await _taken(relay)
    assert relay.coming_up(_SESSION) == _PROCESS
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = _serve(relay, socket)
    attached = await viewer.process()
    socket.push(1006)
    await served
    # Starting again, not ended: its daemon's report or its give-up says how it ends.
    told = await viewer.process()
    assert (told.state, told.reason, told.failed) == ("starting", "", False)
    assert told.since > attached.since
    assert relay.coming_up(_SESSION) == _PROCESS
    assert _said(caplog)[-1] == (
        f"process still to come up lost its socket: session={_SESSION} "
        f"process={_PROCESS}"
    )

    again = _Socket()
    _ = await _attached(relay, viewer, again)
    await _ready(viewer, again)

    assert relay.coming_up(_SESSION) is None


@pytest.mark.parametrize("close", [1000, 1006])
async def test_a_line_sent_while_a_start_comes_up_waits_for_its_agent(
    close: int,
) -> None:
    """Held, not sent: a client that says ``Hello`` first may never build its agent."""
    relay = SessionRelay()
    _ = await _taken(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    _ = relay.send_input(_SESSION, _line("before the drop"), author=_AUTHOR)
    socket.push(close)
    await served
    _ = await viewer.process()
    _ = relay.send_input(_SESSION, _line("while it is gone"), author=_AUTHOR)
    again = _Socket()
    _ = await _attached(relay, viewer, again)

    assert (socket.sent(), again.sent()) == (0, 0)
    await _ready(viewer, again)
    assert [_words(await again.input()) for _ in range(2)] == [
        "before the drop",
        "while it is gone",
    ]


async def test_lines_held_for_a_failed_start_go_to_the_next_after_its_own_word() -> (
    None
):
    """The start it falls back to says why the move failed first; its own word is not."""
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell, told=_told("resumed on lab-box"))
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    served = await _attached(relay, viewer, _Socket())
    _ = relay.send_input(_SESSION, _line("hi"), author=_AUTHOR)
    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=1, reason="exited with code 1"),
        host_id=_HOST,
    )
    await served
    assert len(fell.ran) == 1
    viewer = _Viewer(relay)
    _ = await viewer.next()

    _ = _start(relay, process=_OTHER, told=_told("move failed"))
    _ = relay.send_input(_SESSION, _line("again"), author=_AUTHOR)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    back = _Socket()
    _ = _serve(relay, back, process=_OTHER)
    assert [(await viewer.process()).state for _ in range(2)] == [
        "starting",
        "attached",
    ]
    await _ready(viewer, back)

    assert [_words(await back.input()) for _ in range(3)] == [
        "move failed",
        "hi",
        "again",
    ]
    assert back.sent() == 0


async def test_lines_held_for_a_start_that_fell_back_nowhere_go_to_the_next_start() -> (
    None
):
    """Its way back was refused, or none was: the next start, a person's, takes them.

    The sweep of idle sessions keeps them until then, as one that holds a line.
    """
    relay = SessionRelay()
    _ = await _taken(relay)
    _ = relay.send_input(_SESSION, _line("hi"), author=_AUTHOR)
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is True
    relay.forget_idle(keyed=frozenset())

    _ = _start(relay, process=_OTHER)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = _serve(relay, socket, process=_OTHER)
    assert (await viewer.process()).state == "attached"
    await _ready(viewer, socket)

    assert _words(await socket.input()) == "hi"


async def test_lines_held_for_a_start_a_person_stopped_go_nowhere() -> None:
    relay = SessionRelay()
    _ = await _taken(relay)
    _ = relay.send_input(_SESSION, _line("hi"), author=_AUTHOR)
    _ = await relay.stop(_SESSION)

    _ = _start(relay, process=_OTHER)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    _ = _serve(relay, socket, process=_OTHER)
    assert (await viewer.process()).state == "attached"
    await _ready(viewer, socket)

    assert socket.sent() == 0


async def test_a_start_dropped_before_it_was_ready_and_back_falls_back_no_more() -> (
    None
):
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    socket.push(1006)
    await served
    assert (await viewer.process()).state == "starting"
    again = _Socket()
    _ = await _attached(relay, viewer, again)
    await _ready(viewer, again)

    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=1, reason="exited with code 1"),
        host_id=_HOST,
    )

    assert fell.ran == []


async def test_a_start_a_person_stopped_after_its_hello_falls_back_no_more() -> None:
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    _ = await _attached(relay, viewer, _Socket())

    _ = await relay.stop(_SESSION)
    # Its time to come up runs out before its daemon reports it ended.
    gave_up = relay.give_up(_SESSION, process_id=_PROCESS, taken=True, hello=True)
    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=1, reason="exited with code 1"),
        host_id=_HOST,
    )

    assert (fell.ran, gave_up) == ([], False)


async def test_a_failed_start_s_late_words_touch_not_the_start_after_it() -> None:
    """Its report again, its ``Hello`` again, and its give-up leave the next start be."""
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    served = await _attached(relay, viewer, _Socket())
    report = ProcessEnded(process_id=_PROCESS, exit_code=1, reason="exited with code 1")
    relay.ended(report, host_id=_HOST)
    await served
    replacement = _start(relay, process=_OTHER)

    relay.ended(report, host_id=_HOST)
    late = _Socket()
    await _serve(relay, late)
    gave_up = relay.give_up(_SESSION, process_id=_PROCESS, taken=True)

    assert (len(fell.ran), gave_up) == (1, False)
    assert await late.close_code() == wire_terminals.CLOSE_TAKEN_OVER
    assert relay.process(_SESSION) == replacement


async def test_a_start_a_person_stopped_falls_back_no_more() -> None:
    relay = SessionRelay()
    fell = _Fell()
    _ = _start(relay, fallback=fell)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)

    _ = await relay.stop(_SESSION)
    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=1, reason="exited with code 1"),
        host_id=_HOST,
    )

    assert fell.ran == []


async def test_a_start_s_spec_is_kept_as_asked_until_a_process_it_did_not_start_attaches() -> (
    None
):
    relay = SessionRelay()
    spec = ProcessSpec(cwd="/work", args=("--model", "opus"))
    assert relay.spec(_SESSION) is None
    _ = _start(relay, spec=spec)
    assert relay.spec(_SESSION) == spec
    _ = await relay.stop(_SESSION)
    assert relay.spec(_SESSION) == spec
    viewer = _Viewer(relay)
    _ = await viewer.next()

    _ = _serve(relay, _Socket(), process=_OTHER)
    assert (await viewer.process()).process_id == _OTHER

    assert relay.spec(_SESSION) is None


async def test_a_give_up_of_a_session_the_relay_holds_nothing_of_changes_nothing() -> (
    None
):
    relay = SessionRelay()

    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is False
    # One a viewer watches, which has had no process.
    viewer = _Viewer(relay)
    _ = await viewer.next()
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is False
    assert relay.process(_SESSION) is None


async def test_a_wait_with_nothing_offered_answers_none_in_its_time() -> None:
    relay = SessionRelay()

    assert await relay.wait(_HOST, wait_sec=0.001, dropped=_here) is None


async def test_a_stop_closes_the_socket_as_ended(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)

    stopped = await relay.stop(_SESSION)
    await served

    assert stopped is not None
    assert (stopped.state, stopped.reason) == ("detached", "stopped")
    assert await socket.close_code() == wire_terminals.CLOSE_ENDED
    assert socket.closed.result() == (
        wire_terminals.CLOSE_ENDED,
        "a person stopped this process",
    )
    assert await viewer.process() == stopped
    assert _detached_said("stopped") in _said(caplog)


class _SlowToClose(_Socket):
    """A socket whose close waits on ``released``, as a peer slow to answer one does."""

    def __init__(self) -> None:
        super().__init__()
        self.released = asyncio.Event()

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = await self.released.wait()
        await super().close(code, reason)


async def test_a_stop_names_the_process_it_stopped_though_another_started_meanwhile() -> (
    None
):
    """The caller revokes the key of the process the stop returns."""
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _SlowToClose()
    served = await _attached(relay, viewer, socket)
    first = relay.process(_SESSION)
    assert first is not None

    stopping = asyncio.ensure_future(relay.stop(_SESSION))
    assert (await viewer.process()).state == "detached"
    second = _start(relay, process=_OTHER)
    socket.released.set()
    stopped = await stopping
    await served

    assert stopped is not None
    assert (stopped.process_id, stopped.state) == (first.process_id, "detached")
    assert relay.process(_SESSION) == second


async def test_serving_names_each_process_starting_or_attached_on_any_host() -> None:
    relay = SessionRelay()
    _ = _start(relay)
    _ = _start(relay, session_id=_ENDED, process=_OTHER, host_id=_LAPTOP)
    assert relay.live_process_ids() == {_PROCESS, _OTHER}

    _ = await relay.stop(_ENDED)

    assert relay.live_process_ids() == {_PROCESS}


async def test_a_stop_forgets_a_start_no_daemon_took_and_drops_held_inputs() -> None:
    relay = SessionRelay()
    _ = _start(relay)
    _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")

    stopped = await relay.stop(_SESSION)

    assert stopped is not None
    assert stopped.reason == "stopped"
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None
    with pytest.raises(NotLiveError):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")


async def test_a_processs_output_is_kept_apart_from_the_reason_every_viewer_reads() -> (
    None
):
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    _ = await _taken(relay)
    _ = await viewer.process()
    assert relay.output(_SESSION) == ""

    relay.ended(
        ProcessEnded(
            process_id=_PROCESS,
            exit_code=3,
            reason="exited with code 3",
            output="Traceback: secret",
        ),
        host_id=_HOST,
    )
    told = await viewer.process()
    # A report after the detach says its reason and output again, as the last one.
    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=3, reason="again", output="later"),
        host_id=_HOST,
    )
    again = await viewer.process()

    assert (told.reason, told.output) == ("exited with code 3", "")
    assert (again.reason, again.output) == ("again", "")
    assert relay.output(_SESSION) == "later"
    assert relay.output(_OTHER) == ""
    # The next process's start forgets the last one's output.
    _ = _start(relay, process=_OTHER)
    assert relay.output(_SESSION) == ""


async def test_a_new_process_attaching_forgets_the_last_ones_output() -> None:
    relay = SessionRelay()
    _ = await _taken(relay)
    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=3, reason="r", output="o"),
        host_id=_HOST,
    )

    _ = _serve(relay, _Socket(), process=_OTHER)
    await asyncio.sleep(0)

    assert relay.output(_SESSION) == ""


async def test_a_stop_of_nothing_or_of_an_ended_process_changes_nothing() -> None:
    relay = SessionRelay()
    assert await relay.stop(_SESSION) is None
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    socket.push(1000)
    await served
    exited = await viewer.process()

    assert await relay.stop(_SESSION) == exited


async def test_a_stop_as_a_bad_frame_closes_the_socket_closes_it_once_as_stopped() -> (
    None
):
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)

    socket.push("not json")
    await asyncio.sleep(0)
    stopped = await relay.stop(_SESSION)
    await served

    assert stopped is not None
    assert stopped.reason == "stopped"
    assert await socket.close_code() == wire_terminals.CLOSE_ENDED


async def test_a_stop_of_a_process_whose_socket_dropped_stops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tick(monkeypatch)
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    attached = relay.process(_SESSION)
    socket.push(1006)
    await served
    dropped = await viewer.process()

    stopped = await relay.stop(_SESSION)

    assert stopped is not None
    assert stopped.reason == "stopped"
    assert await viewer.process() == stopped
    # Detached from its drop, and still so from then: the stop changes only why.
    assert attached is not None
    assert attached.since < dropped.since == stopped.since


async def test_an_end_from_the_host_it_was_offered_to_detaches_it_with_its_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Another session, held first, is passed over to find it."""
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = _start(relay, session_id=_ENDED, process=_OTHER)
    _ = _start(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)

    relay.ended(
        ProcessEnded(
            process_id=_PROCESS,
            exit_code=1,
            reason="no login",
            output="run the login first\n",
        ),
        host_id=_HOST,
    )
    await served

    process = await viewer.process()
    assert (process.state, process.reason, process.failed) == (
        "detached",
        "no login",
        True,
    )
    assert await socket.close_code() == wire_terminals.CLOSE_ENDED
    assert socket.closed.result() == (
        wire_terminals.CLOSE_ENDED,
        "its daemon saw it end",
    )
    assert _warned(caplog) == [
        _failed_said("no login", exit_code=1, output="run the login first\n"),
    ]
    other = relay.process(_ENDED)
    assert other is not None
    assert other.state == "starting"
    # The socket's own close comes after, and never overwrites what the daemon said.
    assert relay.process(_SESSION) == process


async def test_a_process_that_ran_and_ended_with_no_code_said_is_no_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its daemon restarted while it ran: it saw the end, but not its exit code."""
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = _start(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    await _ready(viewer, socket)

    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=None, reason="ended unwatched"),
        host_id=_HOST,
    )
    await served

    process = await viewer.process()
    assert (process.state, process.reason, process.failed) == (
        "detached",
        "ended unwatched",
        False,
    )
    assert _warned(caplog) == []
    assert _detached_said("ended unwatched") in _said(caplog)


async def test_an_end_after_the_socket_closed_still_gives_the_daemons_reason() -> None:
    relay = SessionRelay()
    _ = _start(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    await _ready(viewer, socket)
    socket.push(1000)
    await served
    exited = await viewer.process()

    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=0, reason="bye"),
        host_id=_HOST,
    )

    told = await viewer.process()
    assert (told.state, told.reason, told.since) == ("detached", "bye", exited.since)
    assert told.failed is False


@pytest.mark.parametrize(
    ("exit_code", "reason", "output"),
    [
        (2, "exited with code 2", "Error: --detach needs a value\n"),
        (None, "no folder", ""),
        (0, "exited with code 0", "usage: agent run\n"),
    ],
    ids=["exited", "could not be started", "exited cleanly before its hello"],
)
async def test_an_end_that_never_started_is_warned_of_with_its_code_and_output(
    caplog: pytest.LogCaptureFixture,
    exit_code: int | None,
    reason: str,
    output: str,
) -> None:
    """The process never said ``Hello``: whatever its code, its start failed."""
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = await _taken(relay)

    relay.ended(
        ProcessEnded(
            process_id=_PROCESS,
            exit_code=exit_code,
            reason=reason,
            output=output,
        ),
        host_id=_HOST,
    )

    process = relay.process(_SESSION)
    assert process is not None
    assert (process.state, process.reason, process.failed) == ("detached", reason, True)
    assert relay.output(_SESSION) == output
    assert _warned(caplog) == [_failed_said(reason, exit_code=exit_code, output=output)]
    assert _detached_said(reason) not in _said(caplog)


async def test_a_start_given_up_on_stays_failed_whatever_its_late_exit_says(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Its late ``Hello`` was told it ended, and it exited 0: its start still failed."""
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = await _taken(relay)
    assert relay.give_up(_SESSION, process_id=_PROCESS, taken=True) is True

    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=0, reason="exited with code 0"),
        host_id=_HOST,
    )

    process = relay.process(_SESSION)
    assert process is not None
    assert (process.reason, process.failed) == ("exited with code 0", True)
    assert _warned(caplog) == [
        _failed_said("not started"),
        _failed_said("exited with code 0", exit_code=0),
    ]


async def test_a_start_a_person_stopped_that_then_exits_cleanly_is_no_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It never said ``Hello``, but a person's stop is no failure."""
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = await _taken(relay)
    _ = await relay.stop(_SESSION)

    relay.ended(
        ProcessEnded(process_id=_PROCESS, exit_code=0, reason="exited with code 0"),
        host_id=_HOST,
    )

    process = relay.process(_SESSION)
    assert process is not None
    assert (process.reason, process.failed) == ("stopped", False)
    assert _warned(caplog) == []


@pytest.mark.parametrize(
    ("exit_code", "said"),
    [
        (130, "exited with code 130"),
        (None, "it ended after its daemon restarted, so its exit code is not known"),
    ],
)
async def test_a_running_agent_a_person_stopped_stays_stopped_however_it_ended(
    caplog: pytest.LogCaptureFixture,
    exit_code: int | None,
    said: str,
) -> None:
    """The service ends a stopped agent's unit (TERM), and sagent answers it 130.

    Measured: Chat said "The agent on remote-agents failed: exited with code 130"
    after Stop the agent; and, of an agent its person stopped, that it ended after its
    daemon restarted.
    """
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = _start(relay, remote=True)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    served = await _attached(relay, viewer, _Socket())
    _ = await relay.stop(_SESSION)
    await served
    report = ProcessEnded(process_id=_PROCESS, exit_code=exit_code, reason=said)

    # The service's report may come twice, as its retries send it.
    relay.ended(report, host_id=_HOST)
    relay.ended(report, host_id=_HOST)

    process = relay.process(_SESSION)
    assert process is not None
    assert (process.state, process.reason, process.failed) == (
        "detached",
        "stopped",
        False,
    )
    assert _warned(caplog) == []


async def test_the_same_end_twice_tells_viewers_once() -> None:
    relay = SessionRelay()
    _ = _start(relay)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    report = ProcessEnded(process_id=_PROCESS, exit_code=1, reason="gone")

    relay.ended(report, host_id=_HOST)
    relay.ended(report, host_id=_HOST)
    relay.publish_records(_SESSION, part=0, records=[RecordBody(idx=0, kind="X")])

    assert (await viewer.process()).reason == "gone"
    assert isinstance(await viewer.next(), RecordLine)


@pytest.mark.parametrize(
    ("process_id", "host_id"),
    [(_OTHER, _HOST), (_PROCESS, _LAPTOP)],
    ids=["another process", "another host"],
)
async def test_any_other_end_is_ignored(process_id: UUID, host_id: UUID) -> None:
    relay = SessionRelay()
    started = _start(relay)

    relay.ended(
        ProcessEnded(process_id=process_id, exit_code=1, reason="x"),
        host_id=host_id,
    )

    assert relay.process(_SESSION) == started


@pytest.mark.parametrize(
    ("code", "reason"),
    [(1000, "exited"), (1006, "disconnected"), (1001, "disconnected")],
)
async def test_a_socket_the_process_closes_detaches_it_by_its_code(
    caplog: pytest.LogCaptureFixture,
    code: int,
    reason: str,
) -> None:
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)

    socket.push(code)
    await served

    process = await viewer.process()
    assert (process.state, process.reason) == ("detached", reason)
    assert _detached_said(reason) in _said(caplog)


async def test_a_process_attaches_to_a_session_the_relay_holds_nothing_of() -> None:
    relay = SessionRelay()

    served = _serve(relay, _Socket())
    # The attach takes no turn of the loop: one is enough for the route to reach it.
    await asyncio.sleep(0)

    process = relay.process(_SESSION)
    assert process is not None
    assert (process.process_id, process.state) == (_PROCESS, "attached")
    _ = served.cancel()


def _detached_said(reason: str) -> str:
    """Return the line the relay logs as it detaches ``_SESSION``'s ``_PROCESS``."""
    return f"process detached: session={_SESSION} process={_PROCESS} reason={reason!r}"


def _failed_said(reason: str, *, exit_code: int | None = None, output: str = "") -> str:
    """Return the warning logged as ``_SESSION``'s ``_PROCESS``, on lab-box, fails."""
    return (
        f"agent start failed: session={_SESSION} process={_PROCESS} host=lab-box "
        f"exit_code={exit_code} reason={reason!r} output={output!r}"
    )


def _said(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return each line logged, whole."""
    return [record.getMessage() for record in caplog.records]


def _warned(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return each line logged as a warning, whole."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


def _tick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the relay's clock move a second on at each reading, from ``_SINCE``."""
    seconds = iter(range(1, 60))
    monkeypatch.setattr(
        session_relay,
        "_now",
        lambda: _SINCE.replace(second=next(seconds)),
    )


async def test_a_socket_that_cannot_be_sent_to_detaches_its_process() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    await socket.close()

    _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")
    await served

    assert (await viewer.process()).reason == "disconnected"


async def test_a_process_line_is_written_when_its_state_or_reason_changes() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()

    started = _start(relay)
    assert await viewer.process() == started
    _ = _serve(relay, _Socket())
    attached = await viewer.process()
    again = _Socket()
    _ = _serve(relay, again)
    again.push(_STATE)

    assert (started.state, attached.state) == ("starting", "attached")
    assert attached.since >= started.since
    # The same process on a new socket changes neither, so no line is written.
    assert await viewer.next() == _STATE


async def test_on_detach_the_kept_state_settings_and_lines_are_cleared() -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    for line in (_STATE, _SETTINGS, _event("ModelResponseStarted")):
        socket.push(line)
        _ = await viewer.next()

    socket.push(1006)
    await served
    detached = await viewer.process()
    late = _Viewer(relay)

    assert await late.next() == Opened(process=detached)
    # Its next frame is the process again, not a kept line.
    _ = await _attached(relay, late, _Socket())


async def test_a_host_stopped_closes_its_sockets_and_ends_its_waits() -> None:
    relay = SessionRelay()
    waiting = asyncio.ensure_future(relay.wait(_HOST, wait_sec=5, dropped=_here))
    await asyncio.sleep(0)
    _ = _start(relay)
    _ = await waiting
    viewer = _Viewer(relay)
    _ = await viewer.next()
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    held = asyncio.ensure_future(relay.wait(_HOST, wait_sec=5, dropped=_here))
    await asyncio.sleep(0)

    stopped = await relay.stop_host(_HOST)
    await served

    assert stopped == [_SESSION]
    assert relay.processes(_HOST) == []
    assert await socket.close_code() == wire_terminals.CLOSE_HOST_REVOKED
    assert socket.closed.result() == (
        wire_terminals.CLOSE_HOST_REVOKED,
        "its host was revoked",
    )
    assert (await viewer.process()).reason == "host revoked"
    with pytest.raises(HostRevokedError, match=f"^host {_HOST} was revoked$"):
        await asyncio.wait_for(held, 1)


async def test_a_host_stopped_forgets_its_unanswered_starts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    _ = _start(relay)

    assert await relay.stop_host(_HOST) == [_SESSION]

    process = relay.process(_SESSION)
    assert process is not None
    assert (process.state, process.reason) == ("detached", "host revoked")
    assert _detached_said("host revoked") in _said(caplog)
    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None


async def test_a_host_stopped_leaves_other_hosts_processes_and_ended_ones() -> None:
    relay = SessionRelay()
    started = _start(relay, host_id=_LAPTOP)
    _ = _start(relay, session_id=_ENDED, process=_OTHER)
    ended = await relay.stop(_ENDED)

    assert await relay.stop_host(_HOST) == []

    assert relay.process(_SESSION) == started
    assert relay.process(_ENDED) == ended


async def test_a_hosts_processes_are_those_that_may_still_run_there() -> None:
    relay = SessionRelay()
    starting, attached, dropped, exited = (UUID(int=100 + each) for each in range(4))
    _ = _start(relay, session_id=starting)
    for session_id in (attached, dropped, exited):
        viewer = _Viewer(relay, session_id)
        _ = await viewer.next()
        socket = _Socket()
        served = _serve(relay, socket, session_id=session_id, host_id=_HOST)
        _ = await viewer.process()
        if session_id != attached:
            socket.push(1006 if session_id == dropped else 1000)
            await served
    _ = _start(relay, session_id=_ENDED, process=_OTHER)
    _ = await relay.stop(_ENDED)
    elsewhere = _start(relay, host_id=_LAPTOP)

    # Starting, attached, or detached by a drop alone: what a stop would stop.
    assert relay.processes(_HOST) == [
        relay.process(starting),
        relay.process(attached),
        relay.process(dropped),
    ]
    assert relay.processes(_LAPTOP) == [elsewhere]
    assert relay.processes(UUID(int=99)) == []


class _Rule:
    """A rule whose answer the test sets; it counts each time it is asked."""

    def __init__(self) -> None:
        self.holds = True
        self.asked = 0

    async def __call__(self) -> bool:
        self.asked += 1
        return self.holds


async def _unknown() -> bool:
    """Raise, as a rule that cannot be asked now does."""
    raise ConnectionError("the database did not answer")


async def test_a_sweep_ends_the_stream_of_a_viewer_who_may_no_longer_read() -> None:
    relay = SessionRelay()
    rule = _Rule()
    lost, kept = _Viewer(relay, allowed=rule), _Viewer(relay)
    _ = await lost.next(), await kept.next()

    await relay.sweep()
    assert rule.asked == 1
    rule.holds = False
    await relay.sweep()
    relay.publish_records(_SESSION, part=0, records=[RecordBody(idx=0, kind="X")])

    # It reads nothing more, the record published after the sweep least of all.
    assert await lost.ended()
    assert await kept.next() == RecordLine(part=0, record=RecordBody(idx=0, kind="X"))


async def test_a_sweep_closes_the_socket_of_a_process_its_key_may_no_longer_serve(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=session_relay.__name__)
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    rule = _Rule()
    socket = _Socket()
    served = await _attached(relay, viewer, socket, allowed=rule)

    await relay.sweep()
    assert not socket.closed.done()
    rule.holds = False
    await relay.sweep()
    await served

    assert socket.closed.result() == (
        wire_terminals.CLOSE_REFUSED,
        "this key may no longer serve this session",
    )
    process = await viewer.process()
    assert (process.state, process.reason) == ("detached", "refused")
    assert _detached_said("refused") in _said(caplog)
    with pytest.raises(NotLiveError):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")


async def test_a_sweep_of_a_remote_agent_hands_its_service_a_stop() -> None:
    """A key refused ends its agent's unit too: one broken into need not heed a close."""
    relay = SessionRelay()
    _ = _start(relay, remote=True)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    rule = _Rule()
    served = _serve(relay, _Socket(), host_id=_HOST, allowed=rule)
    assert (await viewer.process()).state == "attached"
    rule.holds = False

    await relay.sweep()
    await served

    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) == StopProcess(
        process_id=_PROCESS,
    )


async def test_a_host_stopped_hands_out_no_stop_after_it() -> None:
    """A revoked service takes nothing more, so no stop waits for it."""
    relay = SessionRelay()
    _ = _start(relay, remote=True)
    _ = await relay.wait(_HOST, wait_sec=0, dropped=_here)

    assert await relay.stop_host(_HOST) == [_SESSION]

    assert await relay.wait(_HOST, wait_sec=0, dropped=_here) is None


async def test_a_rule_that_cannot_be_asked_leaves_its_stream_and_socket_up(
    caplog: pytest.LogCaptureFixture,
) -> None:
    relay = SessionRelay()
    viewer = _Viewer(relay, allowed=_unknown)
    _ = await viewer.next()
    socket = _Socket()
    _ = await _attached(relay, viewer, socket, allowed=_unknown)

    await relay.sweep()
    socket.push(_STATE)

    assert await viewer.next() == _STATE
    assert not socket.closed.done()
    unknown = [
        record
        for record in caplog.records
        if record.getMessage() == "session relay: whether a rule holds is unknown"
    ]
    # Once for the viewer, once for the socket, each with what the question raised.
    assert len(unknown) == 2
    assert all(
        isinstance(record.exc_info, tuple) and record.exc_info[0] is ConnectionError
        for record in unknown
    )


async def test_a_socket_replaced_while_its_rule_is_asked_is_left_to_its_successor() -> (
    None
):
    relay = SessionRelay()
    viewer = _Viewer(relay)
    _ = await viewer.next()
    asked, answer = asyncio.Event(), asyncio.Event()

    async def refused_late() -> bool:
        asked.set()
        _ = await answer.wait()
        return False

    first = await _attached(relay, viewer, _Socket(), allowed=refused_late)
    sweeping = asyncio.ensure_future(relay.sweep())
    _ = await asyncio.wait_for(asked.wait(), 1)
    successor = _Socket()
    _ = _serve(relay, successor)
    await first
    answer.set()
    await sweeping

    # The rule refused the socket it was asked of, which is gone; not its successor.
    assert not successor.closed.done()
    process = relay.process(_SESSION)
    assert process is not None
    assert process.state == "attached"


async def test_a_session_nothing_of_is_live_and_no_viewer_watches_is_forgotten() -> (
    None
):
    """A detached process whose key is still live may come back, and so is kept."""
    relay = SessionRelay()
    exited, dropped, keyed, watched, starting, attached = (
        UUID(int=100 + each) for each in range(6)
    )
    for session_id in (exited, dropped, keyed, watched, attached):
        socket = _Socket()
        served = _serve(
            relay,
            socket,
            session_id=session_id,
            process=UUID(int=200 + session_id.int),
        )
        await asyncio.sleep(0)
        if session_id != attached:
            socket.push(1006 if session_id == dropped else 1000)
            await served
    _ = _start(relay, session_id=starting)
    viewer = _Viewer(relay, watched)
    _ = await viewer.next()
    kept = {
        session_id: relay.process(session_id)
        for session_id in (keyed, watched, starting, attached)
    }

    relay.forget_idle(keyed=frozenset({UUID(int=200 + keyed.int)}))

    assert {session_id: relay.process(session_id) for session_id in kept} == kept
    assert set(relay._sessions) == set(kept)
    assert relay.watched(watched)


async def test_a_session_is_kept_while_the_process_a_start_replaced_holds_a_live_key() -> (
    None
):
    """Forgotten, the source a move stopped would attach as a process the relay never knew."""
    relay = SessionRelay()
    _ = _start(relay)
    _ = await relay.stop(_SESSION)
    _ = _start(relay, process=_OTHER)
    assert relay.give_up(_SESSION, process_id=_OTHER, taken=False)

    relay.forget_idle(keyed=frozenset({_PROCESS}))
    kept = relay.process(_SESSION)
    relay.forget_idle(keyed=frozenset())

    assert kept is not None
    assert (kept.process_id, kept.state) == (_OTHER, "detached")
    assert relay.process(_SESSION) is None


async def test_a_forgotten_sessions_next_process_attaches_as_a_new_one() -> None:
    relay = SessionRelay()
    socket = _Socket()
    served = _serve(relay, socket)
    await asyncio.sleep(0)
    socket.push(1000)
    await served

    relay.forget_idle(keyed=frozenset())
    assert relay.process(_SESSION) is None
    _ = _serve(relay, _Socket(), process=_OTHER)
    await asyncio.sleep(0)

    process = relay.process(_SESSION)
    assert process is not None
    assert (process.process_id, process.state) == (_OTHER, "attached")


async def test_a_viewer_of_nothing_leaves_nothing_behind() -> None:
    relay = SessionRelay()
    rule = _Rule()
    viewer = relay.lines(_SESSION, allowed=rule)
    assert await anext(viewer) == Opened()

    await viewer.aclose()
    await relay.sweep()

    assert relay.process(_SESSION) is None
    with pytest.raises(NotLiveError):
        _ = relay.send_input(_SESSION, _HALT, author="ada@x.y")
    # A closed stream's rule is asked no more, and the session is forgotten.
    assert rule.asked == 0
    assert relay._sessions == {}


async def test_each_process_move_tells_its_host() -> None:
    """A run starting, attaching or ending changes its host's listing; a line does not."""
    told: list[UUID] = []
    relay = SessionRelay(runs_changed=told.append)
    viewer = _Viewer(relay)
    _ = await viewer.next()
    _ = _start(relay)
    _ = await viewer.process()
    assert told == [_HOST]
    socket = _Socket()
    served = await _attached(relay, viewer, socket)
    await _ready(viewer, socket)
    assert told == [_HOST] * 2

    socket.push(1000)
    await served

    assert (await viewer.process()).state == "detached"
    assert told == [_HOST] * 3


async def test_forgetting_a_dropped_process_tells_its_host() -> None:
    """A run detached by a drop is still listed until the relay forgets it."""
    told: list[UUID] = []
    relay = SessionRelay(runs_changed=told.append)
    lines = relay.lines(_SESSION, allowed=_always)
    _ = await anext(lines)
    _ = _start(relay)
    _ = await anext(lines)
    socket = _Socket()
    served = _serve(relay, socket)
    _ = await anext(lines)
    # Up once its agent says what it does; a socket closing before that is a start's.
    socket.push(_STATE)
    assert await anext(lines) == _STATE
    socket.push(1006)
    await served
    await lines.aclose()
    dropped = relay.process(_SESSION)
    assert dropped is not None
    assert dropped.reason == "disconnected"
    assert relay.processes(_HOST) == [dropped]
    told.clear()

    relay.forget_idle(keyed=frozenset())

    assert relay.processes(_HOST) == []
    assert told == [_HOST]
    relay.forget_idle(keyed=frozenset())
    assert told == [_HOST]


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
