""":class:`_SessionMixin` -- agent-session lifecycle and the event feed.

Owns session open/resume/end (:meth:`start_session`, :meth:`_resume_session`,
:meth:`end_session`), routing-name reservation, and the append/read seam for
captured records (:meth:`read_feed`; the append/read of the records
themselves lives in :mod:`store.session_ir`). Sessions are ``AgentSession`` inquiries, so submit and
edit machinery is reused through the composed :class:`Store`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, cast
from uuid import UUID


if TYPE_CHECKING:
    from collections.abc import Sequence

    import asyncpg

    from trackinizer.lib.postgres import Conn
    from trackinizer.server.access_policy import Principal
    from trackinizer.wire.bodies import SubmitAgentSession
else:
    from wrapt import lazy_import

    asyncpg = lazy_import("asyncpg")  # ~60 ms; only start_session() needs it.

from treekle import from_plain

from trackinizer.server.access_policy import AccessDeniedError, Resource
from trackinizer.server.audience import may_hide, visible_sql
from trackinizer.server.notify import notify_after_commit, tx
from trackinizer.server.store.change_id_slot import (
    _peek_client_change_id,
    set_client_change_id,
)
from trackinizer.server.store.edit import _EditMixin
from trackinizer.server.store.session_feed import CONVERSATION, WHOLE_FEED, FeedScope
from trackinizer.server.store.session_ir import _decoded_payload
from trackinizer.server.store.submit import _SubmitMixin
from trackinizer.server.values import vetted_sql
from trackinizer.server.visuals.session_runs import opener_email
from trackinizer.types.change_log import Snapshot
from trackinizer.types.errors import ConflictError, NotFoundError
from trackinizer.types.inquiries import Inquiry
from trackinizer.types.session_records import served_kind, served_payload
from trackinizer.wire import wire_science_chat
from trackinizer.wire.audience import OPEN, PRIVATE
from trackinizer.wire.wire_sessions import FeedEvent


__all__ = ["SPAWN_EDGE_SQL", "PastRun", "RunPlace", "_SessionMixin", "spawned_below"]


@dataclass(frozen=True, slots=True, kw_only=True)
class RunPlace:
    """Where a session's agent process runs: its host, its CLI, and the folder its start named, or ``None``."""

    host: str | None = None
    cli: str | None = None
    cwd: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class PastRun:
    """A run that last said it ran on a host, and when its session last polled."""

    session_id: UUID
    cli: str
    run: str | None
    cwd: str | None
    last_seen: datetime
    ended: datetime | None
    """When its session ended; ``None`` while it is open."""


_LOCK_SESSION_SQL: Final = (
    "SELECT kind, status, agentsession_ended, agentsession_cli_session_id "
    "FROM inquiries WHERE id = $1 FOR UPDATE"
)
"""Lock a session's row for a lifecycle move, reading what each move checks."""

_RESUMED_SQL: Final = (
    "SELECT id, owner, account, status, agentsession_ended, agentsession_rooms, "
    "agentsession_audience FROM inquiries WHERE kind = 'AgentSession' "
)
"""Read what a resume or an attach re-opens; the caller names the row and locks it."""

_SEEN_WRITE_EVERY: Final = timedelta(minutes=1)
"""How stale a session's ``last_seen`` must be before a sign of life rewrites it."""

# ``$3`` is the newest ``last_seen`` still worth rewriting. A poll starts watching a
# session; any other sign of life only refreshes a session already watched. A poll also
# keeps where its agent process runs (``$4``, ``$5``, ``$6``), each kept until a poll names
# another, the folder until one names another host too; an inbound drain names none. A
# poll that names another host or folder is written at once, so a process whose session
# was polled in the last minute without one, and that ends within the minute, still is.
# The ``run`` column keeps what older drains said and takes no new value.
_SEEN_SQL: Final = (
    "INSERT INTO session_liveness (session_id, last_seen, host, cli, cwd) "
    "VALUES ($1, $2, $4, $5, $6) "
    "ON CONFLICT (session_id) DO UPDATE SET last_seen = EXCLUDED.last_seen, "
    "host = COALESCE(EXCLUDED.host, session_liveness.host), "
    "cli = COALESCE(EXCLUDED.cli, session_liveness.cli), "
    "cwd = COALESCE(EXCLUDED.cwd, CASE WHEN EXCLUDED.host IS NULL "
    "OR EXCLUDED.host = session_liveness.host THEN session_liveness.cwd END) "
    "WHERE session_liveness.last_seen < $3 OR (EXCLUDED.host IS NOT NULL "
    "AND session_liveness.host IS DISTINCT FROM EXCLUDED.host) "
    "OR (EXCLUDED.cwd IS NOT NULL "
    "AND session_liveness.cwd IS DISTINCT FROM EXCLUDED.cwd)"
)
_SEEN_AGAIN_SQL: Final = (
    "UPDATE session_liveness SET last_seen = $2 "
    "WHERE session_id = $1 AND last_seen < $3"
)

# A chat's fork is ``produced_by`` its original too (``wire_science_chat``), and any row
# may be ``produced_by`` a session. The label is as trusted as the edge: whoever may
# strip it may add an unlabelled edge between the two sessions.
SPAWN_EDGE_SQL: Final = (
    "edges.edge_kind = 'produced_by' AND edges.from_kind = 'AgentSession' "
    "AND edges.to_kind = 'AgentSession' "
    "AND NOT COALESCE($3::text = ANY(edges.labels), FALSE)"
)
"""Whether an ``edges`` row links a session to the session whose agent spawned it:
not labelled ``FORK_EDGE_LABEL``, which the query binds as ``$3``."""

# ``UNION`` drops a session seen before, so a cycle of edges ends the walk.
_SPAWNED_BELOW_SQL: Final = vetted_sql(
    "WITH RECURSIVE up(id) AS ("
    "SELECT edges.to_id FROM edges WHERE edges.from_id = $1 AND ",
    SPAWN_EDGE_SQL,
    " UNION SELECT edges.to_id FROM edges JOIN up ON edges.from_id = up.id WHERE ",
    SPAWN_EDGE_SQL,
    ") SELECT EXISTS (SELECT 1 FROM up WHERE id = $2)",
)
"""Whether spawns lead from session $1 up to $2, link by link."""


