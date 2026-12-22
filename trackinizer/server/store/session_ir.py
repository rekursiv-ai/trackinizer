""":class:`_SessionIRMixin` -- storing captured sessions as IR records.

The storage seam for the session IR: append records, upsert the per-file
manifest, and read either back. Ciphertext is split from the record on write
and spliced back on read, so ``DELETE FROM session_ciphertext`` drops the
encrypted half of a session without touching what search indexes.

Records are keyed ``(session_id, part, idx)`` where ``idx`` is DERIVED from
the record's position in its file's normalized stream. That is what makes
re-ingest idempotent: a claude compaction rewrites the session file, so the
runner re-feeds lines it already sent, and a derived key lands each record
back where it already was instead of appending a second copy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, cast
from uuid import UUID

import json

from treekle import (
    MutablePlainTree,
    PlainTree,
    from_plain,
    immutable,
    json_loads,
    mutable,
)

from trackinizer.sagent.journal.types import (
    AgentMessage,
    AssistantMessage,
    ToolMessage,
    UserMessage,
    stored_names,
)
from trackinizer.server.auth import PROCESS_KEY_SESSION_SQL, PROCESS_KEY_SQL
from trackinizer.server.notify import notify_after_commit, tx
from trackinizer.server.store.cascade import _CascadeAuditMixin
from trackinizer.server.store.session_bodies import decode_body, spliced_payload
from trackinizer.server.values import vetted_sql
from trackinizer.types.errors import ConflictError, NotFoundError
from trackinizer.types.session_records import SessionRecordRow, sql_kinds
from trackinizer.wire.wire_session_relay import STALE_PART


if TYPE_CHECKING:
    from collections.abc import Sequence

    import asyncpg

    from trackinizer.lib.postgres import Conn
    from trackinizer.wire.wire_session_ir import HistoryOf
else:
    from wrapt import lazy_import

    asyncpg = lazy_import("asyncpg")


__all__ = [
    "AppendedPart",
    "PartFile",
    "PartPrefix",
    "RecentSessionTurn",
    "SessionHistory",
    "SessionManifest",
    "SlashCommandRow",
    "StalePartError",
    "_SessionIRMixin",
]


# A history page walks each part back from its bound, or from the cursor in the
# cursor's part ($2, $3; NULL for the newest page), by the part's key, and stops once
# it holds the page: ordering the whole session's matches instead read every record of
# a 28,000-record chat for 30 of them. Part -1, turns backfilled from the retired event
# log, is no part a chat holds.
# Audience: gated -- fragments of read_session_history's reads, for a caller that
# called require_session_access first.
_ANCHORS_IN: Final = (
    " FROM session_manifests AS m CROSS JOIN LATERAL (SELECT r.part, r.idx"
)
_ANCHORS_BOUND: Final = (
    " WHERE r.session_id = m.session_id AND r.part = m.part AND r.idx < CASE "
    "WHEN m.part = $2::int THEN least(m.records, $3::int) ELSE m.records END"
)
_ANCHORS_OUT: Final = (
    " ORDER BY r.idx DESC LIMIT $4) AS x WHERE m.session_id = $1 AND m.part >= 0 "
    "AND m.part <= coalesce($2::int, m.part) ORDER BY x.part DESC, x.idx DESC LIMIT $4)"
)
_HISTORY_ROWS: Final = (
    "SELECT r.session_id, r.part, r.idx, r.kind, r.context_id, r.timestamp, r.model, "
    "r.payload, r.text, NULL::bytea AS bytes, NULL::bytea AS body_payload, "
    "NULL::bytea AS body_text, k.anchor FROM "
)
# Audience: gated -- a fragment of read_session_history's reads, as above.
_HISTORY_KEYED: Final = (
    " AS k JOIN session_records AS r ON r.session_id = $1 AND r.part = k.part "
    "AND r.idx = k.idx ORDER BY r.part, r.idx"
)

# The kinds a stub is stored under: a call's record that holds no result is stored as
# ``ToolMessage`` (``record_kind``), and rows from before its rename keep ``ToolResult``.
_STUBS: Final = ", ".join(f"'{kind}'" for kind in stored_names(ToolMessage.__name__))

# Audience: gated -- read_session_history's, for a caller that called
# require_session_access first.
_LINES: Final = vetted_sql(
    "WITH anchors AS (SELECT x.part, x.idx",
    _ANCHORS_IN,
    " FROM session_records AS r",
    _ANCHORS_BOUND,
    " AND r.kind IN (",
    sql_kinds(UserMessage, AgentMessage, AssistantMessage),
    ")",
    _ANCHORS_OUT,
    " ",
    _HISTORY_ROWS,
    "(SELECT part, idx, true AS anchor FROM anchors)",
    _HISTORY_KEYED,
)

# A task is a call a ``pending`` stub answered, its call the newest of its id before
# the stub, anchored at its first stub: a call that woke wrote one at each wake. A
# stub answering a wait (``BackgroundTask``) is no task. From the stub the walk steps
# to the next record of its task -- an answer under its id or a wait's, or a wait for
# it, a ``foreground`` of its id; an older journal's delivery under ``<id>:detached``
# is one, a call its runtime made -- until an answer that says a state other than
# ``pending``, and is no ``BackgroundTaskResult``, ends it. Each step reads
# up to the next such record, so a task costs the records from its stub to its end.
# ``chatBackground.ts`` ends a task under a wait's id alone; this reads its own-id
# answer too, which ends a call today's runtime ran apart from its turn.
# Audience: gated -- read_session_history's, for a caller that called
# require_session_access first.
_TASKS: Final = vetted_sql(
    "WITH RECURSIVE anchors AS (SELECT x.part, x.idx, x.job, x.call_idx, m.records",
    _ANCHORS_IN,
    ", r.payload->>'call_id' AS job, c.idx AS call_idx FROM session_records AS r "
    "CROSS JOIN LATERAL (SELECT c.idx, c.payload->>'name' AS name "
    "FROM session_records AS c WHERE c.session_id = r.session_id AND c.part = r.part "
    "AND c.idx < r.idx AND c.kind = 'ToolCall' "
    "AND c.payload->>'call_id' = r.payload->>'call_id' "
    "ORDER BY c.idx DESC LIMIT 1) AS c",
    _ANCHORS_BOUND,
    " AND r.kind IN (",
    _STUBS,
    ") AND r.payload->>'state' = 'pending' AND c.name <> 'BackgroundTask' "
    "AND NOT EXISTS (SELECT 1 FROM session_records AS e "
    "WHERE e.session_id = r.session_id AND e.part = r.part "
    "AND e.idx > c.idx AND e.idx < r.idx AND e.kind IN (",
    _STUBS,
    ") AND e.payload->>'call_id' = r.payload->>'call_id' "
    "AND e.payload->>'state' = 'pending')",
    _ANCHORS_OUT,
    ", walk AS (SELECT part, idx AS at, job, records, "
    "ARRAY[job] AS ids, false AS ended FROM anchors "
    "UNION ALL SELECT w.part, n.idx, w.job, w.records, w.ids || n.wait, n.ended "
    "FROM walk AS w CROSS JOIN LATERAL (SELECT r.idx, CASE WHEN r.kind = 'ToolCall' "
    "THEN ARRAY[r.payload->>'call_id'] ELSE ARRAY[]::text[] END AS wait, "
    "r.kind <> 'ToolCall' "
    "AND coalesce(r.payload->>'state', 'pending') <> 'pending' "
    "AND r.payload->'result'->>'py/object' IS DISTINCT FROM 'BackgroundTaskResult' "
    "AS ended FROM session_records AS r WHERE r.session_id = $1 AND r.part = w.part "
    "AND r.idx > w.at AND r.idx < w.records AND CASE WHEN r.kind = 'ToolCall' "
    "THEN r.payload->>'name' = 'BackgroundTask' "
    "AND r.payload->'arguments'->>'operation' = 'foreground' "
    "AND r.payload->'arguments'->>'id' = w.job "
    "ELSE r.payload->>'call_id' = ANY(w.ids) END "
    "ORDER BY r.idx LIMIT 1) AS n WHERE NOT w.ended), "
    "keys AS (SELECT part, idx, true AS anchor FROM anchors "
    "UNION ALL SELECT part, call_idx, false FROM anchors "
    "UNION ALL SELECT part, at, false FROM walk) ",
    _HISTORY_ROWS,
    "(SELECT part, idx, bool_or(anchor) AS anchor FROM keys GROUP BY part, idx)",
    _HISTORY_KEYED,
)

_HISTORY_OF: Final[Mapping[HistoryOf, str]] = MappingProxyType(
    {"lines": _LINES, "tasks": _TASKS},
)


# Audience: gated -- _upsert_manifest's, whose callers' caller called
# require_session_access first; it answers whether, and no record.
_LATER_OPENED: Final = vetted_sql(
    "WITH minted AS (SELECT credential.id, credential.created_at, ",
    PROCESS_KEY_SESSION_SQL,
    " AS session FROM api_keys AS credential WHERE ",
    PROCESS_KEY_SQL,
    " AND credential.id IN ($2, (SELECT m.opened_by_api_key_id "
    "FROM session_manifests AS m WHERE m.session_id = $1 "
    "ORDER BY m.part DESC LIMIT 1))) "
    "SELECT 1 FROM minted AS mine JOIN minted AS newest "
    "ON newest.session = mine.session AND newest.created_at > mine.created_at "
    "WHERE mine.id = $2",
)
"""A row when a process started after key ``$2``'s, for the same session, opened the
newest part of ``$1``: that session, or one its agents write."""


class StalePartError(ConflictError):
    """A write to a ``sagent`` journal's part the session has a newer part than."""

    code = STALE_PART


