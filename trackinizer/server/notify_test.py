"""Tests for transactional notify plumbing."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, cast, override
from unittest.mock import AsyncMock
from uuid import UUID

import asyncio
import json

from treekle import json_loads

import pytest

from trackinizer.conftest import FakeEngine, executed_sql, make_conn, new_uuid
from trackinizer.lib.postgres import Conn, DatabaseEngine
from trackinizer.server import notify
from trackinizer.server.host_changes import HostChanges
from trackinizer.server.notify import (
    NOTIFICATION_BUFFER,
    NOTIFY_CHANNEL,
    SSE_PING,
    Notification,
    _publish_notifications,
    guard_transactions,
    iter_changed_ids,
    iter_sse_events,
    notify_after_commit,
    tx,
)


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from trackinizer.mock_test_support import MockConnection


class TestTx:
    @pytest.mark.asyncio
    async def test_code_changes_on_success(self) -> None:
        conn = make_conn()
        async with tx(cast(Conn, conn)):
            pass
        assert executed_sql(conn) == ["BEGIN", "COMMIT"]

    @pytest.mark.asyncio
    async def test_rollback_on_exception(self) -> None:
        conn = make_conn()
        with pytest.raises(ValueError, match="boom"):
            async with tx(cast(Conn, conn)):
                raise ValueError("boom")
        assert executed_sql(conn) == ["BEGIN", "ROLLBACK"]

    @pytest.mark.asyncio
    async def test_each_guard_runs_first_in_each_transaction_of_its_block(self) -> None:
        """In the order the blocks were entered; none outside its block."""
        conn = make_conn()
        ran: list[str] = []
        async with guard_transactions(partial(_note_guard, ran, "outer")):
            async with guard_transactions(partial(_note_guard, ran, "inner")):
                for _ in range(2):
                    async with tx(cast(Conn, conn)):
                        await conn.execute("UPDATE written")
            async with tx(cast(Conn, conn)):
                pass
        async with tx(cast(Conn, conn)):
            pass

        assert ran == ["outer BEGIN", "inner BEGIN"] * 2 + ["outer BEGIN"]
        assert executed_sql(conn).count("UPDATE written") == 2

    @pytest.mark.asyncio
    async def test_a_guards_refusal_rolls_back_before_the_write(self) -> None:
        conn = make_conn()
        with pytest.raises(PermissionError, match="refused"):
            async with guard_transactions(_refuse), tx(cast(Conn, conn)):
                await conn.execute("UPDATE written")
        assert executed_sql(conn) == ["BEGIN", "ROLLBACK"]

    @pytest.mark.asyncio
    async def testnotify_after_commit_suppresses_rollback_notifications(self) -> None:
        engine = FakeEngine()

        async def fail_after_buffering() -> None:
            async with notify_after_commit():
                buffer = NOTIFICATION_BUFFER.get()
                assert buffer is not None
                buffer.append(
                    Notification(
                        engine=cast(DatabaseEngine, engine),
                        subject_id=new_uuid(),
                    ),
                )
                raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            await fail_after_buffering()
        assert engine.notify_calls == []

    @pytest.mark.asyncio
    async def test_a_nested_buffer_joins_the_outer_one(self) -> None:
        # Only the outermost transaction publishes: an inner commit is not final.
        engine = FakeEngine()
        subject = new_uuid()
        async with notify_after_commit():
            outer = NOTIFICATION_BUFFER.get()
            async with notify_after_commit():
                inner = NOTIFICATION_BUFFER.get()
                assert inner is not None
                assert inner is outer
                inner.append(
                    Notification(
                        engine=cast(DatabaseEngine, engine),
                        subject_id=subject,
                    ),
                )
            assert engine.notify_calls == []
        assert NOTIFICATION_BUFFER.get() is None
        assert [json.loads(payload) for _, payload in engine.notify_calls] == [
            {"id": str(subject), "filed": True},
        ]

    @pytest.mark.asyncio
    async def test_publish_notifications_swallows_engine_errors(self) -> None:
        engine = FakeEngine()
        engine.notify_calls.clear()
        engine.notify_error = RuntimeError("network down")
        # Must not raise -- the transaction has committed; notify failures
        # are best-effort post-commit fanout.
        await _publish_notifications(
            [Notification(engine=cast(DatabaseEngine, engine), subject_id=new_uuid())],
        )

    @pytest.mark.asyncio
    async def test_publish_dedups_by_subject_id(self) -> None:
        # A cascade over N ancestors buffers N+1 entries, and a subject often
        # repeats (the changed row plus its own emit). Publishing one NOTIFY
        # per buffered entry costs N+1 round-trips for K distinct subjects.
        # Dedup by subject_id so each affected inquiry wakes its subscribers
        # exactly once -- the SSE relay carries only the id, so a second NOTIFY
        # for the same id is pure redundant latency.
        engine = FakeEngine()
        engine.notify_calls.clear()
        a, b = new_uuid(), new_uuid()
        await _publish_notifications(
            [
                Notification(engine=cast(DatabaseEngine, engine), subject_id=a),
                Notification(engine=cast(DatabaseEngine, engine), subject_id=b),
                Notification(engine=cast(DatabaseEngine, engine), subject_id=a),
                Notification(engine=cast(DatabaseEngine, engine), subject_id=b),
                Notification(engine=cast(DatabaseEngine, engine), subject_id=a),
            ],
        )
        published = {json.loads(payload)["id"] for _, payload in engine.notify_calls}
        assert published == {str(a), str(b)}
        assert len(engine.notify_calls) == 2, (
            "expected one NOTIFY per distinct subject_id, not one per buffered entry"
        )


class TestPingAudience:
    @pytest.mark.asyncio
    async def test_a_ping_names_the_audience_its_viewers_must_read(self) -> None:
        engine = FakeEngine()
        engine.notify_calls.clear()
        hidden, plain = new_uuid(), new_uuid()
        await _publish_notifications(
            [
                Notification(
                    engine=cast(DatabaseEngine, engine),
                    subject_id=hidden,
                    audience="staff",
                ),
                Notification(engine=cast(DatabaseEngine, engine), subject_id=plain),
            ],
        )
        assert [json.loads(payload) for _, payload in engine.notify_calls] == [
            {"id": str(hidden), "audience": "staff"},
            {"id": str(plain), "filed": True},
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "audiences",
        [("staff", None), (None, "staff")],
        ids=["audience first", "audience last"],
    )
    async def test_a_ping_for_every_viewer_covers_the_one_for_readers(
        self,
        audiences: tuple[str | None, str | None],
    ) -> None:
        # The ping for every viewer already wakes the readers, so the second says
        # nothing more; and it must not be the only one sent, which would wake no
        # viewer who does not read the audience.
        engine = FakeEngine()
        engine.notify_calls.clear()
        subject = new_uuid()
        await _publish_notifications(
            [
                Notification(
                    engine=cast(DatabaseEngine, engine),
                    subject_id=subject,
                    audience=audience,
                )
                for audience in audiences
            ],
        )
        assert [json.loads(payload) for _, payload in engine.notify_calls] == [
            {"id": str(subject), "filed": True},
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("filings", "filed"),
        [
            ((False, False), False),
            ((False, True), True),
            ((True, False), True),
            ((None, False), False),
        ],
        ids=["neither", "filed last", "filed first", "after a transcript's"],
    )
    async def test_a_rows_ping_says_filed_when_any_of_its_pings_does(
        self,
        filings: tuple[bool | None, bool],
        filed: bool,
    ) -> None:
        """``None`` stands for a transcript's ping, whose own filing says nothing."""
        engine = FakeEngine()
        subject = new_uuid()
        await _publish_notifications(
            [
                Notification(
                    engine=cast(DatabaseEngine, engine),
                    subject_id=subject,
                    audience="open" if filing is None else None,
                    filed=filing is not False,
                )
                for filing in filings
            ],
        )
        assert [json.loads(payload) for _, payload in engine.notify_calls] == [
            {"id": str(subject), "filed": filed},
        ]

    @pytest.mark.asyncio
    async def test_a_stream_relays_a_ping_only_when_its_viewer_hears_it(self) -> None:
        """The viewer is asked of every ping, a row's as a transcript's; a ping that
        does not say no chat filed its row reads as filed.
        """
        engine = FakeEngine()
        hidden, shown, plain, unread = new_uuid(), new_uuid(), new_uuid(), new_uuid()
        engine.listen_messages = [
            json.dumps({"id": str(hidden), "audience": "private"}),
            json.dumps({"id": str(shown), "audience": "open"}),
            json.dumps({"id": str(plain), "filed": False}),
            json.dumps({"id": str(unread)}),
        ]
        hearing = _Hearing(heard=frozenset({shown, plain}))

        relayed = [
            frame
            async for frame in iter_sse_events(
                cast(DatabaseEngine, engine),
                hears=hearing.hears,
                is_active=_still_heard,
            )
        ]

        assert relayed == [b": open\n\n", _frame(shown), _frame(plain)]
        assert hearing.asked == [
            (hidden, "private", True),
            (shown, "open", True),
            (plain, None, False),
            (unread, None, True),
        ]

    @pytest.mark.asyncio
    async def test_the_canvas_stream_drops_it_too(self) -> None:
        engine = FakeEngine()
        hidden, unread, shown = new_uuid(), new_uuid(), new_uuid()
        engine.listen_messages = [
            json.dumps({"id": str(hidden), "audience": "staff"}),
            json.dumps({"id": str(unread)}),
            json.dumps({"id": str(shown)}),
        ]

        changed = [
            subject
            async for subject in iter_changed_ids(
                cast(DatabaseEngine, engine),
                hears=_Hearing(heard=frozenset({shown})).hears,
            )
        ]

        assert changed == [str(shown)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        ['{"id": "abc-123", "audience": 5}', '{"id": "abc-123", "audience": "open"}'],
        ids=["audience no name", "session no uuid"],
    )
    async def test_a_transcripts_ping_that_names_no_session_is_logged_and_dropped(
        self,
        payload: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        engine = FakeEngine()
        engine.listen_messages = [payload]
        hearing = _Hearing(heard=frozenset())
        with caplog.at_level("WARNING"):
            frames = [
                frame
                async for frame in iter_sse_events(
                    cast(DatabaseEngine, engine),
                    hears=hearing.hears,
                    is_active=_still_heard,
                )
            ]
        assert frames == [b": open\n\n"]
        assert [r.levelname for r in caplog.records] == ["WARNING"]
        assert hearing.asked == []


class TestSseEvents:
    @pytest.mark.asyncio
    async def test_malformed_payload_is_logged_not_silently_dropped(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # A malformed NOTIFY payload (not JSON, missing ``id``, or an ``id`` that
        # names no inquiry) is dropped so one bad row can't kill the stream -- but
        # it must be LOGGED, not silently swallowed, or a payload-shape regression
        # is invisible.
        engine = FakeEngine()
        malformed = ["not json", '{"no_id": true}', '{"id": "abc-123"}']
        engine.listen_messages = [*malformed, _payload(_ROW)]
        with caplog.at_level("WARNING"):
            frames = [
                frame
                async for frame in iter_sse_events(
                    cast(DatabaseEngine, engine),
                    hears=_HEARS_ROW.hears,
                    is_active=_still_heard,
                )
            ]
        # Only the well-formed payload yields a frame.
        assert frames == [b": open\n\n", _frame(_ROW)]
        # Both malformed payloads were logged (one per drop), naming the
        # channel and the payload, so an operator can find the producer.
        assert [
            (r.name, r.getMessage()) for r in caplog.records if r.levelname == "WARNING"
        ] == [
            (
                "trackinizer.server.notify",
                f"dropping malformed NOTIFY payload on {NOTIFY_CHANNEL}: {payload!r}",
            )
            for payload in malformed
        ]

    @pytest.mark.asyncio
    async def test_quiet_stream_opens_at_once(self) -> None:
        # A proxy in front of production holds response headers until the first
        # body byte; a stream with no change never opened and got a 524 at 125 s.
        engine = _QueueEngine()
        stream = iter_sse_events(
            cast(DatabaseEngine, engine),
            hears=_HEARS_ROW.hears,
            is_active=_still_heard,
        )
        async with asyncio.timeout(1):
            assert await anext(stream) == b": open\n\n"
        await stream.aclose()

    @pytest.mark.asyncio
    async def test_a_stream_ends_at_a_keepalive_once_its_viewer_may_not_hear_it(
        self,
    ) -> None:
        """Asked at each keepalive, even while changes arrive: a sign-out ends it."""
        engine = _QueueEngine()
        hears = AsyncMock(side_effect=[True, False])
        stream = iter_sse_events(
            cast(DatabaseEngine, engine),
            hears=_HEARS_ROW.hears,
            is_active=hears,
            keepalive_sec=0.01,
        )
        async with asyncio.timeout(1):
            frames = [frame async for frame in stream]

        assert frames == [b": open\n\n", SSE_PING, SSE_PING]
        assert hears.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("keepalive_sec", "asked"),
        [(10.0, 0), (0.0, 1)],
        ids=["within a keepalive", "a keepalive on"],
    )
    async def test_a_busy_stream_is_asked_once_a_keepalive_has_passed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        keepalive_sec: float,
        asked: int,
    ) -> None:
        """A change within a keepalive is relayed unasked; a keepalive on, asked first.

        The stream's clock stands still, so a change is a keepalive on only when the
        keepalive is none.
        """
        monkeypatch.setattr(
            notify,
            "time",
            SimpleNamespace(monotonic=partial(float, 1000)),
        )
        engine = _QueueEngine()
        engine.queue.put_nowait(_payload(_ROW))
        question = AsyncMock(return_value=True)
        stream = iter_sse_events(
            cast(DatabaseEngine, engine),
            hears=_HEARS_ROW.hears,
            is_active=question,
            keepalive_sec=keepalive_sec,
        )
        async with asyncio.timeout(1):
            frames = [await anext(stream), await anext(stream)]
        await stream.aclose()

        assert frames == [b": open\n\n", _frame(_ROW)]
        assert question.call_count == asked

    @pytest.mark.asyncio
    async def test_a_slow_sign_in_question_holds_no_ping(self) -> None:
        """Asked in a task of its own, as the canvas stream asks it; closing cancels it."""
        cancelled = asyncio.Event()

        async def slow() -> bool:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return True

        stream = iter_sse_events(
            cast(DatabaseEngine, _QueueEngine()),
            hears=_HEARS_ROW.hears,
            is_active=slow,
            keepalive_sec=0.01,
        )
        async with asyncio.timeout(1):
            frames = [await anext(stream), await anext(stream), await anext(stream)]
        await stream.aclose()

        assert frames == [b": open\n\n", SSE_PING, SSE_PING]
        assert cancelled.is_set()

    @pytest.mark.asyncio
    async def test_a_sign_in_question_that_fails_ends_no_stream(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A database blip counts as a yes, as the relays count it."""
        stream = iter_sse_events(
            cast(DatabaseEngine, _QueueEngine()),
            hears=_HEARS_ROW.hears,
            is_active=AsyncMock(side_effect=OSError("database blip")),
            keepalive_sec=0.01,
        )
        async with asyncio.timeout(1):
            frames = [await anext(stream) for _ in range(4)]
        await stream.aclose()

        assert frames == [b": open\n\n", SSE_PING, SSE_PING, SSE_PING]
        unknown = [
            r for r in caplog.records if r.getMessage() == "stream: liveness unknown"
        ]
        assert unknown
        assert {r.name for r in unknown} == {"trackinizer.server.notify"}
        assert all(
            isinstance(r.exc_info, tuple) and isinstance(r.exc_info[1], OSError)
            for r in unknown
        )

    @pytest.mark.asyncio
    async def test_quiet_stream_sends_keepalives_and_still_relays(self) -> None:
        # A keep-alive must not end the subscription: cancelling a pending
        # ``anext`` would close the engine's listen generator.
        engine = _QueueEngine()
        stream = iter_sse_events(
            cast(DatabaseEngine, engine),
            hears=_HEARS_ROW.hears,
            is_active=_still_heard,
            keepalive_sec=0.01,
        )
        async with asyncio.timeout(1):
            assert await anext(stream) == b": open\n\n"
            assert await anext(stream) == b"event: ping\ndata: {}\n\n"
            assert await anext(stream) == b"event: ping\ndata: {}\n\n"
            engine.queue.put_nowait(_payload(_ROW))
            frame = await anext(stream)
            while frame == b"event: ping\ndata: {}\n\n":
                frame = await anext(stream)
        assert frame == _frame(_ROW)
        assert engine.channels == [NOTIFY_CHANNEL]
        await stream.aclose()

    @pytest.mark.asyncio
    async def test_a_change_right_after_open_reaches_the_stream(self) -> None:
        # A client starts its reads once the stream says ``open`` and counts on
        # the stream for every change after. The stream subscribed only after it
        # said ``open``, so a change in between reached neither: the client had
        # to read everything again on every open.
        engine = _QueueEngine()
        stream = iter_sse_events(
            cast(DatabaseEngine, engine),
            hears=_HEARS_ROW.hears,
            is_active=_still_heard,
            keepalive_sec=0.01,
        )
        async with asyncio.timeout(1):
            assert await anext(stream) == b": open\n\n"
            engine.publish(_payload(_ROW))
            frame = await anext(stream)
            while frame == b"event: ping\ndata: {}\n\n":
                frame = await anext(stream)
        assert frame == _frame(_ROW)
        await stream.aclose()

    @pytest.mark.asyncio
    async def test_the_web_stream_relays_its_callers_host_changes_as_a_named_event(
        self,
    ) -> None:
        """Only the follower's own owner's bumps, as ``event: hosts`` carrying ``t`` alone."""
        changes = HostChanges()
        hosts = changes.follow("ada@x.y")
        stream = iter_sse_events(
            cast(DatabaseEngine, _QueueEngine()),
            hears=_HEARS_ROW.hears,
            is_active=_still_heard,
            hosts=hosts,
        )
        async with asyncio.timeout(1):
            assert await anext(stream) == b": open\n\n"
            changes.bump("bob@x.y")
            changes.bump("ada@x.y")
            event = await anext(stream)
        await stream.aclose()

        name, data, end = event.decode().split("\n", 2)
        assert (name, end) == ("event: hosts", "\n")
        assert json_loads(data.removeprefix("data: "), dict[str, int]).keys() == {"t"}
        with pytest.raises(StopAsyncIteration):
            await anext(hosts)

    @pytest.mark.asyncio
    async def test_the_changed_ids_listen_on_the_notify_channel(self) -> None:
        engine = _QueueEngine()
        changes = iter_changed_ids(cast(DatabaseEngine, engine), hears=_HEARS_ROW.hears)
        engine.queue.put_nowait(_payload(_ROW))
        async with asyncio.timeout(1):
            assert await anext(changes) == str(_ROW)
        assert engine.channels == [NOTIFY_CHANNEL]
        await changes.aclose()

    @pytest.mark.asyncio
    async def test_a_quiet_stream_waits_25_seconds_before_a_ping(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The page counts a stream silent for 2.5 times this wait as dead, and the
        # edge cuts one idle for 125 s, so the default is part of both contracts.
        waited: list[float | None] = []
        real_wait = asyncio.wait

        async def wait(
            pending: set[asyncio.Future[str]],
            **options: float | None,
        ) -> tuple[set[asyncio.Future[str]], set[asyncio.Future[str]]]:
            waited.append(options.get("timeout"))
            if not options:
                return await real_wait(pending)
            return set(), pending

        monkeypatch.setattr(asyncio, "wait", wait)
        stream = iter_sse_events(
            cast(DatabaseEngine, _QueueEngine()),
            hears=_HEARS_ROW.hears,
            is_active=_still_heard,
        )
        assert await anext(stream) == b": open\n\n"
        assert await anext(stream) == SSE_PING
        await stream.aclose()
        assert waited == [25.0, None]

    @pytest.mark.asyncio
    async def test_closing_the_stream_ends_the_subscription(self) -> None:
        # A client that disconnects must not leave its queue on the bus.
        engine = _QueueEngine()
        stream = iter_sse_events(
            cast(DatabaseEngine, engine),
            hears=_HEARS_ROW.hears,
            is_active=_still_heard,
            keepalive_sec=0.01,
        )
        async with asyncio.timeout(1):
            await anext(stream)
            await anext(stream)
        assert engine.listening == 1
        await stream.aclose()
        assert engine.listening == 0


@dataclass(frozen=True, slots=True, kw_only=True)
class _Hearing:
    """A viewer who hears of the changes to these inquiries alone."""

    heard: frozenset[UUID]
    asked: list[tuple[UUID, str | None, bool]] = field(default_factory=list)

    async def hears(self, subject_id: UUID, audience: str | None, filed: bool) -> bool:
        """Note what was asked, and hear it when the inquiry is one of ``heard``."""
        self.asked.append((subject_id, audience, filed))
        return subject_id in self.heard


_ROW: Final = UUID(int=1)

_HEARS_ROW: Final = _Hearing(heard=frozenset({_ROW}))
"""A viewer who hears of the changes to ``_ROW`` alone."""


async def _still_heard() -> bool:
    """Answer that the viewer may still hear the stream."""
    return True


def _frame(subject: object) -> bytes:
    return f'data: {{"id": "{subject}"}}\n\n'.encode()


def _payload(subject: UUID) -> str:
    return json.dumps({"id": str(subject)})


class _QueueEngine(FakeEngine):
    """A ``FakeEngine`` whose listen waits on a queue, as a quiet channel does."""

    def __init__(self) -> None:
        super().__init__()
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.listening = 0
        self.channels: list[str] = []

    @override
    def listen(self, channel: str) -> AsyncGenerator[str]:
        self.channels.append(channel)
        return self._listen()

    def publish(self, payload: str) -> None:
        """Deliver ``payload`` as the engines' bus does: to a subscribed listener only."""
        if self.listening:
            self.queue.put_nowait(payload)

    async def _listen(self) -> AsyncGenerator[str]:
        self.listening += 1
        try:
            while True:
                yield await self.queue.get()
        finally:
            self.listening -= 1


async def _note_guard(ran: list[str], name: str, conn: Conn) -> None:
    """Note that guard ``name`` ran, and the last statement its transaction sent."""
    ran.append(f"{name} {executed_sql(cast('MockConnection', conn))[-1]}")


async def _refuse(conn: Conn) -> None:
    del conn
    raise PermissionError("refused")


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