async def spawned_below(conn: Conn, session_id: UUID, *, root: UUID) -> bool:
    """Return whether ``session_id`` was spawned by ``root``'s session, at any depth.

    It reads on ``conn``, so a caller inside a transaction asks there.

    Args:
      conn: The connection to read on.
      session_id: The session asked about.
      root: The session at the top.

    Returns:
      below: Whether a chain of spawns (``SPAWN_EDGE_SQL``) leads from ``session_id``
        up to ``root``; ``False`` for ``root`` itself.

    """
    return from_plain(
        await conn.fetchval(
            _SPAWNED_BELOW_SQL,
            session_id,
            root,
            wire_science_chat.FORK_EDGE_LABEL,
        ),
        bool,
    )


class _SessionMixin(_SubmitMixin, _EditMixin):
    """Agent-session lifecycle and the cross-session event feed.

    Bases name the concerns this mixin consumes -- it submits sessions
    (``_SubmitMixin``) and edits their fields (``_EditMixin``). ``_EditMixin`` is
    already in ``_SubmitMixin``'s linearization, so listing it is redundant for
    the MRO; it is kept as documentation of the direct dependency.
    """

    async def reserve_session_actor(
        self,
        requested: str,
        *,
        conn: Conn | None = None,
    ) -> str:
        """Return a routing name reserved for the session's lifetime, never reused.

        The routing handle is the session ``owner`` (an :class:`Inquiry.Actor`
        string); two agent runs' sessions cannot share one, or ``@actor``
        addressing would be ambiguous. Handles are monotonic, like a sequence:
        when ``requested`` is already held by ANY AgentSession -- live or ended
        -- append the smallest ``#N`` suffix that is free. An ended session
        keeps its handle so a later ``--resume`` reclaims its original name.
        Audit authorship and the routing handle never diverge -- the returned
        name becomes the session owner.

        This picks the next free suffix from a point-in-time read; the
        ``uq_inquiries_live_session_owner`` partial unique index is the
        race-proof backstop for concurrent *live* starts, so :meth:`start_session`
        retries this reservation when a concurrent start takes the same name
        between read and insert.

        Args:
          requested: Desired routing name (e.g., "claude", "gemini").
          conn: The caller's connection, inside its transaction, so the names of the
            sessions it inserted are taken too; ``None`` reads on one of its own.

        Returns:
          granted: Requested name or name#N if requested is taken.

        """
        if conn is not None:
            taken = await _owners_named(conn, requested)
        else:
            async with self.engine.acquire() as own_conn:
                taken = await _owners_named(own_conn, requested)
        if requested not in taken:
            return requested
        suffix = 2
        while f"{requested}#{suffix}" in taken:
            suffix += 1
        return f"{requested}#{suffix}"

    async def start_session(
        self,
        req: SubmitAgentSession,
        *,
        requested_actor: str,
        audience: str,
        api_key_id: UUID | None = None,
        attach: UUID | None = None,
        keep_audience: bool = False,
        max_reserve_attempts: int = 16,
        principal: Principal | None = None,
    ) -> tuple[UUID, str, int]:
        """Open, RESUME or ATTACH a session; return ``(id, granted_owner, next_seq)``.

        Reserves the next free ``@actor`` name (:meth:`reserve_session_actor`)
        and inserts the row, retrying when the live-owner partial unique index
        (``uq_inquiries_live_session_owner``) rejects a name a concurrent start
        grabbed in the read-to-insert window. The DB index -- not the advisory
        read -- is the arbiter, so two racing starts for the same actor get
        distinct ``#N`` names instead of both winning.

        Resume: when ``req.cli_session_id`` is non-null and matches an existing
        AgentSession's ``agentsession_cli_session_id``, re-attach that session
        instead of minting a new one -- same id, same granted handle -- and
        re-open it if ended (clear ``ended``, status back to ``active``), so the
        resumed run continues the original log. A resume asked to be ``private``
        hides the ``open`` session it re-attaches, as the key that opened it may,
        and refuses one in any other audience before touching it; ``keep_audience``
        leaves the session in the audience it has instead. ``next_seq`` is
        always 0: record keys derive from their position in the source file, so a
        resumed run re-derives the same keys and needs no continuation point.

        Attach: ``attach`` names the session a run re-opens by its id, whichever key
        opened it, as a resume re-opens one by its ``cli_session_id``. Its
        ``cli_session_id`` is left as it is, so a science chat keeps its
        ``chat:<id>``; the run's file becomes the session's next part. The caller
        has already checked that its key may write the session.

        Idempotent: when this request reuses a prior start's idempotency key,
        the original session id AND its granted owner are replayed -- the
        change_log is probed for the key BEFORE reserving, so a retry never
        burns a fresh ``#N`` suffix.

        Args:
          req: SubmitAgentSession body (may include cli_session_id for resume).
          requested_actor: Desired routing name; suffixed with #N if taken.
          audience: Who may read the transcript of a session this call mints;
            ``private`` hides one it resumes too.
          api_key_id: API key that opened this session; used in resume correlation.
          attach: The session to re-open by its id, or ``None`` to open or resume.
          keep_audience: Whether a session this call resumes or attaches keeps the
            audience it has, so ``audience`` is for one it mints alone.
          max_reserve_attempts: Max retries on live-owner unique constraint.
          principal: The caller the access policy records as a new session's
            creator, or hears hide one it resumes; None for the system.

        Returns:
          session_id: Server-minted UUID (or re-attached on resume or attach).
          granted_actor: Routing name (requested or requested#N); the session's own
            on a resume or attach.
          next_seq: Zero (deprecated; kept for wire compatibility).

        Raises:
          ConflictError: Max reserve attempts exhausted; cannot acquire a name. Or
            a ``private`` resume or attach of a session in an audience other than
            ``open``, unless ``keep_audience``.
          NotFoundError: ``attach`` names no session.

        """
        hide = audience == PRIVATE and not keep_audience
        if attach is not None:
            attached = await self._resume_session(
                req,
                api_key_id=api_key_id,
                actor=requested_actor,
                hide=hide,
                attach=attach,
                principal=principal,
            )
            if attached is None:
                raise NotFoundError(f"session {attach} not found")
            return attached
        # Resume correlation BEFORE reserve/replay: a known cli_session_id
        # re-attaches the original session. Guard non-null so two fresh
        # (null-id) runs never correlate to each other.
        if req.cli_session_id is not None:
            resumed = await self._resume_session(
                req,
                api_key_id=api_key_id,
                actor=requested_actor,
                hide=hide,
                principal=principal,
            )
            if resumed is not None:
                return resumed
        # Replay BEFORE reserving: a same-key retry must return the original
        # (id, owner), not reserve a fresh name. The key lives on the body
        # field or the header-set slot, exactly as ``_submit_generic`` reads it.
        effective_key = req.idempotency_key or _peek_client_change_id()
        if effective_key is not None:
            async with self.engine.acquire() as conn:
                existing = await self._lookup_existing_by_change(
                    effective_key,
                    "AgentSession",
                    conn,
                )
                if existing is not None:
                    owner = await conn.fetchval(
                        "SELECT owner FROM inquiries WHERE id = $1",
                        existing,
                    )
                    assert isinstance(owner, str)
                    next_seq = await self._next_event_seq(conn, existing)
                    # Drain the peeked slot so the leftover key can't leak into
                    # the next same-context write's ``emit_change`` (mirrors
                    # ``_submit_on_conn``'s replay-return clear).
                    set_client_change_id(None)
                    return existing, owner, next_seq
        last_error: asyncpg.UniqueViolationError | None = None
        # Bounded so a pathological storm can't spin forever. Each retry advances
        # the ``#N`` suffix past a name a concurrent start grabbed, so far more
        # attempts than concurrent live sessions for one actor could ever need;
        # exhausting it means a pathological storm and surfaces as a
        # ``ConflictError`` rather than a bare loop-exit or a raw asyncpg leak.
        for _ in range(max_reserve_attempts):
            granted = await self.reserve_session_actor(requested_actor)
            try:
                session_id = await self.submit_agentsession(
                    req.model_copy(update={"owner": granted}),
                    audience=audience,
                    api_key_id=api_key_id,
                    actor=granted,
                    principal=principal,
                )
            except asyncpg.UniqueViolationError as exc:
                if exc.constraint_name != "uq_inquiries_live_session_owner":
                    raise
                # Another start took ``granted`` first; reserve again to mint
                # the next suffix and retry.
                last_error = exc
                continue
            # ``submit_agentsession`` returns the row id -- but under a concurrent
            # same-key race it may be an IDEMPOTENCY REPLAY of the winner's row
            # (the change_log PK collision recovery in ``_submit_generic``), not
            # our fresh insert. In that case ``granted`` is the name WE reserved,
            # not the committed owner, and the event log is the winner's (not
            # empty). Read back the authoritative ``(owner, next_seq)`` for the
            # returned id so a racing retry echoes the winner's receipt, not a
            # mismatched ``(granted, 0)``.
            async with self.engine.acquire() as conn:
                owner = await conn.fetchval(
                    "SELECT owner FROM inquiries WHERE id = $1",
                    session_id,
                )
                assert isinstance(owner, str)
                next_seq = await self._next_event_seq(conn, session_id)
            return session_id, owner, next_seq
        # Exhausted the retry budget: surface a clean 409, not a raw asyncpg
        # leak or a bare loop-exit. The chained cause keeps the diagnostic.
        raise ConflictError(
            f"could not reserve a routing name for {requested_actor!r} after "
            f"{max_reserve_attempts} attempts",
        ) from last_error

    # It reported the legacy event log's continuation point, which a resumed run seeded
    # its counter from. A record's key is DERIVED from its position in its source file,
    # so a resumed run re-derives the same keys and needs no continuation -- and the
    # table it read is gone.
    #
    # ``SessionStartResponse.seq`` is the last consumer; no client reads it
    # (the agent runner's ``sink.py::_ensure_session`` says so explicitly). The field goes when
    # the wire type can change without a coordinated client release.
    @classmethod
    async def _next_event_seq(cls, conn: Conn, session_id: UUID) -> int:
        """Return 0 always; deprecated, kept because the wire field still exists."""
        del conn, session_id
        return 0

    # Returns ``(id, owner, next_seq)`` on a match, else ``None`` (no prior session this
    # caller may resume -> caller mints a fresh one).
    #
    # Resume CORRELATION, not access control: a session re-attaches only to the
    # ``api_key_id`` that opened it, matched ``IS NOT DISTINCT FROM`` so a ``--no-auth``
    # None==None pairing still resolves. This routes the right capture log back to the
    # right run -- a credentialed caller resuming another principal's
    # ``cli_session_id`` gets ``None`` (mints a fresh session) rather than silently
    # appending to a stranger's log. It is NOT an authorization boundary: AgentSessions
    # are a shared canvas (events/read/end/drain are writer/viewer-gated, not owner-
    # gated); ``opened_by_api_key_id`` is attribution + this resume key only. Under
    # ``--no-auth`` ALL sessions stamp ``opened_by = NULL``, so the scope degrades to
    # ``cli_session_id`` alone; a no-auth caller resuming a known ``cli_session_id`` re-
    # attaches it, as intended for a single-tenant local deploy.
    #
    # Re-opening an ended session clears ``agentsession_ended`` and restores
    # ``status='active'`` in one statement so the lifecycle CHECK (``ended`` set iff
    # ``status='complete'``) never sees an intermediate desync -- the live<-ended mirror
    # of ``end_session``'s atomic live->ended move. The re-open audit is attributed to
    # ``actor`` -- the resuming request's ``--as`` string (the system-wide author label;
    # the verified identity is the audit row's ``api_key_id``, not this free string),
    # NOT the original owner. Any new ``req.rooms`` are applied -- on a live OR a re-
    # opened re-attach -- so ``--resume --room X`` joins X rather than dropping it.
    #
    # Resume deliberately does NOT re-validate the session's ``account``. The account is
    # mutable stamped data, not a live permission check: it is set at create and
    # persists until something explicitly re-stamps it (via ``set_account``). A user
    # disabled after the stamp does not rewrite anyone's existing stamp, and resume --
    # like a plain field edit -- never revalidates it. Resume inherits the stamp as-is;
    # this is the consistent behavior, not a carve-out.
    #
    # An attach names the session by its id instead, and is not scoped to the opening
    # key: the route has checked the caller may write it, and a science chat takes runs
    # from more keys than its opener's.
    async def _resume_session(
        self,
        req: SubmitAgentSession,
        *,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
        hide: bool,
        attach: UUID | None = None,
        principal: Principal | None = None,
    ) -> tuple[UUID, str, int] | None:
        """Re-attach (and re-open if ended) the session by CLI session id or by id."""
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            if hide:
                await self.access_policy.prepare_audience_change(conn)
            if attach is None:
                row = await conn.fetchrow(
                    vetted_sql(
                        _RESUMED_SQL,
                        "AND agentsession_cli_session_id = $1 "
                        "AND agentsession_opened_by_api_key_id IS NOT DISTINCT FROM $2 "
                        "ORDER BY seq LIMIT 1 FOR UPDATE",
                    ),
                    req.cli_session_id,
                    api_key_id,
                )
            else:
                row = await conn.fetchrow(
                    vetted_sql(_RESUMED_SQL, "AND id = $1 FOR UPDATE"),
                    attach,
                )
            if row is None:
                return None
            session_id = row["id"]
            assert isinstance(session_id, UUID)
            # NULL for a session captured from a transcript rather than opened
            # live; resolve_live_sessions reads the column the same way.
            owner = from_plain(row.get("owner"), str, default="")
            if hide:
                await self._hide_resumed(
                    conn,
                    session_id=session_id,
                    account=from_plain(row["account"], str),
                    held=from_plain(row.get("agentsession_audience"), str, default=""),
                    api_key_id=api_key_id,
                    actor=actor,
                    principal=principal,
                )
            if row["agentsession_ended"] is not None:
                # Attribute the audit to the resuming caller, not the original
                # owner.
                await self._reopen_on_conn(
                    conn,
                    session_id=session_id,
                    row=row,
                    api_key_id=api_key_id,
                    actor=actor,
                )
            # Apply any new rooms from the resuming request: ``--resume --room X``
            # must join X. ``_mutate_list_field_on_conn`` is idempotent (a re-add
            # of an existing room is a no-op) and runs on this open tx.
            for room in req.rooms or ():
                await self._mutate_list_field_on_conn(
                    conn,
                    session_id,
                    room,
                    column="agentsession_rooms",
                    api_key_id=api_key_id,
                    actor=actor,
                    include=True,
                )
            next_seq = await self._next_event_seq(conn, session_id)
            return session_id, owner, next_seq

    # Before the re-open, so a refusal rolls back a session left as it was: ended, if it
    # was, with its queue unreleased.
    async def _hide_resumed(
        self,
        conn: Conn,
        *,
        session_id: UUID,
        account: str,
        held: str,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
        principal: Principal | None,
    ) -> None:
        """Make the ``open`` session a private resume re-attaches ``private``."""
        if held == PRIVATE:
            return
        if held != OPEN:
            raise ConflictError(
                f"session {session_id} is {held!r}, which a private resume never hides",
            )
        await self._update_field(conn, session_id, "agentsession_audience", PRIVATE)
        await self._emit_field_change(
            conn,
            session_id,
            "AgentSession",
            "agentsession_audience",
            Snapshot(agentsession_audience=held),
            new=Snapshot(agentsession_audience=PRIVATE),
            api_key_id=api_key_id,
            actor=actor,
            reason="hidden by its owner on resume",
        )
        await self.access_policy.on_audience(
            conn,
            principal=principal,
            resource=Resource(kind="session", id=str(session_id), account=account),
        )

    # An agent run polls continuously, so its row is rewritten at most once a minute:
    # the reaper's window is many minutes, and a write per poll would be one per session
    # per long-poll cycle.
    async def record_session_seen(
        self,
        session_id: UUID,
        *,
        at: datetime,
        polled: bool,
        place: RunPlace | None = None,
    ) -> None:
        """Note that ``session_id`` was heard from at ``at``.

        Args:
          session_id: AgentSession that just polled or uploaded.
          at: When it was heard from.
          polled: Whether it polled its inbound queue. A poll starts watching the
            session; anything else only refreshes one already watched, so a
            session that never polls is never closed for silence.
          place: Where the session's agent process runs; ``None`` for a sign of life
            that names no place, as an inbound drain is.

        """
        async with self.engine.acquire() as conn:
            if not polled:
                await conn.execute(
                    _SEEN_AGAIN_SQL,
                    session_id,
                    at,
                    at - _SEEN_WRITE_EVERY,
                )
                return
            where = place or RunPlace()
            await conn.execute(
                _SEEN_SQL,
                session_id,
                at,
                at - _SEEN_WRITE_EVERY,
                where.host,
                where.cli,
                where.cwd,
            )

    async def past_runs(self, *, host: str, account: str, limit: int) -> list[PastRun]:
        """Return the runs of ``account``'s sessions that last said they ran on ``host``.

        Args:
          host: The host's name, as the runs named it.
          account: Whose sessions, matched in any case.
          limit: The most to return.

        Returns:
          runs: The most recently heard from first.

        """
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                "SELECT liveness.session_id, liveness.run, liveness.cli, liveness.cwd, "
                "liveness.last_seen, inquiries.agentsession_ended AS ended "
                "FROM session_liveness AS liveness "
                "JOIN inquiries ON inquiries.id = liveness.session_id "
                "WHERE liveness.host = $1 AND liveness.cli IS NOT NULL "
                "AND lower(inquiries.account) = lower($2) "
                "ORDER BY liveness.last_seen DESC, liveness.session_id LIMIT $3",
                host,
                account,
                limit,
            )
        return [
            PastRun(
                session_id=_uuid(row["session_id"]),
                cli=from_plain(row["cli"], str),
                run=from_plain(row["run"], str, default=None),
                cwd=from_plain(row["cwd"], str, default=None),
                last_seen=from_plain(row["last_seen"], datetime),
                ended=from_plain(row["ended"], datetime, default=None),
            )
            for row in rows
        ]

    async def spawned_session(
        self,
        spawner: UUID,
        *,
        cli_session_id: str,
    ) -> UUID | None:
        """Return the session ``spawner`` spawned under ``cli_session_id``, if any.

        A spawn is a ``produced_by`` edge as ``SPAWN_EDGE_SQL`` reads one, so a chat's
        fork, which is ``produced_by`` its original, is never re-opened as a child.

        Args:
          spawner: The session whose agent spawned it.
          cli_session_id: Its CLI's own id.

        Returns:
          session_id: The first such session opened; ``None`` when there is none.

        """
        async with self.engine.acquire() as conn:
            found = await conn.fetchval(
                vetted_sql(
                    "SELECT child.id FROM edges "
                    "JOIN inquiries AS child ON child.id = edges.from_id "
                    "WHERE edges.to_id = $1 AND ",
                    SPAWN_EDGE_SQL,
                    " AND child.agentsession_cli_session_id = $2 "
                    "ORDER BY child.seq LIMIT 1",
                ),
                spawner,
                cli_session_id,
                wire_science_chat.FORK_EDGE_LABEL,
            )
        return None if found is None else _uuid(found)

    async def is_spawned_below(self, session_id: UUID, *, root: UUID) -> bool:
        """Return whether ``session_id`` was spawned by ``root``'s session, at any depth.

        Args:
          session_id: The session asked about.
          root: The session at the top.

        Returns:
          below: Whether a chain of spawns (``SPAWN_EDGE_SQL``) leads from
            ``session_id`` up to ``root``; ``False`` for ``root`` itself.

        """
        async with self.engine.acquire() as conn:
            return await spawned_below(conn, session_id, root=root)

    async def silent_sessions(self, *, before: datetime) -> list[UUID]:
        """Return each live session last heard from at or before ``before``.

        Args:
          before: The latest last-seen time that counts as silent.

        Returns:
          session_ids: Silent sessions, longest silent first.

        """
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                "SELECT liveness.session_id FROM session_liveness AS liveness "
                "JOIN inquiries ON inquiries.id = liveness.session_id "
                "WHERE NOT liveness.reaped AND liveness.last_seen <= $1 "
                "AND inquiries.agentsession_ended IS NULL "
                "ORDER BY liveness.last_seen, liveness.session_id",
                before,
            )
        return [_uuid(row["session_id"]) for row in rows]

    async def reap_session(
        self,
        session_id: UUID,
        *,
        before: datetime,
        actor: Inquiry.Actor,
    ) -> datetime | None:
        """End a session still silent since ``before``, at the time it was last seen.

        Rechecked under lock, so a session heard from (or ended by its own run)
        since :meth:`silent_sessions` listed it is left alone.

        Args:
          session_id: AgentSession to close.
          before: The latest last-seen time that counts as silent.
          actor: System-wide author label for the close audit.

        Returns:
          ended: The end time stamped, or ``None`` if the session was not closed.

        """
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            # The session row first, then its liveness: the order ``end_session``
            # takes them in, so a concurrent clean end cannot deadlock with this.
            row = await conn.fetchrow(_LOCK_SESSION_SQL, session_id)
            last_seen = await conn.fetchval(
                "SELECT last_seen FROM session_liveness WHERE session_id = $1 "
                "AND NOT reaped AND last_seen <= $2 FOR UPDATE",
                session_id,
                before,
            )
            if (
                last_seen is None
                or row is None
                or row["agentsession_ended"] is not None
            ):
                return None
            ended = _datetime(last_seen)
            await self._end_on_conn(
                conn,
                session_id=session_id,
                row=row,
                ended=ended,
                cli_session_id=None,
                api_key_id=None,
                actor=actor,
            )
            await conn.execute(
                "UPDATE session_liveness SET reaped = TRUE WHERE session_id = $1",
                session_id,
            )
            return ended

    async def revive_reaped_session(
        self,
        session_id: UUID,
        *,
        actor: Inquiry.Actor,
    ) -> bool:
        """Reopen ``session_id`` if it was closed for silence; return whether it was.

        Args:
          session_id: AgentSession that just polled or uploaded.
          actor: System-wide author label for the reopen audit.

        Returns:
          revived: Whether the session had been reaped and is live again; False
            for one its own run ended, or a live one.

        """
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            row = await conn.fetchrow(_LOCK_SESSION_SQL, session_id)
            reaped = await conn.fetchval(
                "SELECT reaped FROM session_liveness WHERE session_id = $1 FOR UPDATE",
                session_id,
            )
            if not reaped or row is None or row["agentsession_ended"] is None:
                return False
            await self._reopen_on_conn(
                conn,
                session_id=session_id,
                row=row,
                api_key_id=None,
                actor=actor,
            )
            return True

    async def reopen_session(
        self,
        session_id: UUID,
        *,
        conn: Conn,
        actor: Inquiry.Actor,
    ) -> None:
        """Reopen an ended session inside an authorized caller's transaction.

        The caller owns authorization, the transaction and notification buffering.
        A live session is left unchanged, including its liveness clock.

        Args:
          session_id: AgentSession to resume.
          conn: Connection inside the caller's transaction.
          actor: Author of the lifecycle audit.

        """
        row = await conn.fetchrow(_LOCK_SESSION_SQL, session_id)
        if row is None:
            raise NotFoundError(session_id)
        if row["kind"] != "AgentSession":
            raise ConflictError("Only an AgentSession can be reopened")
        if row["agentsession_ended"] is not None:
            await self._reopen_on_conn(
                conn,
                session_id=session_id,
                row=row,
                api_key_id=None,
                actor=actor,
            )

    # One statement moves the row from ended to live, so the lifecycle CHECK (``ended``
    # set iff ``status='complete'``) never observes ``ended`` set with ``status`` active
    # -- the mirror of ``end_session``'s atomic live-to-ended move.
    async def _reopen_on_conn(
        self,
        conn: Conn,
        *,
        session_id: UUID,
        row: asyncpg.Record,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
    ) -> None:
        """Clear ``ended``, restore ``status='active'``, and audit both, on ``conn``."""
        await conn.execute(
            "UPDATE inquiries SET agentsession_ended = NULL, "
            "status = 'active', modified = clock_timestamp() WHERE id = $1",
            session_id,
        )
        # Live again, by a revival or a resume: reapable again, from now.
        await conn.execute(
            "UPDATE session_liveness SET reaped = FALSE, last_seen = clock_timestamp() "
            "WHERE session_id = $1",
            session_id,
        )
        await self._emit_field_change(
            conn,
            session_id,
            "AgentSession",
            "agentsession_ended",
            Snapshot(agentsession_ended=_datetime(row["agentsession_ended"])),
            new=Snapshot(agentsession_ended=None),
            api_key_id=api_key_id,
            actor=actor,
        )
        if row["status"] != "active":
            await self._emit_field_change(
                conn,
                session_id,
                "AgentSession",
                "status",
                Snapshot(status=cast(Inquiry.Status, row["status"])),
                new=Snapshot(status="active"),
                api_key_id=api_key_id,
                actor=actor,
            )

    async def resolve_live_sessions(
        self,
        actor: str,
        *,
        room: str | None = None,
    ) -> list[tuple[UUID, tuple[str, ...]]]:
        """Live ``AgentSession`` ids + rooms owned by ``actor`` (optionally scoped).

        The name-resolution half of messaging: ``@actor`` (and ``@actor:room``)
        resolves to the live sessions a message should reach. Live is
        ``ended IS NULL``; ``room`` (when given) must be a member of the row's
        ``agentsession_rooms``. Each session's rooms are returned alongside its
        id so the caller can attach the ``[room] sender:`` context and enforce
        the bare-``@actor`` ambiguity rule (a session in several rooms cannot be
        addressed without naming one). Ordered by ``(created, id)`` so the
        ordering is stable even when two rows share a creation instant.

        Args:
          actor: Routing name to resolve (e.g., "claude", "gemini#2").
          room: Optional room name; filters to sessions joined to it.

        Returns:
          sessions: (session_id, rooms) tuples for matching live sessions, oldest first.

        """
        clauses = ["kind = 'AgentSession'", "agentsession_ended IS NULL", "owner = $1"]
        params: list[object] = [actor]
        if room is not None:
            params.append(room)
            clauses.append(f"${len(params)} = ANY(agentsession_rooms)")
        where = " AND ".join(clauses)
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                vetted_sql(
                    "SELECT id, agentsession_rooms FROM inquiries WHERE ",
                    where,
                    " ORDER BY created, id",
                ),
                *params,
            )
        return [
            (
                _uuid(row["id"]),
                tuple(
                    from_plain(
                        row["agentsession_rooms"],
                        list[str],
                        default=list[str](),
                    ),
                ),
            )
            for row in rows
        ]

    async def read_push_audiences(
        self,
        session_ids: Sequence[UUID],
    ) -> dict[UUID, str | None]:
        """Read the audience of each of ``session_ids`` that a change push reaches.

        A science chat's session takes no push. A chat takes a line only through
        ``POST /api/chats``, which holds it to its starter and the people they share
        it with, and its run types a push into the starter's CLI: any writer may
        subscribe a chat's routing name to a row, and would speak to that run.

        Args:
          session_ids: Session ids to look up.

        Returns:
          audiences: The audience by id. An id that is no session, or a science
            chat's, is absent.

        """
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, agentsession_audience FROM inquiries "
                "WHERE kind = 'AgentSession' AND id = ANY($1::uuid[]) "
                "AND COALESCE(agentsession_cli_session_id, '') NOT LIKE 'chat:%'",
                list(session_ids),
            )
        return {
            _uuid(row["id"]): from_plain(
                row["agentsession_audience"],
                str,
                default=None,
            )
            for row in rows
        }

    async def set_session_audience(
        self,
        session_ids: Sequence[UUID],
        *,
        audience: str,
        replacing: frozenset[str],
        refusing: frozenset[str],
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
        reason: str = "",
        principal: Principal | None = None,
        caller: str | None = None,
    ) -> list[UUID]:
        """Move sessions into ``audience``, all or none, each move audited.

        One transaction locks every session first, so no move lands while another
        reads them: a session in a ``refusing`` audience refuses the whole call, and
        only those in a ``replacing`` one move. The access policy takes its locks
        before the sessions', and hears each move in the same transaction.

        Args:
          session_ids: The sessions; an id that is no session is skipped.
          audience: Where they go.
          replacing: The audiences a session moves out of; any other stays.
          refusing: The audiences that refuse the call, moving nothing.
          api_key_id: The key behind the move, for the audit.
          actor: System-wide author label for the audit.
          reason: Why, for the audit.
          principal: Who moves them, as the access policy hears it; None for the
            system.
          caller: Requester whose owner authority is rechecked under lock; None for
            trusted system mutations.
          assistant: Configured assistant, used to resolve science-chat starters.

        Returns:
          moved: The sessions that moved, in id order.

        Raises:
          ConflictError: A session is in a ``refusing`` audience.

        """
        moved: list[UUID] = []
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            await self.access_policy.prepare_audience_change(conn)
            rows = await conn.fetch(
                "SELECT id, account, agentsession_audience AS audience, "
                "agentsession_opened_by_api_key_id AS opener, "
                "agentsession_cli_session_id AS cli_session_id FROM inquiries "
                "WHERE kind = 'AgentSession' AND id = ANY($1::uuid[]) "
                "ORDER BY id FOR UPDATE",
                list(session_ids),
            )
            refused = [row["id"] for row in rows if row["audience"] in refusing]
            if refused:
                raise ConflictError(
                    f"sessions {refused} are in an audience that refuses {audience!r}",
                )
            for row in rows:
                held = from_plain(row["audience"], str)
                if caller is not None:
                    owners = tuple(
                        filter(
                            None,
                            (
                                from_plain(row["account"], str),
                                await opener_email(
                                    conn,
                                    api_key_id=from_plain(
                                        row.get("opener"),
                                        UUID,
                                        default=None,
                                    ),
                                ),
                            ),
                        ),
                    )
                    if not may_hide(caller, owners=owners, audience=held):
                        raise AccessDeniedError("session_not_owner")
                if held not in replacing:
                    continue
                session_id = _uuid(row["id"])
                await self._update_field(
                    conn,
                    session_id,
                    "agentsession_audience",
                    audience,
                )
                await self._emit_field_change(
                    conn,
                    session_id,
                    "AgentSession",
                    "agentsession_audience",
                    Snapshot(agentsession_audience=held),
                    new=Snapshot(agentsession_audience=audience),
                    api_key_id=api_key_id,
                    actor=actor,
                    reason=reason,
                )
                await self.access_policy.on_audience(
                    conn,
                    principal=principal,
                    resource=Resource(
                        kind="session",
                        id=str(session_id),
                        account=from_plain(row["account"], str),
                    ),
                )
                moved.append(session_id)
        return moved

    async def read_feed(
        self,
        *,
        after: tuple[datetime, UUID, int, int] | None = None,
        before: tuple[datetime, UUID, int, int] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        scope: FeedScope = WHOLE_FEED,
        conversation: bool = False,
        limit: int = 200,
        tail: bool = False,
    ) -> list[FeedEvent]:
        """Read a cross-session window of captured turns, oldest first.

        The backing read for the multi-agent console: it interleaves turns from
        every session into one stream ordered by ``(created, session_id, part, idx)``
        -- the server write clock, since per-session position is not comparable
        across sessions. Each turn is joined to its ``AgentSession`` row for the
        routing context the console shows (``actor`` = owner, ``rooms``, ``cli``).

        Args:
          after: Exclusive composite keyset cursor ``(created, session_id,
            part, idx)`` to resume past. The cursor is composite (not bare
            ``created``) because the order key is, so a page boundary falling
            inside a same-``created`` group does not skip the rows after it.
          before: Exclusive composite upper bound; with ``tail``, the page
            immediately preceding this key, including same-instant ties.
          since: Inclusive lower bound on ``created`` -- a historical window's
            start (distinct from ``after``, which is the exclusive resume
            cursor); combine with ``until`` to bound a fixed window.
          until: Inclusive upper bound on ``created``; bounds a window's end.
          scope: Which sessions and record kinds to keep, and who reads them: no
            turn of a session they may not read is returned.
          conversation: Keep only conversation, the records the facets count as
            what a person or agent said (``session_feed.CONVERSATION``), so a page
            of ``limit`` holds that many of them.
          limit: Max turns returned; callers page by advancing ``after``.
          tail: When true, return the *newest* ``limit`` turns (the live tail's
            first page) instead of the oldest, so a large backlog does not force
            the console to replay from the beginning before it catches up. The
            result is still returned oldest-first; only which end is taken
            differs.

        Returns:
          events: ``FeedEvent``s ordered by ``(created, session_id, part, idx)``.

        """
        clauses = ["i.kind = 'AgentSession'"]
        params: list[object] = []
        for cursor, comparison in ((after, ">"), (before, "<")):
            if cursor is not None:
                params.extend(cursor)
                n = len(params)
                clauses.append(
                    f"(e.created, e.session_id, e.part, e.idx) {comparison} "
                    f"(${n - 3}, ${n - 2}, ${n - 1}, ${n})",
                )
        if since is not None:
            params.append(since)
            clauses.append(f"e.created >= ${len(params)}")
        if until is not None:
            params.append(until)
            clauses.append(f"e.created <= ${len(params)}")
        clauses.extend(scope.clauses(params, kind="e.kind"))
        # Audience: gated -- a turn of a session ``scope.reader`` may not read is not in
        # the feed.
        clauses.append(visible_sql("i", params=params, reader=scope.reader))
        if conversation:
            # In a CASE, so the planner neither estimates the test nor scans an
            # index for its kinds. Bare, beside the Messages level's kind filter, it
            # took the two for independent, judged a page's worth rare, and read
            # every message record: 21 s on a benchmark of 9 million, against 6 ms.
            clauses.append(
                vetted_sql("(CASE WHEN ", CONVERSATION, " THEN true ELSE false END)"),
            )
        params.append(limit)
        # Exclude stale tail rows a compaction-restart left beyond the live
        # manifest prefix (``idx < m.records``); see ``values.manifest_bound``. A
        # part with no manifest reads as empty, as the join would make it. Looked
        # up per record, not joined: joined, a page filtered by kind or to
        # conversation was planned from every manifest, reading each part's
        # records by primary key -- 13.6 s on a benchmark of 9 million records,
        # against 8 ms walking ``created`` back from the newest.
        clauses.append(
            "e.idx < (SELECT m.records FROM session_manifests m "
            "WHERE m.session_id = e.session_id AND m.part = e.part)",
        )
        where = " AND ".join(clauses)
        # ``tail`` takes the newest page (DESC) then restores ascending order in
        # Python, so the wire shape is always oldest-first regardless of which
        # end was read.
        order = "DESC" if tail else "ASC"
        sql = vetted_sql(
            "SELECT e.session_id, e.part, e.idx, e.kind, e.created, e.timestamp, "
            "e.model, e.payload, e.text, "
            "i.owner, i.agentsession_rooms, i.agentsession_cli "
            "FROM session_records e JOIN inquiries i ON i.id = e.session_id WHERE ",
            where,
            " ORDER BY e.created ",
            order,
            ", e.session_id ",
            order,
            ", e.part ",
            order,
            ", e.idx ",
            order,
            " LIMIT $",
            str(len(params)),
        )
        async with self.engine.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        if tail:
            rows = list(reversed(rows))
        return [_feed_event(row) for row in rows]

    async def end_session(
        self,
        session_id: UUID,
        *,
        ended: datetime,
        cli_session_id: str | None = None,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
    ) -> datetime:
        """Close an ``AgentSession`` atomically: stamp ``ended`` + ``status``.

        The terminal status is always ``complete``: the lifecycle CHECK ties
        ``ended IS NOT NULL`` to ``status='complete'``, so no other status is
        legal for an ended session. There is therefore no ``status`` parameter
        -- ``end_session`` cannot land a desynced (ended, non-complete) row.

        The whole close is one transaction so a partial failure can never
        leave a zombie session -- ``ended`` set (invisible to messaging,
        which keys on ``ended IS NULL``) while ``status`` stays non-terminal.
        Replaces the route's prior 2-3 separate single-statement txns. When
        ``cli_session_id`` is given it is backfilled in the same tx. Each
        column still emits its own audit row (the per-kind change_log CHECKs
        forbid one row carrying unrelated deltas, so a single composite emit
        is impossible), but all share the transaction, so the audit trail is
        all-or-nothing too.

        Idempotent: a retry that reuses the original close's idempotency key
        (the ``Idempotency-Key`` header, carried in ``_CLIENT_CHANGE_ID``)
        replays the original success and returns -- the ``agentsession_ended``
        change_log row is the anchor, keyed by that UUID. A second close with
        a *different* (or no) key is a genuine duplicate and is rejected.

        Args:
          session_id: AgentSession UUID to close.
          ended: Timestamp to stamp in agentsession_ended.
          cli_session_id: CLI session id to backfill if not already set.
          api_key_id: API key that opened this session; used in audit attribution.
          actor: System-wide author label for the close audit.

        Returns:
          ended: The committed agentsession_ended timestamp (just-stamped or replayed).


        Raises:
          NotFoundError: session_id does not exist.
          ConflictError: Row is not an AgentSession, or already ended by a different key.

        """
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            row = await conn.fetchrow(_LOCK_SESSION_SQL, session_id)
            if row is None:
                raise NotFoundError(f"inquiry {session_id} not found")
            if row["kind"] != "AgentSession":
                raise ConflictError(
                    f"inquiry {session_id} is a {row['kind']}; "
                    "only an AgentSession can be ended",
                )
            if row["agentsession_ended"] is not None:
                # Already ended. A retry that reuses the *same* idempotency
                # key as the original close is a replay -> return the original
                # 200 receipt, not a 409. The close emits one change_log row per
                # mutated field, and ``emit_change`` stamps the client key (K)
                # on whichever fires FIRST -- the cli_session_id backfill when
                # present, else the ended emit. So probe by (id, subject) alone:
                # K is unique and bound to this one logical close, so any
                # change_log row carrying it for this session proves the retry.
                # Requiring ``kind='agentsession_ended'`` would falsely 409 an
                # end-with-backfill retry whose K landed on the cli row. A
                # different key (or no key) finds no row -> genuine second
                # close -> keep the 409.
                replay_key = _peek_client_change_id()
                if replay_key is not None and (
                    await conn.fetchval(
                        "SELECT 1 FROM change_log WHERE id = $1 AND subject_id = $2",
                        replay_key,
                        session_id,
                    )
                    is not None
                ):
                    # Drain the peeked slot so the leftover key can't leak into
                    # the next same-context write's ``emit_change`` (mirrors
                    # ``_submit_on_conn``'s replay-return clear).
                    set_client_change_id(None)
                    # Replay echoes the COMMITTED ended, not the retry's fresh
                    # request-time value, so the receipt is byte-identical.
                    return _datetime(row["agentsession_ended"])
                # Genuine second close. Drain the peeked slot before raising:
                # the replay-success path above drains, but this raise path did
                # not, so the externally-set key leaked into the next mutation
                # in the same task (same bug class as the submit F30 fix). Clear
                # unconditionally so neither outcome leaks the key forward.
                set_client_change_id(None)
                raise ConflictError(
                    f"session {session_id} has already ended; cannot end again",
                )
            await self._end_on_conn(
                conn,
                session_id=session_id,
                row=row,
                ended=ended,
                cli_session_id=cli_session_id,
                api_key_id=api_key_id,
                actor=actor,
            )
            return ended

    # Shared by a run's own end and the reaper's, so a session closed for silence is
    # closed exactly as its run would have closed it.
    async def _end_on_conn(
        self,
        conn: Conn,
        *,
        session_id: UUID,
        row: asyncpg.Record,
        ended: datetime,
        cli_session_id: str | None,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
    ) -> None:
        """Stamp ``ended`` and ``status='complete'`` and audit both, on ``conn``."""
        # The only legal terminal status for an ended AgentSession.
        status: Inquiry.Status = "complete"
        if (
            cli_session_id is not None
            and cli_session_id != row["agentsession_cli_session_id"]
        ):
            await self._update_field(
                conn,
                session_id,
                "agentsession_cli_session_id",
                cli_session_id,
            )
            await self._emit_field_change(
                conn,
                session_id,
                "AgentSession",
                "agentsession_cli_session_id",
                Snapshot(
                    agentsession_cli_session_id=_optional_str(
                        row["agentsession_cli_session_id"],
                    ),
                ),
                new=Snapshot(agentsession_cli_session_id=cli_session_id),
                api_key_id=api_key_id,
                actor=actor,
            )
        # Stamp ``ended`` and ``status`` in ONE statement: the lifecycle
        # CHECK (``ended`` set iff ``status='complete'``) is evaluated per
        # statement, so two separate UPDATEs would expose the intermediate
        # (ended set, status still 'active') desync and violate it. One
        # UPDATE moves the row straight from live to (ended, complete).
        await conn.execute(
            "UPDATE inquiries SET agentsession_ended = $1, status = $2, "
            "modified = clock_timestamp() WHERE id = $3",
            ended,
            status,
            session_id,
        )
        # Audit rows are separate change_log inserts (one change_kind per
        # row); they don't touch the inquiries CHECK.
        await self._emit_field_change(
            conn,
            session_id,
            "AgentSession",
            "agentsession_ended",
            Snapshot(agentsession_ended=None),
            new=Snapshot(agentsession_ended=ended),
            api_key_id=api_key_id,
            actor=actor,
        )
        if row["status"] != status:
            await self._emit_field_change(
                conn,
                session_id,
                "AgentSession",
                "status",
                Snapshot(status=cast(Inquiry.Status, row["status"])),
                new=Snapshot(status=status),
                api_key_id=api_key_id,
                actor=actor,
            )


