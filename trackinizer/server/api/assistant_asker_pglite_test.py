"""The assistant reads a session it cannot read only for an asker who may.

The configured assistant reads ``open`` only, so a ``staff`` session is beyond it. It
sends a line for no one, not even the user whose session it is: input is reached with
that user's own credentials alone. Each send test goes through the real route, by
name, and reads what reached the session's agent process. The assistant reads a
session's transcript for a user into the chat it answers them in, through each route
that reads one by id, exactly when the user reads both; a ``staff`` session only once
the chat is ``staff`` too, so no member who lacks staff reads what it read, which only
the chat's starter makes it; and any other only when everyone who reads the chat
reads it. The server is one organisation, as alpha is, unless a test says otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4

import httpx2
import pytest
import pytest_asyncio

from trackinizer.server.api.conftest import (
    install_identity,
    make_test_identity,
    patch_state,
)
from trackinizer.server.api.session_test_support import ServingRelay
from trackinizer.server.config import Assistant, Config
from trackinizer.server.store.core import Store
from trackinizer.wire.audience import AUDIENCES
from trackinizer.wire.wire_science_chat import chat_session_id


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from trackinizer.server.auth import Role


pytestmark = [pytest.mark.db_pglite, pytest.mark.asyncio(loop_scope="session")]

_READS: Final = ("parts", "records", "turns")

_ASSISTANT: Final = "scout@example.com"
_STAFF: Final = "lee@staff.example"
_STAFF_VIEWER: Final = "vs@staff.example"
_STAFF_ADMIN: Final = "ada@staff.example"
_OPEN_WRITER: Final = "wes@open.example"
_OPEN_VIEWER: Final = "vi@open.example"
_OPEN_ADMIN: Final = "root@open.example"
_DISABLED: Final = "dis@staff.example"
_GHOST: Final = "ghost@staff.example"
"""Named as staff, with no account: the name alone must lend nothing."""
_CONFIG: Final = Config(
    assistant=Assistant(actor="scout", email=_ASSISTANT),
    staff=(_STAFF, _STAFF_VIEWER, _STAFF_ADMIN, _DISABLED, _GHOST),
    chat_orgs="single",
)
_USERS: Final = (
    (_ASSISTANT, "writer", "active"),
    (_STAFF, "writer", "active"),
    (_STAFF_VIEWER, "viewer", "active"),
    (_STAFF_ADMIN, "admin", "active"),
    (_OPEN_WRITER, "writer", "active"),
    (_OPEN_VIEWER, "viewer", "active"),
    (_OPEN_ADMIN, "admin", "active"),
    (_DISABLED, "writer", "disabled"),
)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Live:
    """A live session, by the name a send addresses it with."""

    id: UUID
    actor: str


@dataclass(frozen=True, slots=True, kw_only=True)
class _Served:
    """The real routes over three live sessions, and who may send to them."""

    http: httpx2.AsyncClient
    store: Store
    relay: ServingRelay
    others: _Live
    wes_own: _Live
    public: _Live

    @classmethod
    def act_as(cls, email: str, *, role: Role = "writer", staff: bool = False) -> None:
        """Answer every following request as the user with this account."""
        install_identity(
            replace(
                make_test_identity(
                    user_id=uuid4(),
                    api_key_id=None,
                    email=email,
                    role=role,
                ),
                read_audiences=AUDIENCES if staff else frozenset({"open", "private"}),
            ),
        )

    async def send(
        self,
        to: _Live,
        *,
        asker: str | None = None,
    ) -> httpx2.Response:
        """Send ``hi`` to ``to`` by name, naming ``asker`` when there is one."""
        named = {} if asker is None else {"asker": asker}
        return await self.http.post(
            "/api/messages",
            json={"actor": to.actor, "room": "ops", "text": "hi", **named},
        )

    def queued(self, to: _Live) -> int:
        """Return how many lines reached ``to``'s agent process."""
        return [sent[0] for sent in self.relay.sent].count(to.id)

    async def reads(
        self,
        of: _Live,
        *,
        asker: str | None = None,
        chat: UUID | None = None,
    ) -> list[int]:
        """Read ``of`` by each transcript route; return the status of each."""
        named = {
            name: str(value)
            for name, value in (("asker", asker), ("chat", chat))
            if value is not None
        }
        return [
            (
                await self.http.get(f"/api/sessions/{of.id}/{route}", params=named)
            ).status_code
            for route in _READS
        ]

    async def chat(self, *, starter: str, audience: str = "open") -> _Chat:
        """Begin a chat as the assistant does, for ``starter``, in ``audience``."""
        conversation, session = uuid4(), uuid4()
        async with self.store.engine.acquire() as conn:
            key = await conn.fetchval(
                "INSERT INTO api_keys (id, user_id, name, secret_hash, prefix, role) "
                "SELECT $1, id, 'scout', 'test-hash', 'trax_test', 'writer' "
                "FROM users WHERE email = $2 RETURNING id",
                uuid4(),
                _ASSISTANT,
            )
            await conn.execute(
                "INSERT INTO inquiries (id, kind, seq, status, account, title, owner, "
                "agentsession_cli, agentsession_audience, agentsession_cli_session_id, "
                "agentsession_opened_by_api_key_id) VALUES ($1, 'AgentSession', "
                "nextval('seq_agentsession'), 'active', $2, 'Science chat', $3, "
                "'assistant', $4, $5, $6)",
                session,
                starter,
                f"chat-{conversation.hex[:12]}",
                audience,
                chat_session_id(conversation),
                key,
            )
        return _Chat(conversation=conversation, session=_Live(id=session, actor=""))

    async def chat_audiences(self, chat: _Chat) -> list[str]:
        """Return the audience of every session under the chat's id."""
        async with self.store.engine.acquire() as conn:
            rows = await conn.fetch(
                "SELECT agentsession_audience FROM inquiries "
                "WHERE agentsession_cli_session_id = $1",
                chat_session_id(chat.conversation),
            )
        return [str(row["agentsession_audience"]) for row in rows]

    async def moves(self, chat: _Chat) -> list[tuple[str, str, str, str]]:
        """Return each audience move the change log audited for the chat's session."""
        async with self.store.engine.acquire() as conn:
            rows = await conn.fetch(
                "SELECT actor, reason, old_agentsession_audience, "
                "new_agentsession_audience FROM change_log "
                "WHERE subject_id = $1 AND kind = 'agentsession_audience'",
                chat.session.id,
            )
        return [
            (
                str(row["actor"]),
                str(row["reason"]),
                str(row["old_agentsession_audience"]),
                str(row["new_agentsession_audience"]),
            )
            for row in rows
        ]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Chat:
    """A science chat the assistant began, and its one session."""

    conversation: UUID
    session: _Live


