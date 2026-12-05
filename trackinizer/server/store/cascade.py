""":class:`_CascadeAuditMixin` -- change emission, cascade, and purge.

The MRO base for every mutating mixin: :meth:`emit_change` writes the
``change_log`` row, updates running cost, and drives the ancestor
re-assessment cascade; :meth:`purge` deletes an inquiry and replays the
peer-side audits. Depends on nothing outbound, so it sits at the bottom of
the mixin dependency graph.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, cast
from uuid import UUID

import collections
import uuid

from treekle import from_plain

import asyncpg

from trackinizer.server.access_policy import Resource
from trackinizer.server.notify import (
    NOTIFICATION_BUFFER,
    Notification,
    notify_after_commit,
    tx,
)
from trackinizer.server.schema_gen import CHANGE_LOG_COLUMN_ORDER
from trackinizer.server.setter_dispatch import COLUMN_SPECS
from trackinizer.server.store.change_id_slot import _consume_client_change_id
from trackinizer.server.store.shared import _StoreShared
from trackinizer.server.values import list_or_none, vetted_sql
from trackinizer.types.change_log import Change, Snapshot
from trackinizer.types.cost import Cost
from trackinizer.types.edges import EDGE_POLICIES, Edge
from trackinizer.types.errors import ConflictError, NotFoundError
from trackinizer.types.inquiries import Inquiry, Issue


if TYPE_CHECKING:
    from trackinizer.lib.postgres import Conn


__all__ = ["_CascadeAuditMixin"]


_NO_COST: Cost = Cost()
"""Zero-cost singleton shared as the default for cost-bearing methods.

``Cost`` is frozen with slots, so one shared instance is safe.
"""


# The change_log ``old_/new_`` mirror carries one column per audited inquiry
# field, in the single ``CHANGE_LOG_COLUMN_ORDER`` (the same list ``Snapshot``
# and the schema mirror derive from). A list column (``TEXT[]`` / ``UUID[]``) is
# coerced through ``list_or_none``; every other column binds raw. Deriving the
# mirror (rather than hand-listing every ``old_X``/``new_X`` entry) makes it
# structurally impossible for a new audited field to be silently dropped from
# the audit INSERT -- the GSI-01 bug class.
_MIRROR_LIST_COLUMNS: frozenset[str] = frozenset(
    col
    for col in CHANGE_LOG_COLUMN_ORDER
    if (COLUMN_SPECS[col].sql_type or "").endswith("[]")
)


# Derived from :data:`CHANGE_LOG_COLUMN_ORDER` so a new audited column flows in with no
# edit here; list columns pass through ``list_or_none`` (NULL stays NULL, a set becomes
# a plain list asyncpg binds to the array column).
def _snapshot_mirror(side: str, snap: Snapshot) -> dict[str, object]:
    """Build the ``{side}_<col>`` audit-mirror entries for one Snapshot side."""
    return {
        f"{side}_{col}": (
            list_or_none(cast(Sequence[object] | None, getattr(snap, col)))
            if col in _MIRROR_LIST_COLUMNS
            else getattr(snap, col)
        )
        for col in CHANGE_LOG_COLUMN_ORDER
    }


_EMPTY_SNAPSHOT: Snapshot = Snapshot()
"""Empty-Snapshot singleton, the default for ``emit_change``'s ``old`` / ``new``."""


_NON_PROPAGATING_CHANGE_KINDS: frozenset[Change.Kind] = frozenset(
    {
        "created",
        "dependency_changed",
        # ``remove_edge`` drives its own cascade from the edges captured before
        # the DELETE; the live SELECT here would miss the removed edge.
        "edge_removed",
        # An annotation edit (note / valence / labels / priority) leaves
        # the dependency structure intact, so it raises no ancestor
        # re-assessment -- unlike the structural ``edge_added``, which
        # cascades here, and ``edge_removed``, which cascades explicitly.
        "edge_annotation_changed",
        "implicit_subs_opened",
        "implicit_subs_closed",
        # ``purge()`` drives its own cascade from a captured edge list, since
        # the row is about to be deleted and the normal cascade SELECT would
        # see nothing. Listing it here also keeps ``cascade=True`` safe if a
        # caller forgets the explicit ``cascade=False``.
        "purged",
    },
)