def _feed_event(row: asyncpg.Record) -> FeedEvent:
    """Build one feed item from a ``session_records`` join row."""
    kind = from_plain(row["kind"], str)
    return FeedEvent(
        session_id=_uuid(row["session_id"]),
        actor=from_plain(row.get("owner"), str, default=""),
        rooms=from_plain(row.get("agentsession_rooms"), list[str], default=list[str]()),
        cli=_optional_str(row["agentsession_cli"]),
        part=from_plain(row["part"], int),
        seq=from_plain(row["idx"], int),
        kind=served_kind(kind),
        created=_datetime(row["created"]),
        timestamp=_optional_datetime(row["timestamp"]),
        model=_optional_str(row["model"]),
        # The console reads only the current ``ToolMessage`` shape, so a legacy
        # tool-call payload is converted here, as the records route converts it.
        message=served_payload(kind, _decoded_payload(from_plain(row["payload"], str))),
        text=from_plain(row["text"], str),
    )


def _uuid(value: object) -> UUID:
    assert isinstance(value, UUID)
    return value


def _datetime(value: object) -> datetime:
    assert isinstance(value, datetime)
    return value


def _optional_datetime(value: object) -> datetime | None:
    if value is not None and not isinstance(value, datetime):
        raise ValueError(f"Stored column must be a datetime, got {value!r}.")
    return value


def _optional_str(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Stored column must be a str, got {value!r}.")
    return value


async def _owners_named(conn: Conn, requested: str) -> set[str]:
    """Return every session handle that is ``requested`` or it with a ``#N`` suffix."""
    return {
        from_plain(row["owner"], str)
        for row in await conn.fetch(
            "SELECT owner FROM inquiries WHERE kind = 'AgentSession' "
            "AND (owner = $1 OR starts_with(owner, $1 || '#'))",
            requested,
        )
    }