@dataclass(frozen=True, slots=True, kw_only=True)
class PartFile:
    """The file a write's records come from, as its client names it."""

    name: str
    """The file's basename, which the server resolves a part from."""

    metadata: Mapping[str, PlainTree]
    """The encoding in force for the prefix read so far."""

    ir_id: UUID
    format: str
    """The ``convert`` adapter that reads it, or ``""``."""

    records: int
    """How many records the part holds now."""


@dataclass(frozen=True, slots=True, kw_only=True)
class AppendedPart:
    """What one append stored."""

    part: int | None
    """The part its file resolved to; ``None`` for a write that named no file."""

    written: tuple[int, ...]
    """The ``idx`` of each record it inserted, which a read returns."""

    skipped: int
    """Records an existing key already covered."""


@dataclass(frozen=True, slots=True, kw_only=True)
class PartPrefix:
    """The first records of one part of a session, which a copy of them takes."""

    part: int
    """The part's number in the session it is copied from."""

    records: int
    """How many of its first records are copied: those with ``idx`` below it."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RecentSessionTurn:
    """One visible conversation turn in its original part and position."""

    part: int
    idx: int
    kind: str
    content: str


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionHistory:
    """One page of a session's lines or tasks (``read_session_history``)."""

    rows: tuple[SessionRecordRow, ...]
    """The page's records, in ``(part, idx)`` order."""

    before: tuple[int, int] | None
    """The ``(part, idx)`` the page before this one ends before: its oldest line or
    task's stub; ``None`` when this page holds the oldest."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SlashCommandRow:
    """One ``session_slash_commands`` row: a command the human typed.

    Not a record: it is PTY-observed and absent from the session log, so it
    cannot be re-derived and holds no ``idx``. ``seq`` is server-assigned,
    which is why it is absent here -- the writer never names one.
    """

    timestamp: datetime
    """The submit-time clock the keystroke detector stamped."""

    command: str
    """The verb without its leading slash."""

    args: str = ""
    """Everything after the verb."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionManifest:
    """One ``session_manifests`` row: what a part's file was and declared."""

    part: int
    """Which file, assigned server-side by basename."""

    name: str
    """The file's basename. Not its path -- that differs across hosts, and
    the same session resumed elsewhere must resolve to the same part."""

    metadata: Mapping[str, PlainTree]
    """How the file spells its bytes, as its reader stated it for this part.

    The ``SessionContext.encoding`` in force: ``newline_terminated`` plus, for
    claude, the bitmap of lines that escaped their Unicode. A rewrite
    needs it verbatim, and nothing else in the IR carries it -- every record
    still matches without it while the bytes differ.
    """

    ir_id: UUID
    """The id the capturing client minted for this file."""

    format: str
    """The ``convert`` adapter that reads this file, or ``""`` for a capture
    with no native format -- which is what makes a part searchable but never
    resumable."""

    records: int
    """Live prefix bound: readers take ``idx < records``, so a file that shrank
    leaves its tail rows inert rather than deleted."""

    opened_by_api_key_id: UUID | None = None
    """The key whose first write opened this part, which alone writes a science
    chat's part; ``None`` for a part opened before parts named their key, or
    without auth."""


