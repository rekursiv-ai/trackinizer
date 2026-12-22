"""What a session's records say of it: its goal, its first person's line, its last line.

The session list (``session_list.py``) names a person's own sessions by these, and a
chat's head (``science_chats.py``) carries the name, its goal and first line, to the
chat's other readers, so a chat goes by the same words wherever it shows. Nothing here
calls a model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import uuid

from pydantic import BaseModel
from treekle import from_plain

from trackinizer.sagent.journal.types import AgentMessage, AssistantMessage, UserMessage
from trackinizer.server.values import vetted_sql
from trackinizer.types.session_records import sql_kinds
from trackinizer.wire.wire_sessions import CONTEXT_TRAILER


if TYPE_CHECKING:
    from collections.abc import Sequence

    from asyncpg import Record

    from trackinizer.lib.postgres import Conn


__all__ = [
    "LINE_CHARS",
    "LastLine",
    "SessionLines",
    "SessionName",
    "session_lines",
    "session_names",
]


LINE_CHARS: Final = 200
"""The most characters of a first line, a last line or a goal a read carries."""


class LastLine(BaseModel):
    """The last line said in a session, a person's or the agent's, on one line."""

    author: str | None
    """The person who said it: the one Chat delivered it from, else the session's
    account, who typed it in its CLI; None for the agent's answer."""

    text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionName:
    """What names a session wherever it shows: its goal and its first person's line."""

    goal: str | None = None
    first_line: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionLines(SessionName):
    """What a session's records say of it: its name and the last line said in it."""

    last_line: LastLine | None = None


# A CLI writes user turns no person typed, the ones ``client/conversation.py`` calls
# its harness's; the first line and the last pass over them, and the last over a turn
# with no words, as an answer that only called tools.
_HARNESS: Final = (
    "'^\\s*(<|# AGENTS\\.md instructions|Caveat: The messages below were generated)'"
)

# Each lookup walks the session's parts in order and stops at the first that holds what
# it looks for, reading that part alone by its key and position. Ordering the whole
# session's records instead read every one of them that matched, which cost a list of
# 500 sessions seconds.
# Audience: gated -- a part of the reads below, of sessions the reader reads.
_FIRST: Final = vetted_sql(
    " LEFT JOIN LATERAL (SELECT found.* FROM session_manifests AS m "
    "CROSS JOIN LATERAL (SELECT r.payload->>'content' AS content, "
    "r.payload->'extra'->'$inbound'->>'room' AS room, "
    "r.payload->'extra'->'$inbound'->>'source' AS source "
    "FROM session_records AS r "
    "WHERE r.session_id = m.session_id AND r.part = m.part AND r.idx < m.records "
    "AND r.kind IN (",
    sql_kinds(UserMessage, AgentMessage),
    ") AND r.text ~ '\\S' AND r.text !~ ",
    _HARNESS,
    " ORDER BY r.idx LIMIT 1) AS found "
    "WHERE m.session_id = s.id ORDER BY m.part LIMIT 1) AS person ON TRUE",
)

# The goal is the condition claude's ``goal_status`` attachment names, or the objective
# codex's ``thread_goal_updated`` event names: the fields the agent runner normalises.
# Its kind test is ``idx_session_records_goals``'s predicate, word for word, so the
# planner reads that index.
# Audience: gated -- a part of the reads below, of sessions the reader reads.
_GOAL: Final = (
    " LEFT JOIN LATERAL (SELECT found.text FROM session_manifests AS m "
    "CROSS JOIN LATERAL (SELECT said.text FROM session_records AS r "
    "CROSS JOIN LATERAL (SELECT coalesce("
    "nullif(r.payload->'extra'->'attachment'->>'condition', ''), "
    "nullif(r.payload->'payload'->'goal'->>'objective', '')) AS text) AS said "
    "WHERE r.session_id = m.session_id AND r.part = m.part AND r.idx < m.records "
    "AND said.text IS NOT NULL "
    "AND ((r.kind = 'ContextState' AND r.payload ->> 'kind' = 'goal_status') "
    "OR (r.kind = 'UncategorizedRecord' "
    "AND r.payload ->> 'kind' = 'event_msg/thread_goal_updated')) "
    "ORDER BY r.idx DESC LIMIT 1) AS found "
    "WHERE m.session_id = s.id ORDER BY m.part DESC LIMIT 1) AS goal ON TRUE"
)

