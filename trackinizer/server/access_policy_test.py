"""Tests for the access-policy seam: its value types, the default, and the read gate."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast, override

import uuid

import pytest

from trackinizer.conftest import FakeEngine, executed_sql, make_conn
from trackinizer.server import access_policy
from trackinizer.server.access_policy import (
    AccessDeniedError,
    ChangePings,
    DefaultPolicy,
    Principal,
    Resource,
    inquiry_read_filter,
)
from trackinizer.server.values import vetted_sql


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from trackinizer.lib.postgres import Conn, DatabaseEngine
    from trackinizer.server.access_policy import ResourceKind


_READER = Principal(email="ada@example.com", role="viewer")
_SESSION = Resource(kind="session", id=str(uuid.UUID(int=7)), account="ada@example.com")


class _GroupPolicy(DefaultPolicy):
    """Reads only the rows a group grant names, binding the reader's groups."""

    @override
    def read_filter(
        self,
        kind: ResourceKind,
        alias: str,
        *,
        params: list[object],
        principal: Principal,
    ) -> str:
        params.append(sorted(principal.groups))
        return f"{alias}.kind = '{kind}' AND {alias}.grp = ANY(${len(params)})"


@dataclass(frozen=True, slots=True, kw_only=True)
class _AskedPolicy(DefaultPolicy):
    """Reads every row, and notes each filter it is asked for."""

    asked: list[tuple[str, str, Principal]] = field(default_factory=list)

    @override
    def read_filter(
        self,
        kind: ResourceKind,
        alias: str,
        *,
        params: list[object],
        principal: Principal,
    ) -> str:
        del params
        self.asked.append((kind, alias, principal))
        return "TRUE"


def test_a_principal_defaults_no_groups_and_no_key() -> None:
    assert (_READER.groups, _READER.api_key_id) == (frozenset(), None)


def test_a_resource_defaults_no_account() -> None:
    assert Resource(kind="host", id="box").account is None


def test_access_denied_is_an_exception_carrying_its_message() -> None:
    with pytest.raises(AccessDeniedError, match=r"^no grant$"):
        raise AccessDeniedError("no grant")


@pytest.mark.parametrize(
    ("policy", "principal"),
    [(None, _READER), (DefaultPolicy(), None), (None, None)],
    ids=["no policy", "no principal", "neither"],
)
def test_a_trusted_internal_read_is_unrestricted(
    policy: DefaultPolicy | None,
    principal: Principal | None,
) -> None:
    params: list[object] = []

    predicate = inquiry_read_filter(
        "s.inquiry_id",
        policy=policy,
        principal=principal,
        params=params,
    )

    assert (predicate, params) == ("TRUE", [])


def test_the_default_policy_reads_every_row_without_a_subquery() -> None:
    params: list[object] = []

    predicate = inquiry_read_filter(
        "s.inquiry_id",
        policy=DefaultPolicy(),
        principal=_READER,
        params=params,
    )

    assert (predicate, params) == ("TRUE", [])


def test_a_restricting_policy_gates_the_reference_by_its_inquiry_row() -> None:
    params: list[object] = ["earlier"]
    reader = Principal(email="ada@example.com", role="viewer", groups=frozenset({"g"}))

    predicate = inquiry_read_filter(
        "s.inquiry_id",
        policy=_GroupPolicy(),
        principal=reader,
        params=params,
    )

    assert predicate == (
        "EXISTS (SELECT 1 FROM inquiries readable_inquiry "
        "WHERE readable_inquiry.id = s.inquiry_id AND ("
        "readable_inquiry.kind = 'inquiry' AND readable_inquiry.grp = ANY($2)))"
    )
    assert params == ["earlier", ["g"]]


@pytest.mark.asyncio
async def test_the_default_policy_allows_everything_and_sends_nothing() -> None:
    mock = make_conn()
    conn = cast("Conn", mock)
    policy = DefaultPolicy()

    assert await policy.groups(conn, _READER) == frozenset()
    assert await policy.chat_reader_groups(conn, conversation=uuid.UUID(int=1)) == {}
    await policy.check(conn, principal=_READER, resource=_SESSION, action="write")
    await policy.on_create(conn, principal=None, resource=_SESSION)
    await policy.prepare_account_change(conn, resource=_SESSION)
    await policy.validate(conn, resource=_SESSION)
    await policy.on_user(conn, email="ada@example.com", role="writer")
    await policy.prepare_audience_change(conn)
    await policy.on_audience(conn, principal=_READER, resource=_SESSION)
    await policy.on_purge(
        conn,
        resource=_SESSION,
        actor="ada@example.com",
        api_key_id=None,
    )

    assert executed_sql(mock) == []
    assert mock.fetchrow.call_count == mock.fetchval.call_count == 0