class _SessionIRMixin(_CascadeAuditMixin):
    """Append and read session IR records, manifests, and ciphertext.

    Built on the cascade mixin for ``_buffer_notification``: a stored record
    wakes the same ``/api/web/subscribe`` fanout every other session mutation
    does, so a live viewer follows a capture as it lands. The wake names the
    session's audience, so a viewer who does not read it is not woken.
    """

    # Audience: gated -- audience_audit_test requires every server caller to call
    # require_session_access first.
    async def append_session_records(
        self,
        session_id: UUID,
        rows: Sequence[SessionRecordRow],
    ) -> tuple[int, int]:
        """Store records of parts already resolved; return ``(written, skipped)``.

        :meth:`append_session_part` with no file named: each row keeps its own part.

        Args:
          session_id: The owning AgentSession.
          rows: Records to store, each carrying its part and derived ``idx``.

        Returns:
          written: Rows this call inserted.
          skipped: Rows an existing key already covered.

        """
        appended = await self.append_session_part(session_id, file=None, rows=rows)
        return (len(appended.written), appended.skipped)

    # Audience: gated -- audience_audit_test requires every server caller to call
    # require_session_access first.
    async def append_session_part(
        self,
        session_id: UUID,
        *,
        file: PartFile | None,
        rows: Sequence[SessionRecordRow],
        api_key_id: UUID | None = None,
    ) -> AppendedPart:
        """Store one file's manifest and its records, in one transaction.

        The manifest goes first, under the session's row lock: it assigns the part
        the records are keyed by, and it bounds every reader (``idx < records``). As
        one transaction, a crash leaves neither half, so a part's ``records`` never
        runs ahead of its rows.

        A record whose key is already stored is skipped (``DO NOTHING``): a stored
        record is final, and a writer that sends one again sends the same record.

        Ciphertext rides in ``rows`` but lands in ``session_ciphertext``, under
        each record's own key. Both writes share one transaction, so a record
        can never be readable while its ciphertext is missing.

        Every NUL this writes, in a column or inside a payload, is stored as
        U+FFFD: Postgres text cannot hold one (see :func:`_nul_free`).

        Args:
          session_id: The owning AgentSession.
          file: The file the records come from, whose part this resolves; ``None``
            for rows that each name their part.
          rows: Records to store, each carrying its derived ``idx``; with a
            ``file``, their part is the one it resolves to.
          api_key_id: The key writing this batch, kept as the opener of a new part.

        Returns:
          appended: The part, the ``idx`` of each record written, and how many an
            existing key already covered.

        Raises:
          NotFoundError: The session does not exist (or was purged mid-write).
          ConflictError: The id is not an ``AgentSession``, or the session has
            already ended.
          StalePartError: ``file`` is a ``sagent`` journal's part the session has a
            newer part than, or a new one's after a later process opened the newest.

        """
        if file is None and not rows:
            return AppendedPart(part=None, written=(), skipped=0)
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            # Kind and liveness under the row lock, so a concurrent ``end``
            # cannot slip between the check and the insert. Capture attaches
            # only to a LIVE AgentSession: ``resolve_live_sessions`` reads
            # ``ended`` to decide a session is gone, so a record accepted
            # afterwards lands in a transcript nothing watches while the two
            # halves disagree about whether the session is running.
            #
            # Safe against the sink's own teardown: ``TrackinizerSink.close``
            # flushes BEFORE ``session_end`` (its ``try`` / ``finally``), so
            # the last batch is always written while the session is still
            # live.
            session = await conn.fetchrow(
                "SELECT kind, agentsession_ended, agentsession_audience FROM inquiries "
                "WHERE id = $1 FOR UPDATE",
                session_id,
            )
            if session is None:
                raise NotFoundError(f"session {session_id} not found")
            if session["kind"] != "AgentSession":
                raise ConflictError(
                    f"inquiry {session_id} is not an AgentSession "
                    f"(kind={session['kind']!r}); records may only attach to a session",
                )
            if session["agentsession_ended"] is not None:
                raise ConflictError(
                    f"session {session_id} has ended; cannot append records",
                )
            part = (
                None
                if file is None
                else await self._upsert_manifest(
                    conn,
                    session_id,
                    file=file,
                    api_key_id=api_key_id,
                )
            )
            if part is not None:
                rows = [replace(row, part=part) for row in rows]
            try:
                inserted = (
                    await conn.fetch(
                        "INSERT INTO session_records (session_id, part, idx, "
                        "kind, context_id, timestamp, model, payload, text) "
                        "SELECT * FROM unnest($1::uuid[], $2::int[], $3::int[], "
                        "$4::text[], $5::int[], $6::timestamptz[], $7::text[], "
                        "$8::json[], $9::text[]) "
                        "ON CONFLICT (session_id, part, idx) DO NOTHING "
                        "RETURNING idx",
                        [row.session_id for row in rows],
                        [row.part for row in rows],
                        [row.idx for row in rows],
                        [_nul_free(row.kind) for row in rows],
                        [row.context_id for row in rows],
                        [row.timestamp for row in rows],
                        [
                            None if row.model is None else _nul_free(row.model)
                            for row in rows
                        ],
                        [_encoded_payload(row.payload) for row in rows],
                        [_nul_free(row.text) for row in rows],
                    )
                    if rows
                    else []
                )
            except asyncpg.ForeignKeyViolationError as exc:
                # Purged in the window between the caller's check and this
                # insert: gone is a 404, not a constraint name leaked as a 409.
                raise NotFoundError(f"session {session_id} not found") from exc
            # Claude writes standard base64 and codex base64url, so one decode/encode
            # pair cannot round-trip both: the base64 ASCII is stored verbatim.
            encrypted = [
                (row, row.ciphertext.encode())
                for row in rows
                if row.ciphertext is not None
            ]
            if encrypted:
                await conn.execute(
                    "INSERT INTO session_ciphertext (session_id, part, idx, bytes) "
                    "SELECT * FROM unnest($1::uuid[], $2::int[], $3::int[], "
                    "$4::bytea[]) "
                    "ON CONFLICT (session_id, part, idx) "
                    "DO UPDATE SET bytes = EXCLUDED.bytes",
                    [row.session_id for row, _ in encrypted],
                    [row.part for row, _ in encrypted],
                    [row.idx for row, _ in encrypted],
                    [sealed for _, sealed in encrypted],
                )
            if inserted:
                # The ping names the session's audience, which a live stream holds
                # back from a viewer who does not read it: the session's own row is
                # open, but when it receives a record is part of its transcript.
                audience = session["agentsession_audience"]
                assert isinstance(audience, str)
                self._buffer_notification(session_id, audience=audience)
        # Keys alone, not the records rebuilt as a read returns them: a caller that
        # shows them to a viewer reads them back, and an upload has none.
        written = tuple(from_plain(row["idx"], int) for row in inserted)
        return AppendedPart(
            part=part,
            written=written,
            skipped=len(rows) - len(written),
        )

    # Audience: internal -- no route calls it; audience_audit_test requires a server
    # caller to call require_session_access first.
    async def read_session_slash_commands(
        self,
        session_id: UUID,
    ) -> list[SlashCommandRow]:
        """Every command typed into one session, in ``seq`` order.

        Args:
          session_id: UUID of the session to retrieve commands for.

        Returns:
          result: List of commands with timestamp, command text, and args; ordered by seq.

        """
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                "SELECT timestamp, command, args FROM session_slash_commands "
                "WHERE session_id = $1 ORDER BY seq",
                session_id,
            )
        result: list[SlashCommandRow] = []
        for row in rows:
            timestamp = row["timestamp"]
            assert isinstance(timestamp, datetime)
            command = row["command"]
            assert isinstance(command, str)
            args = row["args"]
            assert isinstance(args, str)
            result.append(
                SlashCommandRow(timestamp=timestamp, command=command, args=args),
            )
        return result

    # Audience: gated -- audience_audit_test requires every server caller to call
    # require_session_access first.
    async def read_session_records(
        self,
        session_id: UUID,
        *,
        part: int,
        after_idx: int = -1,
        limit: int = 500,
        plaintext_only: bool = False,
    ) -> list[SessionRecordRow]:
        """Read one part's records in ``idx`` order, ciphertext spliced back.

        Rows are returned as stored. A legacy tool-call row still holds a retired
        record class's payload; the route that answers a client converts it with
        ``served_payload``.

        ``plaintext_only`` skips the ciphertext join, which is what a search
        or feed reader wants: those never replay a file, and the bytes are the
        largest thing on the row.

        Bounded by the manifest's ``records``, the part's LIVE PREFIX. A
        compaction rewrote a file shorter, and nothing deletes the rows beyond
        its new length. Reading past the bound therefore
        returns the new prefix followed by the previous file's suffix: a
        transcript that never existed, which ``resume`` would hand back to the
        CLI as conversation.

        A part with NO manifest reads as empty rather than unbounded. The
        manifest is upserted before its records, so rows without one are a
        torn write; serving them would expose the half-written state that
        ordering exists to prevent.

        Args:
          session_id: The owning AgentSession.
          part: Which file to read; parts are stored separately and never
            fused at write time.
          after_idx: Exclusive lower bound, for paging.
          limit: Maximum rows to return.
          plaintext_only: Skip the ciphertext splice.

        Returns:
          rows: The part's live records, ordered by ``idx``.

        """
        bytes_column = (
            "NULL::bytea AS bytes, NULL::bytea AS body_payload, "
            "NULL::bytea AS body_text"
            if plaintext_only
            else "(SELECT c.bytes FROM session_ciphertext c "
            "WHERE c.session_id = r.session_id AND c.part = r.part "
            "AND c.idx = r.idx) AS bytes, "
            # The body sidecar splices exactly as the ciphertext does: a
            # replay reader re-inflates the offloaded payload/text, while
            # ``plaintext_only`` (search, feed) serves the hot head and never
            # decompresses (``store/session_bodies.py``).
            "(SELECT b.payload_zst FROM session_bodies b "
            "WHERE b.session_id = r.session_id AND b.part = r.part "
            "AND b.idx = r.idx) AS body_payload, "
            "(SELECT b.text_zst FROM session_bodies b "
            "WHERE b.session_id = r.session_id AND b.part = r.part "
            "AND b.idx = r.idx) AS body_text"
        )
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                vetted_sql(
                    "SELECT r.session_id, r.part, r.idx, r.kind, r.context_id, "
                    "r.timestamp, r.model, r.payload, r.text, ",
                    bytes_column,
                    # JOIN, not a subquery with a fallback: a part whose
                    # manifest is missing has no bound, and the join dropping
                    # it is the "reads as empty" rule rather than a branch.
                    " FROM session_records r "
                    "JOIN session_manifests m "
                    "  ON m.session_id = r.session_id AND m.part = r.part "
                    "WHERE r.session_id = $1 AND r.part = $2 "
                    "AND r.idx > $3 AND r.idx < m.records "
                    "ORDER BY r.idx LIMIT $4",
                ),
                session_id,
                part,
                after_idx,
                limit,
            )
        return [_stored_row(row, plaintext_only=plaintext_only) for row in rows]

    # Audience: gated -- audience_audit_test requires every server caller to call
    # require_session_access first.
    async def read_session_history(
        self,
        session_id: UUID,
        *,
        of: HistoryOf,
        before: tuple[int, int] | None = None,
        limit: int,
    ) -> SessionHistory:
        """Read one page of a session's lines or tasks across its parts, newest first.

        A page is the newest ``limit`` of them before ``before``, each part walked
        back from its bound by its key, so a page reads about as many records as it
        holds rather than the whole session. The rows are served as a
        ``plaintext_only`` read serves them.

        Args:
          session_id: The owning AgentSession.
          of: What the page holds. ``lines``: each ``UserMessage``,
            ``AgentMessage`` and ``AssistantMessage``. ``tasks``: each call a
            ``pending`` stub answered but a wait (a ``BackgroundTask`` call), with
            its call, its stub, each wait for it and the answers to those waits, up
            to and including the record that ended it: its own non-pending answer,
            under its id or ``<id>:detached``, or a wait's answer that is not a
            ``BackgroundTaskResult``.
          before: The ``(part, idx)`` the page ends before, as the newer page's
            ``before`` names it; ``None`` for the newest page.
          limit: How many lines or tasks the page holds.

        Returns:
          history: The page's records in ``(part, idx)`` order, and where the page
            before it ends.

        """
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                _HISTORY_OF[of],
                session_id,
                *(before or (None, None)),
                limit,
            )
        anchors = [
            (from_plain(row["part"], int), from_plain(row["idx"], int))
            for row in rows
            if row["anchor"]
        ]
        return SessionHistory(
            rows=tuple(_stored_row(row, plaintext_only=True) for row in rows),
            before=min(anchors) if len(anchors) == limit else None,
        )

    # Audience: gated -- audience_audit_test requires every server caller to call
    # require_session_access first.
    async def read_recent_session_turns(
        self,
        session_id: UUID,
        *,
        limit: int = 20,
    ) -> list[RecentSessionTurn]:
        """Read the newest live user and assistant messages across all parts.

        Filters in SQL before limiting, so tool-heavy transcripts do not hide
        older conversational turns or require many browser round trips.

        Args:
          session_id: AgentSession whose live parts are read.
          limit: Maximum visible messages to return.

        Returns:
          turns: Newest user and assistant messages in display order.

        """
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                "SELECT r.part, r.idx, r.kind, r.payload->>'content' AS content "
                "FROM session_records r JOIN session_manifests m "
                "ON m.session_id = r.session_id AND m.part = r.part "
                "WHERE r.session_id = $1 AND r.idx < m.records "
                "AND r.kind IN ('UserMessage', 'AssistantMessage') "
                "AND r.payload->>'content' <> '' "
                "ORDER BY r.part DESC, r.idx DESC LIMIT $2",
                session_id,
                limit,
            )
        result: list[RecentSessionTurn] = []
        for row in reversed(rows):
            part = row["part"]
            idx = row["idx"]
            kind = row["kind"]
            content = row["content"]
            assert isinstance(part, int)
            assert isinstance(idx, int)
            assert isinstance(kind, str)
            assert isinstance(content, str)
            result.append(
                RecentSessionTurn(part=part, idx=idx, kind=kind, content=content),
            )
        return result

    # Audience: gated -- audience_audit_test requires every server caller to call
    # require_session_access first.
    async def upsert_session_manifest(
        self,
        session_id: UUID,
        *,
        name: str,
        metadata: Mapping[str, PlainTree],
        ir_id: UUID,
        format: str,
        records: int,
        api_key_id: UUID | None = None,
    ) -> int:
        """Record what one part's file is; return its server-assigned ``part``.

        The manifest alone, in a transaction of its own, under the session's row lock
        (:meth:`_upsert_manifest`); :meth:`append_session_part` writes it with its
        records.

        Args:
          session_id: The owning AgentSession.
          name: The file's basename.
          metadata: The encoding in force for the prefix read so far.
          ir_id: The id the capturing client minted for this file.
          format: The ``convert`` adapter that reads it, or ``""``.
          records: How many records the part currently holds.
          api_key_id: The key writing this batch, kept as the opener of a new part.

        Returns:
          part: The part number this file resolved to.

        Raises:
          NotFoundError: The session does not exist.
          StalePartError: A ``sagent`` journal's part the session has a newer one than.

        """
        async with self.engine.acquire() as conn, tx(conn):
            session = await conn.fetchval(
                "SELECT id FROM inquiries WHERE id = $1 FOR UPDATE",
                session_id,
            )
            if session is None:
                raise NotFoundError(f"session {session_id} not found")
            return await self._upsert_manifest(
                conn,
                session_id,
                file=PartFile(
                    name=name,
                    metadata=metadata,
                    ir_id=ir_id,
                    format=format,
                    records=records,
                ),
                api_key_id=api_key_id,
            )

    # Audience: gated -- its callers hold the session's row lock, for a caller that
    # called require_session_access first.
    #
    # The client names the FILE and the server resolves the part, so a restarted or
    # resumed client cannot invent a conflicting number. The caller's lock on the
    # session's row serializes allocation before any filename or next-part read:
    # competing files then receive distinct parts, and a resumed file keeps its own.
    # Re-upserted per batch rather than written once: ``metadata`` is only correct for
    # the prefix consumed -- claude's ascii-escaping majority is not decided until the
    # stream ends -- and ``records`` grows with the file. The key of the first write is
    # kept as the part's opener; a later batch never changes it.
    @classmethod
    async def _upsert_manifest(
        cls,
        conn: Conn,
        session_id: UUID,
        *,
        file: PartFile,
        api_key_id: UUID | None,
    ) -> int:
        """Record what one part's file is, on the caller's locked transaction."""
        found: object = await conn.fetchval(
            "SELECT part FROM session_manifests WHERE session_id = $1 AND name = $2",
            session_id,
            file.name,
        )
        if found is not None:
            assert isinstance(found, int)
            part = found
            # A sagent journal is continued in one part at a time: one another host
            # has since continued in a newer part is stale, and two writers of one
            # session would otherwise interleave its turns.
            if file.format == "sagent":
                newest: object = await conn.fetchval(
                    "SELECT max(part) FROM session_manifests WHERE session_id = $1",
                    session_id,
                )
                assert isinstance(newest, int)
                if part < newest:
                    raise StalePartError(
                        f"part {part} of session {session_id} is not its newest, "
                        f"{newest}: another process continued the session",
                    )
        else:
            # A process stopped as it restored the session may still save, and one
            # started in its place may have opened its part by then: a newer one
            # would make that stale, and end it. One stopped with nothing newer
            # stored, its last records are kept. Keys tell which started later: each
            # start mints its own, and the rows outlast a server restart.
            if (
                file.format == "sagent"
                and await conn.fetchval(_LATER_OPENED, session_id, api_key_id)
                is not None
            ):
                raise StalePartError(
                    f"{file.name} opens no part of session {session_id}: a later "
                    "process continued it",
                )
            next_part: object = await conn.fetchval(
                "SELECT coalesce(max(part) + 1, 0) FROM session_manifests "
                "WHERE session_id = $1",
                session_id,
            )
            assert isinstance(next_part, int)
            part = next_part
        # No foreign-key handler: the caller holds the session row ``FOR UPDATE``, so
        # it cannot be purged before this insert, the table's one foreign key.
        await conn.execute(
            "INSERT INTO session_manifests (session_id, part, name, "
            "metadata, ir_id, format, records, opened_by_api_key_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) "
            "ON CONFLICT (session_id, name) DO UPDATE SET "
            "metadata = EXCLUDED.metadata, ir_id = EXCLUDED.ir_id, "
            "format = EXCLUDED.format, records = EXCLUDED.records",
            session_id,
            part,
            file.name,
            # Serialized here, not handed over as a mapping: the column is ``json``
            # to keep the provider's key order (see the schema), and the driver's
            # own codec would round-trip it through a dict.
            _encoded_payload(file.metadata),
            file.ir_id,
            file.format,
            file.records,
            api_key_id,
        )
        return part

    # Audience: gated -- audience_audit_test requires every server caller to call
    # require_session_access first.
    async def read_session_manifests(self, session_id: UUID) -> list[SessionManifest]:
        """Every part of one session, in ``part`` order.

        Args:
          session_id: UUID of the session to retrieve manifests for.

        Returns:
          result: List of manifests with part, name, format, record count; ordered by part.

        """
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                "SELECT part, name, metadata, ir_id, format, records, "
                "opened_by_api_key_id FROM session_manifests WHERE session_id = $1 "
                "ORDER BY part",
                session_id,
            )
        return [_manifest(row) for row in rows]

    # Audience: gated -- the append route calls require_session_access first, and the
    # answer it reads is whose part a file is, before it writes one.
    async def read_session_manifest(
        self,
        session_id: UUID,
        *,
        name: str,
    ) -> SessionManifest | None:
        """Read the part one file resolved to, if it has one yet.

        Args:
          session_id: The owning AgentSession.
          name: The file's basename.

        Returns:
          manifest: That part's manifest; ``None`` for a file the session holds no
            part for.

        """
        async with self.engine.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT part, name, metadata, ir_id, format, records, "
                "opened_by_api_key_id FROM session_manifests "
                "WHERE session_id = $1 AND name = $2",
                session_id,
                name,
            )
        return None if row is None else _manifest(row)

    # Audience: gated -- a fork's route checks that its forker reads the source before
    # this copies it, into a session the same transaction opened for the forker.
    #
    # On the caller's connection: the target was inserted in the caller's transaction,
    # so no other connection sees it yet, and a refused line rolls the copy back with it.
    @classmethod
    async def copy_session_parts(
        cls,
        conn: Conn,
        *,
        source: UUID,
        target: UUID,
        prefixes: Sequence[PartPrefix],
        api_key_id: UUID | None,
    ) -> None:
        """Copy the first records of some parts of a session into a new session.

        Each prefix becomes the target's next part, numbered from 0 in the order given,
        under the source part's file name, metadata, id and format, so a reader takes
        the copy as it took the original. Its records keep their positions, stamps,
        ``created``, payloads, ciphertext and offloaded bodies: a chat's delete rule
        (``science_chats._HEAD``) tells a copied line from one posted since by its
        ``created`` being before its session began. The embedding sweep embeds the
        copy as it does any new record. The target must hold no part yet: one it
        holds collides with the copy, and the caller's transaction fails.

        Args:
          conn: The caller's connection, inside its transaction.
          source: The session copied from.
          target: The session copied into.
          prefixes: The parts copied and how much of each, in the target's part order.
          api_key_id: The key each copied part is recorded as opened by.

        """
        # pragma: no mutate[case-insensitive] start -- Postgres folds these unquoted SQL keywords and names to lower case.
        copied = "unnest($3::int[], $4::int[], $5::int[]) AS copied(part, records, into_part)"
        arguments = (
            source,
            target,
            [prefix.part for prefix in prefixes],
            [prefix.records for prefix in prefixes],
            list(range(len(prefixes))),
        )
        await conn.execute(
            vetted_sql(
                "INSERT INTO session_manifests (session_id, part, name, metadata, ",
                "ir_id, format, records, opened_by_api_key_id) ",
                "SELECT $2, copied.into_part, m.name, m.metadata, m.ir_id, m.format, ",
                "copied.records, $6 FROM session_manifests AS m JOIN ",
                copied,
                " ON copied.part = m.part WHERE m.session_id = $1",
            ),
            *arguments,
            api_key_id,
        )
        await conn.execute(
            vetted_sql(
                "INSERT INTO session_records (session_id, part, idx, kind, context_id, ",
                "timestamp, created, model, payload, text) ",
                "SELECT $2, copied.into_part, r.idx, r.kind, r.context_id, ",
                "r.timestamp, r.created, r.model, r.payload, r.text ",
                "FROM session_records AS r JOIN ",
                copied,
                " ON copied.part = r.part WHERE r.session_id = $1 ",
                "AND r.idx < copied.records",
            ),
            *arguments,
        )
        await conn.execute(
            vetted_sql(
                "INSERT INTO session_ciphertext (session_id, part, idx, bytes) ",
                "SELECT $2, copied.into_part, c.idx, c.bytes ",
                "FROM session_ciphertext AS c JOIN ",
                copied,
                " ON copied.part = c.part WHERE c.session_id = $1 ",
                "AND c.idx < copied.records",
            ),
            *arguments,
        )
        await conn.execute(
            vetted_sql(
                "INSERT INTO session_bodies (session_id, part, idx, payload_zst, ",
                "text_zst) SELECT $2, copied.into_part, b.idx, b.payload_zst, ",
                "b.text_zst FROM session_bodies AS b JOIN ",
                copied,
                " ON copied.part = b.part WHERE b.session_id = $1 ",
                "AND b.idx < copied.records",
            ),
            *arguments,
        )
        # pragma: no mutate end