# Pulled out of ``emit_change`` so the client-supplied-id path can wrap both
# statements in a savepoint and roll them back atomically on a unique-key collision
# (the retry case).
# ``filed`` says whether a chat filed the subject; a subject already gone was filed from
# none, and a stream hears of a gone row anyway.
async def _apply_change(
    conn: Conn,
    *,
    change_id: UUID,
    subject_id: UUID,
    subject_kind: Inquiry.InquiryKind,
    kind: Change.Kind,
    api_key_id: UUID | None,
    actor: Inquiry.Actor,
    caused_by: UUID | None,
    reason: str,
    marginal_cost: Cost,
    cost_delta: Cost,
    old: Snapshot,
    new: Snapshot,
    extra_subscribers: tuple[Inquiry.Actor, ...],
) -> tuple[tuple[Inquiry.Actor, ...], bool]:
    """Run the cost UPDATE and ``change_log`` INSERT; return subscribers and filed."""
    # ``clock_timestamp()`` is the wall clock at this statement, not
    # the transaction-start timestamp ``now()`` returns. Without it,
    # multiple changes in one transaction share a tie-broken
    # timestamp and late-committing transactions can land with a
    # ``created`` earlier than already-observed rows -- breaking
    # ``what_changed_for_me``'s ``since`` cursor semantics.
    # pragma: no mutate start -- Its SQL needs a real database.
    agent_delta = marginal_cost.agent_usd + cost_delta.agent_usd
    resource_delta = marginal_cost.resource_usd + cost_delta.resource_usd
    # pragma: no mutate end
    # Floor guard lives in the WHERE clause so the UPDATE itself
    # is atomic: a delta that would drive either running total
    # negative matches no row, the row stays put, and a caller
    # without an outer transaction cannot leave a negative
    # balance behind before the raise propagates. The presence
    # probe is folded into the same statement via a CTE so a
    # row purged between two statements cannot collapse a
    # floor-refused delta into a silent zero-delta audit emit:
    # Postgres runs all sub-statements of one statement against
    # one snapshot, so ``probe.id`` and ``upd.new_*`` always
    # agree on whether the row was present at evaluation time.
    # The probe takes ``FOR SHARE`` so it serializes against
    # purge's ``FOR UPDATE``: a concurrent purge cannot commit a
    # DELETE between the probe finding the row and the UPDATE
    # touching it, which would otherwise leave ``probe.id``
    # non-NULL while ``upd`` matched nothing -- a phantom
    # zero-delta audit for an already-deleted subject.
    # pragma: no mutate start -- Its SQL needs a real database.
    cost_row = await conn.fetchrow(
        "WITH probe AS ( "
        "    SELECT id FROM inquiries WHERE id = $3 FOR SHARE "
        "), "
        "upd AS ( "
        "    UPDATE inquiries "
        "    SET marginal_cost_agent_usd    = marginal_cost_agent_usd    + $1, "
        "        marginal_cost_resource_usd = marginal_cost_resource_usd + $2, "
        "        modified                   = clock_timestamp() "
        "    WHERE id = $3 "
        "      AND marginal_cost_agent_usd    + $1 >= 0 "
        "      AND marginal_cost_resource_usd + $2 >= 0 "
        "    RETURNING marginal_cost_agent_usd    - $1 AS old_agent, "
        "              marginal_cost_resource_usd - $2 AS old_resource, "
        "              marginal_cost_agent_usd    AS new_agent, "
        "              marginal_cost_resource_usd AS new_resource, "
        "              subscribers AS current_subscribers, "
        "              filed_from_chat IS NOT NULL AS filed "
        ") "
        "SELECT probe.id AS existing_id, "
        "       upd.old_agent, upd.old_resource, "
        "       upd.new_agent, upd.new_resource, "
        "       upd.current_subscribers, upd.filed "
        "FROM probe LEFT JOIN upd ON true",
        agent_delta,
        resource_delta,
        subject_id,
    )
    # pragma: no mutate end
    if cost_row is None:
        # Genuine tombstone: the row was already gone at the
        # statement's snapshot, so the probe matched nothing
        # and the outer SELECT produced no rows. Audit proceeds
        # with zero deltas.
        old_cost = new_cost = Cost()
        subs: tuple[Inquiry.Actor, ...] = ()
        filed = False
    elif cost_row["new_agent"] is None:
        # Row present at snapshot but the floor refused the
        # delta: ``probe.id`` is non-NULL and the LEFT JOIN
        # filled ``upd.*`` with NULLs.
        raise ConflictError(
            f"cost_delta would drive marginal_cost negative; "
            f"agent_delta={agent_delta}, "
            f"resource_delta={resource_delta}",
        )
    else:
        # pragma: no mutate start -- These land in a change_log row only.
        old_cost = Cost(
            agent_usd=from_plain(cost_row["old_agent"], float),
            resource_usd=from_plain(cost_row["old_resource"], float),
        )
        new_cost = Cost(
            agent_usd=from_plain(cost_row["new_agent"], float),
            resource_usd=from_plain(cost_row["new_resource"], float),
        )
        # pragma: no mutate end
        # NULL when the row has never had a subscriber.
        # pragma: no mutate start -- A NULL subscriber list comes from a real database.
        default_subscribers: list[str] = []
        subs = tuple(
            default_subscribers
            if (value := cost_row["current_subscribers"]) is None
            else from_plain(value, list[str]),
        )
        # pragma: no mutate end
        filed = from_plain(cost_row["filed"], bool)
    if extra_subscribers:
        # Update ``seen`` in-loop so duplicates *within*
        # ``extra_subscribers`` are also collapsed.
        seen: set[Inquiry.Actor] = set(subs)
        extras: list[Inquiry.Actor] = []
        for extra in extra_subscribers:
            if extra not in seen:
                seen.add(extra)
                extras.append(extra)
        subs = subs + tuple(extras)
    # Edge-peer presence-equivalence CHECK on change_log requires
    # ``edge_note`` and ``edge_labels`` to be non-NULL whenever
    # their side's ``peer_id`` is non-NULL. The Edge dataclass
    # now lets these store as NULL on the edges table (a
    # cleared annotation), so coerce None to ``""`` / ``[]``
    # only on the audit side, only when peer is present.
    # pragma: no mutate start -- Its SQL needs a real database.
    old_edge_note = (
        "" if old.peer_id is not None and old.edge_note is None else old.edge_note
    )
    old_edge_labels = (
        []
        if old.peer_id is not None and old.edge_labels is None
        else list_or_none(old.edge_labels)
    )
    new_edge_note = (
        "" if new.peer_id is not None and new.edge_note is None else new.edge_note
    )
    new_edge_labels = (
        []
        if new.peer_id is not None and new.edge_labels is None
        else list_or_none(new.edge_labels)
    )
    columns: dict[str, object] = {
        "id": change_id,
        "api_key_id": api_key_id,
        "actor": actor,
        "subject_id": subject_id,
        "subject_kind": subject_kind,
        "kind": kind,
        "caused_by": caused_by,
        "reason": reason,
        "subscribers_snapshot": list(subs),
        "old_peer_id": old.peer_id,
        "old_peer_kind": old.peer_kind,
        "old_peer_edge_kind": old.peer_edge_kind,
        "old_edge_priority": old.edge_priority,
        "old_edge_note": old_edge_note,
        "old_edge_valence": old.edge_valence,
        "old_edge_labels": old_edge_labels,
        # The per-column old_/new_ mirror is DERIVED from
        # CHANGE_LOG_COLUMN_ORDER (see _snapshot_mirror), so a new audited
        # field can't be dropped from the audit INSERT (GSI-01 class). The
        # composite marginal_cost axes come from old_cost/new_cost (not a
        # Snapshot field) and stay explicit.
        **_snapshot_mirror("old", old),
        "old_marginal_cost_agent_usd": old_cost.agent_usd,
        "old_marginal_cost_resource_usd": old_cost.resource_usd,
        "new_peer_id": new.peer_id,
        "new_peer_kind": new.peer_kind,
        "new_peer_edge_kind": new.peer_edge_kind,
        "new_edge_priority": new.edge_priority,
        "new_edge_note": new_edge_note,
        "new_edge_valence": new.edge_valence,
        "new_edge_labels": new_edge_labels,
        **_snapshot_mirror("new", new),
        "new_marginal_cost_agent_usd": new_cost.agent_usd,
        "new_marginal_cost_resource_usd": new_cost.resource_usd,
    }
    col_names = ", ".join(columns)
    placeholders = ", ".join(f"${i + 1}" for i in range(len(columns)))
    await conn.execute(
        vetted_sql(
            "INSERT INTO change_log (",
            col_names,
            ") VALUES (",
            placeholders,
            ")",
        ),
        *columns.values(),
    )
    # pragma: no mutate end
    return subs, filed