async def _live(store: Store, *, actor: str, account: str, audience: str) -> _Live:
    """Insert a live session of ``account`` in ``audience``."""
    session_id = uuid4()
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, owner, "
            "agentsession_cli, agentsession_rooms, agentsession_audience) "
            "VALUES ($1, 'AgentSession', nextval('seq_agentsession'), 'active', "
            "$2, $3, $3, 'codex', ARRAY['ops'], $4)",
            session_id,
            account,
            actor,
            audience,
        )
    return _Live(id=session_id, actor=actor)


@pytest_asyncio.fixture(loop_scope="session")
async def served(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Served]:
    """Serve with the assistant and the staff configured, over three live sessions."""
    client, store = pglite_route_client
    patch_state(monkeypatch, "config", _CONFIG)
    relay = ServingRelay()
    patch_state(monkeypatch, "session_relay", relay)
    async with store.engine.acquire() as conn:
        for email, role, status in _USERS:
            await conn.execute(
                "INSERT INTO users (id, email, name, role, status, "
                "visual_canvas_enabled) VALUES ($1, $2, 'n', $3, $4, TRUE)",
                uuid4(),
                email,
                role,
                status,
            )
    yield _Served(
        http=client,
        store=store,
        relay=relay,
        others=await _live(
            store,
            actor="lead",
            account="tester@example.com",
            audience="staff",
        ),
        wes_own=await _live(
            store,
            actor="wes-run",
            account=_OPEN_WRITER,
            audience="staff",
        ),
        public=await _live(
            store,
            actor="pub",
            account="tester@example.com",
            audience="open",
        ),
    )


def _refusal(response: httpx2.Response) -> object:
    """Return the body of a 403 and require that it names the audience."""
    assert response.status_code == 403, response.text
    return response.json()