def _stored_row(row: asyncpg.Record, *, plaintext_only: bool) -> SessionRecordRow:
    """Build one record from a ``session_records`` row and its spliced columns."""
    session_id_value = row["session_id"]
    assert isinstance(session_id_value, UUID)
    part_value = row["part"]
    assert isinstance(part_value, int)
    idx_value = row["idx"]
    assert isinstance(idx_value, int)
    kind_value = row["kind"]
    assert isinstance(kind_value, str)
    context_id_value = row["context_id"]
    timestamp_value = row["timestamp"]
    model_value = row["model"]
    payload_value = row["payload"]
    assert isinstance(payload_value, str)
    text_value = row["text"]
    assert isinstance(text_value, str)
    bytes_value = row["bytes"]
    body_payload = row["body_payload"]
    body_text = row["body_text"]
    # pragma: no mutate[diagnostic-text] start -- Only a person reads these messages.
    if context_id_value is not None and not isinstance(context_id_value, int):
        raise ValueError(
            "Expected context_id_value is None or isinstance(context_id_value, int).",
        )
    if timestamp_value is not None and not isinstance(timestamp_value, datetime):
        raise ValueError(
            "Expected timestamp_value is None or isinstance(timestamp_value, datetime).",
        )
    if model_value is not None and not isinstance(model_value, str):
        raise ValueError(
            "Expected model_value is None or isinstance(model_value, str).",
        )
    if bytes_value is not None and not isinstance(bytes_value, bytes):
        raise ValueError(
            "Expected bytes_value is None or isinstance(bytes_value, bytes).",
        )
    if body_payload is not None and not isinstance(body_payload, bytes):
        raise ValueError(
            "Expected body_payload is None or isinstance(body_payload, bytes).",
        )
    if body_text is not None and not isinstance(body_text, bytes):
        raise ValueError("Expected body_text is None or isinstance(body_text, bytes).")
    # pragma: no mutate end
    # An offloaded body splices back over the stub on a replay read; a
    # ``plaintext_only`` read selected NULLs, so the head passes through untouched.
    if not plaintext_only:
        payload_value = spliced_payload(payload_value, body_payload)
        if body_text is not None:
            text_value = decode_body(body_text)
    return SessionRecordRow(
        session_id=session_id_value,
        part=part_value,
        idx=idx_value,
        kind=kind_value,
        context_id=context_id_value,
        timestamp=timestamp_value,
        model=model_value,
        payload=_decoded_payload(payload_value),
        text=text_value,
        ciphertext=(None if bytes_value is None else bytes_value.decode()),
    )