class _CascadeAuditMixin(_StoreShared):
    """Change emission, ancestor cascade, and purge for :class:`Store`."""

    async def emit_change(
        self,
        conn: Conn,
        *,
        subject_id: UUID,
        subject_kind: Inquiry.InquiryKind,
        kind: Change.Kind,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor = "system",  # pragma: no mutate -- Lands in change_log only.
        caused_by: UUID | None = None,
        reason: str = "",  # pragma: no mutate -- Lands in change_log only.
        marginal_cost: Cost = _NO_COST,
        cost_delta: Cost = _NO_COST,
        old: Snapshot = _EMPTY_SNAPSHOT,
        new: Snapshot = _EMPTY_SNAPSHOT,
        cascade: bool = True,
        extra_subscribers: tuple[Inquiry.Actor, ...] = (),
    ) -> tuple[UUID, tuple[str, ...]]:
        """Insert one ``change_log`` row; return ``(id, subscribers)``.

        Adds ``marginal_cost`` to the subject's running totals and
        captures the subscriber list at change-emit time, both via a
        single ``UPDATE ... RETURNING``. The captured subscribers land
        on ``change_log.subscribers_snapshot`` and are returned to the
        caller so post-commit notification can route without consulting
        the (possibly-purged) ``inquiries`` row.

        Args:
          conn: Open database connection.
          subject_id: ID of the Inquiry that changed.
          subject_kind: Type of Inquiry (Issue, Belief, Paper, etc).
          kind: Type of change emitted.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user or system making this change.
          caused_by: ID of an earlier change that triggered this one.
          reason: Optional explanation for the change.
          marginal_cost: Cost of resources consumed in this change.
          cost_delta: Change in total accumulated cost.
          old: Pre-change field values.
          new: Post-change field values.
          cascade: Whether to trigger dependent changes.
          extra_subscribers: Additional subscribers to notify beyond the row's
            current list.

        Returns:
          change_id: New ``change_log`` row id.
          subscribers: Tuple of agent ids subscribed at this moment;
            empty when the subject is already purged.

        Idempotency: when the client supplied a key (via the
        ``Idempotency-Key`` contextvar) and a row with that ``change_log.id``
        already exists, the call short-circuits with the original change's
        id and subscribers. Edits take this replay path directly. Submits
        (``kind="created"``) can't: the racer's subject_id differs from the
        committed row's, so the method re-raises ``UniqueViolationError`` to
        let ``_submit_generic`` roll back its tx and re-probe.

        """
        client_change_id = _consume_client_change_id()
        change_id = client_change_id or uuid.uuid4()

        subscribers: tuple[Inquiry.Actor, ...]
        # pragma: no mutate start -- What it passes lands in a change_log row only.
        if client_change_id is None:
            subscribers, filed = await _apply_change(
                conn,
                change_id=change_id,
                subject_id=subject_id,
                subject_kind=subject_kind,
                kind=kind,
                api_key_id=api_key_id,
                actor=actor,
                caused_by=caused_by,
                reason=reason,
                marginal_cost=marginal_cost,
                cost_delta=cost_delta,
                old=old,
                new=new,
                extra_subscribers=extra_subscribers,
            )
        else:
            # Client supplied the id; a second INSERT with the same id
            # (retry after the response was lost) collides on the PK.
            # An explicit savepoint rolls the cost UPDATE back together
            # with the INSERT so the retry returns the original outcome
            # without double-charging cost or re-firing the cascade.
            await conn.execute("SAVEPOINT emit_change")
            try:
                subscribers, filed = await _apply_change(
                    conn,
                    change_id=change_id,
                    subject_id=subject_id,
                    subject_kind=subject_kind,
                    kind=kind,
                    api_key_id=api_key_id,
                    actor=actor,
                    caused_by=caused_by,
                    reason=reason,
                    marginal_cost=marginal_cost,
                    cost_delta=cost_delta,
                    old=old,
                    new=new,
                    extra_subscribers=extra_subscribers,
                )
                # pragma: no mutate end
            except asyncpg.UniqueViolationError as err:
                # Extended protocol, as in ``tx()``'s ROLLBACK and for the same
                # reason (see its docstring): right after the failed INSERT, a
                # misframed simple-query reply would turn this replay into a 500.
                _ = await conn.fetch("ROLLBACK TO SAVEPOINT emit_change")
                # pragma: no mutate start -- Its SQL needs a real database.
                existing = await conn.fetchrow(
                    "SELECT actor, subject_id, kind, subscribers_snapshot "
                    "FROM change_log WHERE id = $1",
                    client_change_id,
                )
                # pragma: no mutate end
                if existing is None:
                    raise
                # ``kind="created"`` is the submit path; the caller
                # ``_submit_on_conn`` mints ``subject_id`` server-side
                # per attempt, so the racer's subject_id always differs
                # from the committed row's. Re-raise so the outer
                # ``tx()`` rolls back the half-written inquiry row and
                # the caller's ``except UniqueViolationError`` re-probes
                # ``change_log`` for the winner's subject_id.
                if kind == "created":
                    raise
                # Edit path. Replay is identified by (actor, subject,
                # kind) matching the original row. Field-level drift
                # (different reason, cost, snapshot) within a matching
                # tuple is silently treated as replay; the
                # originally-committed values win. A genuinely
                # different operation (different subject or kind) is
                # a client bug and 409s.
                # See ``docs/design_idempotency.md``.
                if (
                    existing["actor"] == actor
                    and existing["subject_id"] == subject_id
                    and existing["kind"] == kind
                ):
                    snapshot = from_plain(existing["subscribers_snapshot"], list[str])
                    return client_change_id, tuple(snapshot)
                # pragma: no mutate start -- Only a person reads its message.
                raise ConflictError(
                    f"idempotency_key {client_change_id} already used "
                    "for a different operation",
                ) from err
                # pragma: no mutate end
            else:
                await conn.execute("RELEASE SAVEPOINT emit_change")
        self._buffer_notification(subject_id, filed=filed)
        if cascade and kind not in _NON_PROPAGATING_CHANGE_KINDS:
            # pragma: no mutate start -- What it passes lands in change_log rows only.
            await self._cascade_dependency_changed(
                conn,
                child_id=subject_id,
                child_kind=subject_kind,
                caused_by=change_id,
            )
            # pragma: no mutate end
        return change_id, subscribers

    # STORAGE direction is uniform and never varies: every edge is stored ``from =
    # younger child, to = older parent``. This method's "dependent" endpoint is a
    # SEPARATE, cascade-only concept -- which side gets the ``dependency_changed`` alert
    # -- read from ``EdgeKindPolicy``, not from the storage direction. Do not conflate
    # the two.
    #
    # One rule covers every kind: for each edge touching the changed subject, alert that
    # edge's ``cascade_dependent`` endpoint (from ``EdgeKindPolicy``) -- unless that
    # endpoint IS the subject, which self-suppresses. There is no per-kind branch in the
    # mechanism; kinds differ only in their policy value. Most kinds (provenance,
    # supersession, ``requires``) name the stored ``from`` child as dependent (its state
    # derives from the parent), so a change to the ``to`` parent alerts the ``from``
    # side. ``narrows`` and the ``proves``/``favors`` citations name the ``to`` side
    # dependent instead -- the broader goal rolls up its narrower issues' state, and a
    # cited claim leans on its evidence, so a change to the stored ``from`` child alerts
    # the ``to`` parent -- but both run through the same single rule, not a special
    # case.
    #
    # ``edge_rows`` lets ``purge()`` and ``remove_edge()`` hand in a pre-captured edge
    # list (the subject's edges are about to be deleted, so the live SELECT would miss
    # them). Each row must come from :meth:`_fetch_touching_edges` and carry
    # ``from_id, from_kind, to_id, to_kind, edge_kind, priority, note, valence, labels,
    # peer_subscribed``. Subsequent ancestor hops re-query live via the same helper.
    #
    # Iterative BFS over the dependency DAG: a recursive walk would blow the Python
    # stack on long chains, even though edge acyclicity bounds the visited set. Only
    # subscribed dependents emit a ``dependency_changed`` row (and take the subject
    # lock inside ``emit_change``); unsubscribed intermediate nodes are still traversed
    # with ``cur_cause`` preserved so subscribed ancestors always receive alerts with a
    # valid ``caused_by`` FK.
    async def _cascade_dependency_changed(
        self,
        conn: Conn,
        *,
        child_id: UUID,
        child_kind: Inquiry.InquiryKind,
        caused_by: UUID,
        edge_rows: Sequence[asyncpg.Record] | None = None,
    ) -> None:
        """Emit ancestor re-assessment alerts for subscribed dependents."""
        # Each edge in the walk to a subscribed dependent fires exactly one
        # ``dependency_changed`` row -- including multiple distinct edges from
        # the same parent (e.g. a Belief that both ``proves`` and ``favors``
        # cites the same Artifact gets two events, one per edge). The
        # ``walked`` set keeps the BFS frontier bounded so a parent
        # reachable via N edges doesn't trigger N redundant ancestor
        # re-walks; the per-edge emit is independent.
        walked: set[UUID] = {child_id}
        # ``deque`` gives O(1) ``popleft``; ``list.pop(0)`` was O(n)
        # so a long ancestor chain accidentally turned BFS into O(n²).
        frontier: collections.deque[
            tuple[UUID, Inquiry.InquiryKind, UUID, Sequence[asyncpg.Record] | None]
        ] = collections.deque([(child_id, child_kind, caused_by, edge_rows)])
        while frontier:
            cur_id, cur_kind, cur_cause, cur_edges = frontier.popleft()
            for parent_id, parent_kind, edge, subscribed in await self._parent_edges(
                conn,
                cur_id,
                cur_edges,
            ):
                if subscribed:
                    # ``dependency_changed`` is in ``_NON_PROPAGATING_CHANGE_KINDS``,
                    # so this emit starts no cascade of its own: this walk is it.
                    next_cause, _ = await self.emit_change(
                        conn,
                        actor="librarian",
                        subject_id=parent_id,
                        subject_kind=parent_kind,
                        kind="dependency_changed",
                        caused_by=cur_cause,
                        new=_peer_snapshot(edge, peer_id=cur_id, peer_kind=cur_kind),
                    )
                else:
                    next_cause = cur_cause
                # Queue the parent's ancestors only once per parent,
                # regardless of how many distinct edges led us there.
                if parent_id not in walked:
                    walked.add(parent_id)
                    frontier.append((parent_id, parent_kind, next_cause, None))

    # One query shared by :meth:`_parent_edges`, :meth:`purge_held`, and
    # :meth:`remove_edge` so pre-captured and live hops carry identical columns.
    # Joining ``inquiries`` on the peer endpoint avoids an N+1 query per parent
    # and takes no row locks on unsubscribed ancestors.
    async def _fetch_touching_edges(
        self,
        conn: Conn,
        inquiry_id: UUID,
    ) -> list[asyncpg.Record]:
        """Fetch every edge touching ``inquiry_id`` and whether its peer is subscribed."""
        return await conn.fetch(
            "SELECT e.from_id, e.from_kind, e.to_id, e.to_kind, "
            "e.edge_kind, e.priority, e.note, e.valence, e.labels, "
            "COALESCE(cardinality(peer.subscribers), 0) > 0 AS peer_subscribed "
            "FROM edges e "
            "LEFT JOIN inquiries peer "
            "ON peer.id = CASE WHEN e.from_id = $1 THEN e.to_id ELSE e.from_id END "
            "WHERE e.from_id = $1 OR e.to_id = $1",
            inquiry_id,
        )

    # Reads the :class:`EdgeKindPolicy` registry for the dependent endpoint of each edge
    # kind: ``cascade_dependent="from"`` for provenance / supersession / ``requires``;
    # ``cascade_dependent="to"`` for ``narrows`` and the ``proves`` / ``favors``
    # citations (the cited claim is re-assessed). When ``edge_rows`` is None, queries
    # live; otherwise iterates the caller-supplied list (used by ``purge`` and
    # ``remove_edge`` to capture edges before DELETE removes them).
    #
    # Assumes single-version deployment: a stored ``edge_kind`` outside this Store's
    # :data:`EDGE_POLICIES` raises ``KeyError`` (fail-fast) rather than silently
    # dropping the cascade. A mixed-version cluster that writes kinds an older reader
    # doesn't know would need a read-side guard here; today every writer and reader
    # share one kind set.
    async def _parent_edges(
        self,
        conn: Conn,
        child_id: UUID,
        edge_rows: Sequence[asyncpg.Record] | None,
    ) -> list[tuple[UUID, Inquiry.InquiryKind, asyncpg.Record, bool]]:
        """Resolve every (dependent, dependency_edge, subscribed) touching ``child_id``."""
        if edge_rows is None:
            edge_rows = await self._fetch_touching_edges(conn, child_id)
        out: list[tuple[UUID, Inquiry.InquiryKind, asyncpg.Record, bool]] = []
        for row in edge_rows:
            edge_kind = cast(Edge.Kind, row["edge_kind"])
            policy = EDGE_POLICIES[edge_kind]
            if policy.cascade_dependent == "to":
                dependent_id = row["to_id"]
                assert isinstance(dependent_id, UUID)
                dependent_kind = cast(Inquiry.InquiryKind, row["to_kind"])
            else:
                dependent_id = row["from_id"]
                assert isinstance(dependent_id, UUID)
                dependent_kind = cast(Inquiry.InquiryKind, row["from_kind"])
            # The dependent itself is the row being changed/purged; do
            # not self-alert.
            if dependent_id == child_id:
                continue
            out.append(
                (dependent_id, dependent_kind, row, bool(row["peer_subscribed"])),
            )
        return out

    # Silently no-ops when no buffer is active. Callers that mutate through the
    # documented Store API always wrap in :func:`notify_after_commit`; tests and one-off
    # helpers that drive :meth:`emit_change` directly should not crash on a missing
    # buffer.
    #
    # ``audience`` is set by a write to a session's transcript and names the session's
    # audience: a live stream relays that ping only to a viewer who reads it. A change to
    # the row itself reaches every viewer who reads the row; ``filed`` says whether a
    # chat filed it, and a stream asks of a row so filed.
    def _buffer_notification(
        self,
        subject_id: UUID,
        *,
        audience: str | None = None,
        filed: bool = True,
    ) -> None:
        """Queue a notify payload for post-commit publish."""
        buffer = NOTIFICATION_BUFFER.get()
        if buffer is None:
            return
        buffer.append(
            Notification(
                engine=self.engine,
                subject_id=subject_id,
                audience=audience,
                filed=filed,
            ),
        )

    # Known gap: a keyed retry of a purge that landed is not replayed. It finds the
    # row gone and answers 404. A client can read that 404, after an unanswered
    # first attempt, as done; one idempotency layer for every keyed write closes
    # the gap for every client.
    async def purge(
        self,
        target_id: UUID,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Delete an unowned inquiry, auditing it and every peer edge first.

        Args:
          target_id: Inquiry to delete.
          api_key_id: API key that authorized the purge, if any.
          actor: Identifier recorded as the purge's author.
          reason: Optional explanation for the purge.

        Returns:
          change_id: The ``purged`` change_log row id.

        Raises:
          NotFoundError: No inquiry has ``target_id``.
          ConflictError: The inquiry still has an owner, or is an AccessGroup.

        """
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            row = await conn.fetchrow(
                "SELECT kind, owner FROM inquiries WHERE id = $1 FOR UPDATE",
                target_id,
            )
            if row is None:
                raise NotFoundError("inquiry not found")
            owner = row.get("owner")
            if owner is not None:
                raise ConflictError(
                    f"inquiry is owned by {owner!r}; release its owner before purge",
                )
            return await self.purge_held(
                conn,
                target_id,
                kind=cast(Inquiry.InquiryKind, row["kind"]),
                api_key_id=api_key_id,
                actor=actor,
                reason=reason,
            )

    async def purge_held(
        self,
        conn: Conn,
        target_id: UUID,
        *,
        kind: Inquiry.InquiryKind,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
        reason: str,
    ) -> UUID:
        """Delete a row ``conn``'s transaction holds, auditing it and every edge first.

        The caller has locked the row ``FOR UPDATE`` and decided it may go:
        :meth:`purge` refuses an owned row, while a science chat's delete takes its
        sessions, whose routing name is their owner. Wrap the transaction in
        ``notify_after_commit``.

        The access policy forgets the row's grants in the same transaction
        (``on_purge``), taking its own lock after the caller's row lock, as
        ``on_create`` takes it after a create's. An account change or audience move
        takes the policy's lock before the row's, so either can still deadlock with
        a purge of the same row.

        Args:
          conn: The connection, inside the transaction that locked the row.
          target_id: Inquiry to delete.
          kind: Its kind.
          api_key_id: API key that authorized the purge, if any.
          actor: Identifier recorded as the purge's author.
          reason: Explanation for the purge.

        Returns:
          change_id: The ``purged`` change_log row id.

        Raises:
          ConflictError: The row is an AccessGroup, which is never purged.

        """
        # Grants and memberships the access policy keeps, out of core's sight, may
        # name a group; deleting its row would leave them naming nothing.
        if kind == "AccessGroup":
            raise ConflictError(
                "an AccessGroup is never purged; it is retired by status",
            )
        parent_edges = await self._fetch_touching_edges(conn, target_id)
        # Emit while the row still exists so ``subscribers_snapshot``
        # captures who was watching right before the DELETE.
        cause, _ = await self.emit_change(
            conn,
            api_key_id=api_key_id,
            actor=actor,
            subject_id=target_id,
            subject_kind=kind,
            kind="purged",
            reason=reason,
            cascade=False,
        )
        await self._cascade_dependency_changed(
            conn,
            child_id=target_id,
            child_kind=kind,
            caused_by=cause,
            edge_rows=parent_edges,
        )
        for edge in parent_edges:
            await self._emit_purge_edge_removed(
                conn,
                target_id=target_id,
                target_kind=kind,
                edge=edge,
                caused_by=cause,
                api_key_id=api_key_id,
                actor=actor,
            )
        await self.access_policy.on_purge(
            conn,
            resource=Resource(kind="inquiry", id=str(target_id)),
            actor=actor,
            api_key_id=api_key_id,
        )
        await conn.execute("DELETE FROM inquiries WHERE id = $1", target_id)
        return cause

    async def _emit_purge_edge_removed(
        self,
        conn: Conn,
        *,
        target_id: UUID,
        target_kind: Inquiry.InquiryKind,
        edge: asyncpg.Record,
        caused_by: UUID,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
    ) -> None:
        """Emit the peer-side ``edge_removed`` audit row for a purged subject."""
        if edge["from_id"] == target_id:
            subject_id = edge["to_id"]
            assert isinstance(subject_id, UUID)
            subject_kind = cast(Inquiry.InquiryKind, edge["to_kind"])
        else:
            subject_id = edge["from_id"]
            assert isinstance(subject_id, UUID)
            subject_kind = cast(Inquiry.InquiryKind, edge["from_kind"])
        await self.emit_change(
            conn,
            api_key_id=api_key_id,
            actor=actor,
            subject_id=subject_id,
            subject_kind=subject_kind,
            kind="edge_removed",
            caused_by=caused_by,
            cascade=False,
            old=_peer_snapshot(edge, peer_id=target_id, peer_kind=target_kind),
        )


def _peer_snapshot(
    edge: asyncpg.Record,
    *,
    peer_id: UUID,
    peer_kind: Inquiry.InquiryKind,
) -> Snapshot:
    """Build the peer-side audit snapshot for one stored ``edges`` row."""
    return Snapshot(
        peer_id=peer_id,
        peer_kind=peer_kind,
        peer_edge_kind=cast(Edge.Kind, edge["edge_kind"]),
        edge_priority=cast(Issue.Priority | None, edge["priority"]),
        edge_note=_optional_str(edge["note"]),
        edge_valence=_optional_float(edge["valence"]),
        edge_labels=tuple(
            [] if (labels := edge["labels"]) is None else from_plain(labels, list[str]),
        ),
    )


def _optional_str(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError("Expected value is None or isinstance(value, str).")
    return value


def _optional_float(value: object) -> float | None:
    if value is not None and not isinstance(value, float):
        raise ValueError("Expected value is None or isinstance(value, float).")
    return value