async def test_it_is_refused_a_staff_session_when_it_names_no_asker(
    served: _Served,
) -> None:
    served.act_as(_ASSISTANT)

    refused = await served.send(served.others)

    assert _refusal(refused) == {
        "detail": {"code": "session_audience", "audience": "staff"},
    }
    assert served.queued(served.others) == 0


async def test_it_relays_for_no_one_not_even_the_user_whose_session_it_is(
    served: _Served,
) -> None:
    """Wes's run is reached with Wes's own credentials alone: a send naming him is refused."""
    served.act_as(_ASSISTANT)

    named = await served.send(served.wes_own, asker=_OPEN_WRITER)
    as_itself = await served.send(served.wes_own)

    assert named.status_code == 422, named.text
    assert _refusal(as_itself) == {
        "detail": {"code": "session_audience", "audience": "staff"},
    }
    assert served.queued(served.wes_own) == 0


async def test_reading_an_open_session_grants_the_assistant_no_input_rights(
    served: _Served,
) -> None:
    served.act_as(_ASSISTANT)

    refused = await served.send(served.public)

    assert refused.status_code == 403, refused.text
    assert served.queued(served.public) == 0


@pytest.mark.parametrize("asker", [_STAFF, _STAFF_VIEWER])
async def test_it_reads_a_staff_transcript_for_an_asker_who_holds_staff(
    served: _Served,
    asker: str,
) -> None:
    """A viewer reads what they hold as any writer does, into their chat."""
    chat = await served.chat(starter=asker)
    served.act_as(_ASSISTANT)

    assert await served.reads(served.others) == [403] * 3
    assert (
        await served.reads(
            served.others,
            asker=asker,
            chat=chat.conversation,
        )
        == [200] * 3
    )


async def test_it_reads_for_an_asker_no_more_than_they_read_themselves(
    served: _Served,
) -> None:
    """Their own session in an audience they lack is no more theirs to read through it."""
    chat = await served.chat(starter=_OPEN_WRITER)
    served.act_as(_OPEN_WRITER)
    themselves = await served.reads(served.wes_own)
    served.act_as(_ASSISTANT)

    assert themselves == [403] * 3
    assert (
        await served.reads(
            served.wes_own,
            asker=_OPEN_WRITER,
            chat=chat.conversation,
        )
        == [403] * 3
    )


@pytest.mark.parametrize("asker", [_GHOST, _DISABLED, "", "  "])
async def test_naming_an_asker_no_active_user_holds_reads_nothing(
    served: _Served,
    asker: str,
) -> None:
    """Not even what the assistant reads as itself: the read is the asker's alone."""
    chat = await served.chat(starter=_STAFF)
    served.act_as(_ASSISTANT)

    assert await served.reads(served.public) == [200] * 3
    for of in (served.public, served.others):
        assert await served.reads(of, asker=asker, chat=chat.conversation) == [403] * 3


async def test_naming_an_asker_reads_nothing_for_another_caller(
    served: _Served,
) -> None:
    chat = await served.chat(starter=_STAFF)
    served.act_as(_OPEN_WRITER)

    assert (
        await served.reads(
            served.others,
            asker=_STAFF,
            chat=chat.conversation,
        )
        == [403] * 3
    )


async def test_a_read_for_an_admin_asker_keeps_their_human_access(
    served: _Served,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin's own private chat reaches no one beyond that authorized reader."""
    patch_state(monkeypatch, "config", replace(_CONFIG, chat_orgs="individual"))
    chat = await served.chat(starter=_OPEN_ADMIN, audience="private")
    served.act_as(_OPEN_ADMIN, role="admin")
    themselves = await served.reads(served.public)
    served.act_as(_ASSISTANT)

    read = await served.reads(served.public, asker=_OPEN_ADMIN, chat=chat.conversation)

    assert (themselves, read) == ([200] * 3, [200] * 3)


async def test_an_open_read_leaves_the_chat_open(served: _Served) -> None:
    chat = await served.chat(starter=_OPEN_WRITER)
    served.act_as(_ASSISTANT)

    read = await served.reads(served.public, asker=_STAFF, chat=chat.conversation)

    assert read == [200] * 3
    assert await served.chat_audiences(chat) == ["open"]
    assert await served.moves(chat) == []


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