def _manifest(row: asyncpg.Record) -> SessionManifest:
    """Build one manifest from a ``session_manifests`` row."""
    metadata = row["metadata"]
    assert isinstance(metadata, str)
    return SessionManifest(
        part=from_plain(row["part"], int),
        name=from_plain(row["name"], str),
        metadata=_decoded_payload(metadata),
        ir_id=from_plain(row["ir_id"], UUID),
        format=from_plain(row["format"], str),
        records=from_plain(row["records"], int),
        opened_by_api_key_id=from_plain(
            row["opened_by_api_key_id"],
            UUID,
            default=None,
        ),
    )


# Serialized HERE rather than handed to asyncpg as a mapping: the column is ``json``
# (not ``jsonb``) precisely to keep the provider's key order, and the driver's own codec
# would round-trip it through a dict whose ordering is no longer the file's.
# ``separators`` drops the whitespace ``json.dumps`` adds by default -- the text is
# stored verbatim, so the padding would be too. A frozen mapping becomes a dict as the
# encoder reaches it, and a tuple is already a JSON array: thawing the whole payload
# first was a third of an append's time.
def _encoded_payload(payload: Mapping[str, PlainTree]) -> str:
    """One record's payload as NUL-free JSON text, key order intact."""
    encoded = json.dumps(payload, separators=(",", ":"), default=_json_object)
    # ``json.dumps`` writes every NUL as the escape ``\u0000``, so a payload whose
    # text lacks it holds none, and the common path skips the walk.
    if "\\u0000" not in encoded:
        return encoded
    return json.dumps(_nul_free_tree(mutable(payload)), separators=(",", ":"))