@pytest.mark.asyncio
async def test_a_rows_ping_is_heard_as_the_row_is_read_and_the_answer_kept() -> None:
    engine = FakeEngine()
    engine.conn.fetchval.side_effect = [False, True]
    row = uuid.UUID(int=9)
    pings = _pings(engine, keep_sec=60.0)

    first = await pings.hears(row, None, True)
    kept = await pings.hears(row, None, True)
    pings.keep_sec = 0.0
    asked_again = await pings.hears(row, None, True)

    params: list[object] = [row]
    readable = inquiry_read_filter(
        "$1::uuid",
        policy=_GroupPolicy(),
        principal=_GROUPED,
        params=params,
    )
    assert (first, kept, asked_again) == (False, False, True)
    assert [call.args for call in engine.conn.fetchval.await_args_list] == [
        (
            vetted_sql(
                "SELECT NOT EXISTS (SELECT 1 FROM inquiries WHERE id = $1::uuid) OR ",
                readable,
            ),
            *params,
        ),
    ] * 2


@pytest.mark.asyncio
async def test_a_rows_answer_is_kept_for_less_than_keep_sec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([100.0, 129.9, 130.0])
    monkeypatch.setattr(access_policy, "monotonic", lambda: next(clock))
    engine = FakeEngine()
    engine.conn.fetchval.side_effect = [True, False]
    row = uuid.UUID(int=9)
    pings = _pings(engine, keep_sec=30.0)

    heard = [await pings.hears(row, None, True) for _ in range(3)]

    assert heard == [True, True, False]


@pytest.mark.asyncio
async def test_a_transcripts_ping_is_heard_as_its_transcript_is_read() -> None:
    engine = FakeEngine()
    asked: list[tuple[uuid.UUID, str]] = []

    async def transcripts(session_id: uuid.UUID, audience: str) -> bool:
        asked.append((session_id, audience))
        return audience == "open"

    pings = _pings(engine, transcripts=transcripts)
    session = uuid.UUID(int=3)

    heard = [
        await pings.hears(session, "open", False),
        await pings.hears(session, "staff", False),
    ]

    assert heard == [True, False]
    assert asked == [(session, "open"), (session, "staff")]
    assert engine.conn.fetchval.await_count == 0


@pytest.mark.asyncio
async def test_a_full_store_of_answers_is_asked_afresh() -> None:
    engine = FakeEngine()
    engine.conn.fetchval.side_effect = [True, True, True]
    first, second = uuid.UUID(int=1), uuid.UUID(int=2)
    pings = _pings(engine, most_kept=1)

    for row in (first, second, first):
        assert await pings.hears(row, None, True)

    assert engine.conn.fetchval.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "filed", "asks"),
    [
        (DefaultPolicy(), False, False),
        (DefaultPolicy(), True, True),
        (_GroupPolicy(), False, True),
    ],
    ids=["no chat, no filter", "filed from a chat", "a filtering policy"],
)
async def test_only_a_row_no_chat_filed_under_no_filter_is_heard_unasked(
    policy: DefaultPolicy,
    filed: bool,
    asks: bool,
) -> None:
    engine = FakeEngine()
    engine.conn.fetchval.return_value = False
    pings = ChangePings(
        engine=cast("DatabaseEngine", engine),
        policy=policy,
        principal=_GROUPED,
        transcripts=_deaf,
    )

    heard = await pings.hears(uuid.UUID(int=9), None, filed)

    assert (heard, engine.conn.fetchval.await_count) == (not asks, int(asks))


@pytest.mark.asyncio
async def test_the_policy_is_asked_of_rows_as_the_read_gate_asks() -> None:
    """Of the stream's viewer, about inquiries, as ``reads_every_row`` asks."""
    policy = _AskedPolicy()
    pings = ChangePings(
        engine=cast("DatabaseEngine", FakeEngine()),
        policy=policy,
        principal=_GROUPED,
        transcripts=_deaf,
    )

    assert await pings.hears(uuid.UUID(int=9), None, False)
    assert policy.asked == [("inquiry", "t", _GROUPED)]


_GROUPED = Principal(email="ada@example.com", role="viewer", groups=frozenset({"g"}))


async def _deaf(session_id: uuid.UUID, audience: str) -> bool:
    del session_id, audience
    return False


def _pings(
    engine: FakeEngine,
    *,
    transcripts: Callable[[uuid.UUID, str], Awaitable[bool]] = _deaf,
    keep_sec: float = 30.0,
    most_kept: int = 4_096,
) -> ChangePings:
    """Hear changes as ``_GROUPED`` under ``_GroupPolicy``, asking ``engine``."""
    return ChangePings(
        engine=cast("DatabaseEngine", engine),
        policy=_GroupPolicy(),
        principal=_GROUPED,
        transcripts=transcripts,
        keep_sec=keep_sec,
        most_kept=most_kept,
    )


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