# Audience: gated -- a part of the reads below, of sessions the reader reads.
_LAST: Final = vetted_sql(
    " LEFT JOIN LATERAL (SELECT found.* FROM session_manifests AS m "
    "CROSS JOIN LATERAL (SELECT r.kind, r.payload->>'content' AS content, "
    "r.payload->>'sender' AS sender, "
    "r.payload->'extra'->'$inbound'->>'room' AS room, "
    "r.payload->'extra'->'$inbound'->>'source' AS source "
    "FROM session_records AS r "
    "WHERE r.session_id = m.session_id AND r.part = m.part AND r.idx < m.records "
    "AND r.kind IN (",
    sql_kinds(UserMessage, AgentMessage, AssistantMessage),
    ") AND r.text ~ '\\S' AND (r.kind = 'AssistantMessage' OR r.text !~ ",
    _HARNESS,
    ") ORDER BY r.idx DESC LIMIT 1) AS found "
    "WHERE m.session_id = s.id ORDER BY m.part DESC LIMIT 1) AS last ON TRUE",
)

# Audience: gated -- reads only the sessions its caller found the reader reads.
_NAMES: Final = vetted_sql(
    "SELECT s.id, person.content, person.room, person.source, goal.text AS goal ",
    "FROM unnest($1::uuid[]) AS s(id)",
    _FIRST,
    _GOAL,
)

# Audience: gated -- reads only the sessions its caller found the reader reads.
_LINES: Final = vetted_sql(
    "SELECT s.id, person.content, person.room, person.source, goal.text AS goal, "
    "last.kind AS last_kind, last.content AS last_content, last.sender AS last_sender, "
    "last.room AS last_room, last.source AS last_source ",
    "FROM unnest($1::uuid[]) AS s(id)",
    _FIRST,
    _GOAL,
    _LAST,
)


# Audience: gated -- reads only the sessions its caller found the reader reads.
async def session_names(
    conn: Conn,
    *,
    session_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, SessionName]:
    """Read each session's goal and the first line a person wrote in it.

    Args:
      conn: A database connection.
      session_ids: The sessions, each one the caller found the reader reads.

    Returns:
      names: What names each session, by its id; one per session.

    """
    rows = await conn.fetch(_NAMES, list(session_ids))
    return {from_plain(row["id"], uuid.UUID): _name(row) for row in rows}


# Audience: gated -- reads only the sessions its caller found the reader reads.
async def session_lines(
    conn: Conn,
    *,
    session_ids: Sequence[uuid.UUID],
    account: str,
) -> dict[uuid.UUID, SessionLines]:
    """Read each session's goal, the first line a person wrote in it, and its last.

    Args:
      conn: A database connection.
      session_ids: The sessions, each one the caller found the reader reads.
      account: The sessions' own account, who typed in their CLIs whatever no one
        delivered from Chat: the last line's author when no sender is named.

    Returns:
      lines: What each session's records say of it, by its id; one per session.

    """
    rows = await conn.fetch(_LINES, list(session_ids))
    lines: dict[uuid.UUID, SessionLines] = {}
    for row in rows:
        name = _name(row)
        lines[from_plain(row["id"], uuid.UUID)] = SessionLines(
            goal=name.goal,
            first_line=name.first_line,
            last_line=_last_line(row, account=account),
        )
    return lines


def _name(row: Record) -> SessionName:
    """Return the goal and the first line one session's row holds, each on one line."""
    return SessionName(
        goal=_line(from_plain(row["goal"], str, default="")),
        first_line=_line(_delivered(row, prefix="")),
    )


def _last_line(row: Record, *, account: str) -> LastLine | None:
    """Return the session's last line, on one line and cut short, and who said it."""
    kind = from_plain(row["last_kind"], str, default="")
    if not kind:
        return None
    if kind == "AssistantMessage":
        author = None
        said = from_plain(row["last_content"], str, default="")
    else:
        author = (
            from_plain(row["last_sender"], str, default="")
            or from_plain(row["last_source"], str, default="")
            or account
        )
        said = _delivered(row, prefix="last_")
    return LastLine(author=author, text=" ".join(said.split())[:LINE_CHARS])


# A line Chat delivered reads ``[room] sender: words``, then a trailer of context the
# agent verifies: what ``client/conversation.py::delivered_text`` takes off too.
# ``prefix`` names the line's columns: ``""`` for the first line's, ``last_`` for the
# last line's.
def _delivered(row: Record, *, prefix: str) -> str:
    """Return what a person wrote, unwrapped from how the agent runner delivered it."""
    room = from_plain(row[f"{prefix}room"], str, default="")
    source = from_plain(row[f"{prefix}source"], str, default="")
    return (
        from_plain(row[f"{prefix}content"], str, default="")
        .removeprefix(f"[{room}] " if room else "")
        .removeprefix(f"{source}: " if source else "")
        .split(CONTEXT_TRAILER, 1)[0]
    )


def _line(text: str) -> str | None:
    """Return the first line of ``text`` with words, cut short; None for none."""
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return first[:LINE_CHARS] or None