def _json_object(value: object) -> dict[str, object]:
    """Return a frozen mapping as the dict ``json.dumps`` writes; refuse anything else."""
    if isinstance(value, Mapping):
        return dict(cast("Mapping[str, object]", value))
    raise TypeError(f"{type(value).__name__} is not JSON")


# Postgres text cannot hold NUL, and ``->>`` cannot extract one escaped inside a
# ``json`` payload, which fails the feed for every reader of that record. A tool's
# output can carry one, and refusing it fails the whole batch, which the capturing
# client then re-sends forever. U+FFFD keeps the spot visible.
def _nul_free(text: str) -> str:
    """Return ``text`` with each NUL replaced by U+FFFD."""
    return text.replace("\x00", "\ufffd")


def _nul_free_tree(tree: MutablePlainTree) -> MutablePlainTree:
    """Return ``tree`` with each NUL in a key or string replaced by U+FFFD."""
    if isinstance(tree, str):
        return _nul_free(tree)
    if isinstance(tree, dict):
        return {_nul_free(key): _nul_free_tree(value) for key, value in tree.items()}
    if isinstance(tree, list):
        return [_nul_free_tree(item) for item in tree]
    return tree


# Parsed, never decoded: ``from_plain`` lets a codec tag decide even under ``object``,
# which turns a ``{"py/b64": ...}`` into bytes no JSON tree can hold. The tags stay
# the plain objects they are stored as, for the record decoder and the web client.
def _decoded_payload(raw: str) -> Mapping[str, PlainTree]:
    """Return the stored payload text back as frozen JSON, key order intact."""
    payload = json_loads(raw)
    if not isinstance(payload, dict):
        raise TypeError(f"stored payload is not a JSON object: {raw[:80]!r}")
    return immutable(payload)
