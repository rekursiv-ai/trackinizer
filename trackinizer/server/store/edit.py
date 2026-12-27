""":class:`_EditMixin` -- per-field and per-list inquiry edits.

Every ``set_X`` setter delegates into :meth:`_set_field` (single editable
column) or :meth:`_mutate_list_field` (list-valued column), which run the
lock -> compare -> validate -> update -> audit -> notify pipeline once.
Cost edits (:meth:`add_cost`, :meth:`set_cost_axis`) route through the same
audited ``marginal_cost`` emit on :class:`_CascadeAuditMixin`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Final, Literal, cast
from uuid import UUID

import json

from treekle import from_plain

import asyncpg

from trackinizer.server.access_policy import Resource, inquiry_read_filter
from trackinizer.server.notify import notify_after_commit, tx
from trackinizer.server.primitives import validate_list_references
from trackinizer.server.projection import fetch_edges, materialize
from trackinizer.server.setter_dispatch import COLUMN_SPECS, NO_HOOKS, RUNTIME_HOOKS
from trackinizer.server.sql_fragments import CLAIM_NEXT_ISSUE_SQL
from trackinizer.server.store.cascade import _CascadeAuditMixin
from trackinizer.server.store.change_id_slot import (
    _consume_client_change_id,
    _peek_client_change_id,
)
from trackinizer.server.values import empty_optional_to_none, vetted_sql
from trackinizer.types.change_log import Change, Snapshot
from trackinizer.types.cost import Cost
from trackinizer.types.errors import ConflictError, NotFoundError
from trackinizer.types.inquiries import Belief, Inquiry, Issue, Paper, is_valid_source


if TYPE_CHECKING:
    from datetime import datetime

    from trackinizer.lib.postgres import Conn
    from trackinizer.server.access_policy import Principal


__all__ = ["_EditMixin"]


_UNGUARDED: Final = object()
"""``_set_field``'s ``expected`` for a blind set, which overwrites any stored value.
A value of its own, since ``None`` expects the column to be unset."""


# ``Snapshot.from_row`` reads a ``change_log`` row, whose columns name a side; the
# Snapshot keeps no side, so either prefix builds the same one.
def _snapshot_field(column: str, value: object) -> Snapshot:
    """Build a typed snapshot containing one dynamically selected field."""
    return Snapshot.from_row({"new_" + column: value}, prefix="new_")


class _EditMixin(_CascadeAuditMixin):
    """Per-field and per-list inquiry edits for :class:`Store`."""

    async def set_title(
        self,
        target_id: UUID,
        value: str,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        if not value.strip():
            # Mirror ``SubmitBase.title`` / ``EditTitle.title``
            # ``min_length=1`` + non-blank validator so a direct Store caller
            # can't blank a required field that the route validates. A
            # whitespace-only title is no title.
            raise ConflictError(
                "title cannot be empty",  # pragma: no mutate[diagnostic-text] -- Clients display this 409 detail; no production code matches its wording.
            )
        return await self._set_field(
            target_id,
            value,
            column="title",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    # ``FOR UPDATE`` is load-bearing: every ``set_X`` reads then decides whether to
    # write; without the lock a concurrent purge or competing edit between the two steps
    # races into a lost-update or a phantom audit row against a deleted subject.
    async def _read_field(
        self,
        conn: Conn,
        target_id: UUID,
        column: str,
        *,
        expected_kinds: frozenset[Inquiry.InquiryKind] | None = None,
    ) -> asyncpg.Record:
        """Read ``<column>, kind`` for one inquiry under a row lock."""
        row = await conn.fetchrow(
            vetted_sql(
                "SELECT ",
                column,
                ", kind FROM inquiries WHERE id = $1 FOR UPDATE",
            ),
            target_id,
        )
        if row is None:
            raise NotFoundError(f"inquiry {target_id} not found")
        if expected_kinds is not None and row["kind"] not in expected_kinds:
            raise ConflictError(
                f"inquiry {target_id} is a {row['kind']}; "
                f"{column} is only valid on {sorted(expected_kinds)}",
            )
        return row

    # Known gap: only a field write that changed something is replayed, because its
    # key is its change row's id. A write that changed nothing writes no row, so a
    # keyed retry of it runs as a new write and overwrites a change made since the
    # first attempt. A client can re-read the field before it resends; one
    # idempotency layer for every keyed write closes the gap.
    async def _replay_field_change(
        self,
        conn: Conn,
        target_id: UUID,
        change_kind: Change.Kind,
        *,
        actor: Inquiry.Actor,
    ) -> UUID | None:
        """Replay a committed field edit before validating its retry body."""
        client_change_id = _peek_client_change_id()
        if client_change_id is None:
            return None
        existing = await conn.fetchrow(
            "SELECT actor, subject_id, kind FROM change_log WHERE id = $1",
            client_change_id,
        )
        if existing is None:
            return None
        # ``ContextVar`` siblings share one mutable consume cursor. A sibling
        # may have consumed the key after this task's probe; only the winner
        # may replay it, while later siblings continue as fresh mutations.
        if _consume_client_change_id() != client_change_id:
            return None
        if (
            existing["actor"] == actor
            and existing["subject_id"] == target_id
            and existing["kind"] == change_kind
        ):
            return client_change_id
        raise ConflictError(
            f"idempotency_key {client_change_id} already used for a different operation",
        )

    # Re-enforces ``ColumnSpec.immutable`` at the root write path so any future setter
    # that bypasses :meth:`_set_field` (admin tools, bulk migrations) still cannot
    # silently mutate immutable columns; the only correction path remains supersession.
    async def _update_field(
        self,
        conn: Conn,
        target_id: UUID,
        column: str,
        value: object,
    ) -> None:
        """UPDATE one inquiries column + bump modified."""
        spec = COLUMN_SPECS[column]
        if spec.immutable:
            raise ConflictError(
                f"{column!r} is immutable; correct by supersession "
                "(submit a fresh row), not in-place edit",
            )
        # The one place "unset is NULL" is enforced for every UPDATE path:
        # _set_field, the list add/remove path, and set_source all funnel
        # here, so a nullable column never stores an empty sentinel
        # regardless of which setter wrote it. Required columns keep their
        # value (their own guards reject empties upstream). A ``min_items``
        # column (``issue_kind``) is exempt: emptying it must hit the DB
        # CHECK (you supersede the row, not blank the field), so an empty
        # value is left to fail rather than collapsed to a passing NULL.
        if not spec.required and spec.min_items == 0:
            value = empty_optional_to_none(value)
        await conn.execute(
            vetted_sql(
                "UPDATE inquiries SET ",
                column,
                " = $1, modified = clock_timestamp() WHERE id = $2",
            ),
            value,
            target_id,
        )

    # Returns ``(change_id, subscribers)`` mirroring :meth:`emit_change` so callers can
    # post-commit notify with the subscriber list captured at change-emit time.
    async def _emit_field_change(
        self,
        conn: Conn,
        target_id: UUID,
        subject_kind: Inquiry.InquiryKind,
        change_kind: Change.Kind,
        old: Snapshot,
        *,
        new: Snapshot,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
        reason: str = "",
        extra_subscribers: tuple[Inquiry.Actor, ...] = (),
        caused_by: UUID | None = None,
    ) -> tuple[UUID, tuple[str, ...]]:
        """Tiny convenience to keep set_X call shape readable."""
        return await self.emit_change(
            conn,
            caused_by=caused_by,
            api_key_id=api_key_id,
            actor=actor,
            subject_id=target_id,
            subject_kind=subject_kind,
            kind=change_kind,
            old=old,
            new=new,
            reason=reason,
            extra_subscribers=extra_subscribers,
        )

    async def set_description(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="description",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def transition_description(
        self,
        target_id: UUID,
        *,
        expected_from: str | None,
        to: str | None,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Compare-and-set description: refuse if current != ``expected_from``.

        An editor saves the whole text, so two people editing one description
        would otherwise each erase the other's edit. Holding the row lock across
        the read of ``description`` and the UPDATE makes the second writer get a
        :class:`ConflictError`; it reads again and decides.

        Args:
          target_id: ID of the row to edit.
          expected_from: The text editing began from, compared exactly; ``None``
            when the description must be unset, which blank text also is.
          to: The new text; ``None`` or blank text clears it.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          change_id: Audit change identifier, or ``None`` for a no-op.

        Raises:
          ConflictError: The current description differs from ``expected_from``.

        """
        return await self._set_field(
            target_id,
            to,
            column="description",
            expected=empty_optional_to_none(expected_from),
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    # The single mutation pipeline that every ``set_X`` setter delegates into. Replaces
    # 15 hand-written copies of the same five-step recipe -- previously every setter
    # independently composed the lock, the dedup, the optional validator, the
    # ``_update_field`` call, the snapshot pair, and the ``_emit_field_change``. One
    # missed step in any of them produced a Disease-C bug. Now each setter is one line
    # that names the column; the pipeline runs from :class:`ColumnSpec` metadata on the
    # dataclass plus the matching :data:`RUNTIME_HOOKS` entry.
    async def _set_field(
        self,
        target_id: UUID,
        value: object,
        *,
        column: str,
        expected: object = _UNGUARDED,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Lock, compare, validate, update, audit, and notify one editable column."""
        spec = COLUMN_SPECS[column]
        if spec.immutable:
            raise ConflictError(
                f"{column!r} is immutable; correct by supersession "
                "(submit a fresh row), not in-place edit",  # pragma: no mutate[diagnostic-text] -- Clients display this 409 detail; no production code matches its wording.
            )
        hooks = RUNTIME_HOOKS.get(column, NO_HOOKS)
        kinds = cast(
            frozenset[Inquiry.InquiryKind] | None,
            spec.applies_to_inquiry_kinds,
        )
        # Unset is one encoding: SQL NULL. Collapse the *normalized* value --
        # the normalizer (``canonical_strs``) drops blanks, so a non-empty
        # input like ``["", "  "]`` becomes empty only after normalization.
        # Collapsing here, after normalize, keeps the no-op dedup and the audit
        # snapshot below in agreement with what ``_update_field`` stores.
        # ``empty_optional_to_none`` leaves a falsy-but-valid scalar
        # (issue_priority 0, belief_confidence 0.0) untouched; required and
        # ``min_items`` columns are exempt so an empty value reaches their
        # guards / DB CHECK instead of collapsing. Closed-set Literal columns
        # (``belief_judgement``, ``paper_venue``) take this collapse for
        # a blank string -- ``""`` is not a valid member, so "blank clears to
        # NULL" is the only sensible reading; the typed setter signature plus
        # wire-layer validation reject ``""`` before it reaches here, so no
        # runtime guard is added for an input the type system already forbids.
        collapsible = not spec.required and spec.min_items == 0
        new_value = None if value is None else hooks.normalize(value)
        if collapsible:
            new_value = empty_optional_to_none(new_value)
        storage_value = hooks.encode(new_value)
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            replay = await self._replay_field_change(
                conn,
                target_id,
                cast(Change.Kind, column),
                actor=actor,
            )
            if replay is not None:
                return replay
            if column == "account":
                await self.access_policy.prepare_account_change(
                    conn,
                    resource=Resource(
                        kind="inquiry",
                        id=str(target_id),
                        account=from_plain(new_value, str),
                    ),
                )
            row = await self._read_field(conn, target_id, column, expected_kinds=kinds)
            replay = await self._replay_field_change(
                conn,
                target_id,
                cast(Change.Kind, column),
                actor=actor,
            )
            if replay is not None:
                return replay
            old_value = hooks.decode_old(row[column])
            # After both replay probes: a resend of a write that landed finds its own
            # value stored, so a guard checked first would refuse it. ``expected`` is
            # as the column stores it, unset as ``None``; a create stores blank text
            # as given, which is unset too. A description runs to megabytes, so the
            # refusal does not quote the values.
            if expected is not _UNGUARDED and expected != (
                empty_optional_to_none(old_value) if collapsible else old_value
            ):
                raise ConflictError(
                    f"{column} transition rejected: "
                    f"the {column} changed since it was read",
                )
            if old_value == new_value:
                return None
            if hooks.validate is not None:
                await hooks.validate(conn, new_value)
            try:
                await self._update_field(conn, target_id, column, storage_value)
            except asyncpg.CheckViolationError as exc:
                raise ConflictError("This value is not valid for this record.") from exc
            if column == "account":
                await self.access_policy.validate(
                    conn,
                    resource=Resource(
                        kind="inquiry",
                        id=str(target_id),
                        account=from_plain(new_value, str),
                    ),
                )
            # ``old_value`` is None when subscribers was unset (NULL); the
            # notify fan-out wants the concrete pre-edit set, so coalesce.
            extra_subs = (
                cast(tuple[Inquiry.Actor, ...], old_value or ())
                if hooks.notify_old_subscribers
                else ()
            )
            change_id, _ = await self._emit_field_change(
                conn,
                target_id,
                cast(Inquiry.InquiryKind, row["kind"]),
                cast(Change.Kind, column),
                _snapshot_field(column, old_value),
                new=_snapshot_field(column, new_value),
                api_key_id=api_key_id,
                actor=actor,
                reason=reason,
                extra_subscribers=extra_subs,
            )
            return change_id

    async def set_owner(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="owner",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def transition_owner(
        self,
        target_id: UUID,
        *,
        expected_from: Inquiry.Actor | None,
        to: Inquiry.Actor | None,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Compare-and-set owner while holding the inquiry row lock.

        Args:
          target_id: Inquiry whose owner should transition.
          expected_from: Owner required before the transition; ``None`` claims
            an unowned inquiry.
          to: New owner; ``None`` releases ownership.
          api_key_id: Authenticated credential recorded in the audit entry.
          actor: Identity recorded in the audit entry.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          change_id: Audit change identifier, or ``None`` for a no-op.

        Raises:
          ConflictError: The current owner differs from ``expected_from``.

        """
        expected_owner = empty_optional_to_none(expected_from)
        new_owner = cast(Inquiry.Actor | None, empty_optional_to_none(to))
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            replay = await self._replay_field_change(
                conn,
                target_id,
                "owner",
                actor=actor,
            )
            if replay is not None:
                return replay
            row = await self._read_field(conn, target_id, "owner")
            replay = await self._replay_field_change(
                conn,
                target_id,
                "owner",
                actor=actor,
            )
            if replay is not None:
                return replay
            current = cast(Inquiry.Actor | None, row["owner"])
            if current != expected_owner:
                raise ConflictError(
                    f"owner transition rejected: expected {expected_owner!r}, "
                    f"found {current!r}",
                )
            if current == new_owner:
                return None
            await self._update_field(conn, target_id, "owner", new_owner)
            change_id, _ = await self._emit_field_change(
                conn,
                target_id,
                cast(Inquiry.InquiryKind, row["kind"]),
                "owner",
                Snapshot(owner=current),
                new=Snapshot(owner=new_owner),
                api_key_id=api_key_id,
                actor=actor,
                reason=reason,
            )
            return change_id

    async def claim_next_issue(
        self,
        *,
        owner: Inquiry.Actor,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
        principal: Principal | None = None,
    ) -> Issue | None:
        """Atomically select and claim the next available Issue for ``owner``.

        Selection and claiming are ONE statement
        (:data:`CLAIM_NEXT_ISSUE_SQL`). A read followed by an owner write
        leaves a window -- seconds wide, with an agent thinking in between --
        in which every caller sees the same unowned row and each silently
        overwrites the last, so N agents duplicate one issue while the rest
        go untouched. Only an Issue ``principal`` may read is a candidate, and
        the claimed Issue's relations name only the rows it may read.

        ``None`` means "nothing claimable right now", NOT "all work is
        finished": an eligible row may simply be locked by another in-flight
        claim, and a later attempt may succeed.

        Retries replay rather than allocating a second issue. The
        ``Idempotency-Key`` names one logical acquisition, so a retry whose
        first attempt committed returns that same issue without a second
        owner change, audit row, or notification.

        Args:
          owner: Identity to record as the new owner.
          api_key_id: Authenticated credential recorded in the audit entry.
          actor: Identity recorded in the audit entry.
          reason: Optional audit context, stored on the change log entry.
          principal: Request reader; None preserves trusted reads.

        Returns:
          issue: The claimed Issue, or ``None`` when nothing is available.

        Raises:
          ConflictError: The idempotency key names a different operation, or
            the replayed issue is no longer active / no longer owned by
            ``owner``.
          NotFoundError: The replayed issue has since been deleted.

        """
        if not owner.strip():
            # Mirror ``ClaimNextIssue.owner``'s min_length=1 + non-blank
            # validator so a direct Store caller can't blank-claim. ``owner``
            # is a nullable column, so a blank string isn't caught by any
            # NOT NULL constraint -- it would silently write '' (not NULL),
            # which permanently excludes the row from every future
            # ``owner IS NULL`` scan. No route or verb can ever reclaim it.
            raise ConflictError("owner cannot be empty")
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            # Serialize overlapping retries OF THIS REQUEST -- not all
            # claimants. Without it, two retries of one key can both miss the
            # other's uncommitted audit row and each allocate an issue, which
            # is exactly the duplication the key exists to prevent.
            request_key = _peek_client_change_id()
            if request_key is not None:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"claim_next_issue:{request_key}",
                )
            # Probe AFTER the lock: probing first lets overlapping retries
            # miss a commit that is still in flight, which matters most when
            # it claimed the last available issue.
            replayed = await self._replay_claim(
                conn,
                owner=owner,
                actor=actor,
                principal=principal,
            )
            if replayed is not None:
                return replayed
            params: list[object] = [owner]
            predicate = inquiry_read_filter(
                "issue.id",
                policy=self.access_policy,
                principal=principal,
                params=params,
            )
            row = await conn.fetchrow(
                CLAIM_NEXT_ISSUE_SQL.format(
                    readable="" if predicate == "TRUE" else f" AND ({predicate})",
                ),
                *params,
            )
            if row is None:
                return None
            claimed_id = cast(UUID, row["id"])
            # The row UPDATE alone is not enough: the audit entry carries the
            # old/new owner snapshot, actor and key attribution, subscriber
            # capture, and the cascade that dependent rows read.
            await self._emit_field_change(
                conn,
                claimed_id,
                cast(Inquiry.InquiryKind, row["kind"]),
                "owner",
                Snapshot(owner=None),
                new=Snapshot(owner=owner),
                api_key_id=api_key_id,
                actor=actor,
                reason=reason,
            )
            outbound, inbound = await fetch_edges(
                conn,
                claimed_id,
                policy=self.access_policy,
                principal=principal,
            )
        issue = materialize(row, {claimed_id: outbound}, {claimed_id: inbound})
        assert isinstance(issue, Issue)
        return issue

    # Unlike :meth:`_replay_field_change` the subject is not known up front --
    # discovering which issue was claimed is the point -- so the audit row supplies it.
    async def _replay_claim(
        self,
        conn: Conn,
        *,
        owner: Inquiry.Actor,
        actor: Inquiry.Actor,
        principal: Principal | None,
    ) -> Issue | None:
        """Return the issue a committed claim under this key already took."""
        client_change_id = _peek_client_change_id()
        if client_change_id is None:
            return None
        existing = await conn.fetchrow(
            "SELECT subject_id, subject_kind, kind, actor, old_owner, new_owner "
            "FROM change_log WHERE id = $1",
            client_change_id,
        )
        if existing is None:
            return None
        # ``ContextVar`` siblings share one consume cursor; only the winner
        # may replay, later siblings continue as fresh acquisitions.
        if _consume_client_change_id() != client_change_id:
            return None
        # The key must name THIS operation: an Issue owner transition from
        # unowned to this owner, by this actor. Anything else is key reuse.
        if not (
            existing["kind"] == "owner"
            and existing["subject_kind"] == "Issue"
            and existing["actor"] == actor
            and existing["old_owner"] is None
            and existing["new_owner"] == owner
        ):
            raise ConflictError(
                f"idempotency_key {client_change_id} already used for a "
                "different operation",
            )
        subject_id = cast(UUID, existing["subject_id"])
        params: list[object] = [subject_id]
        predicate = inquiry_read_filter(
            "inquiries.id",
            policy=self.access_policy,
            principal=principal,
            params=params,
        )
        row = await conn.fetchrow(
            vetted_sql(
                "SELECT * FROM inquiries WHERE id = $1",
                "" if predicate == "TRUE" else f" AND ({predicate})",
            ),
            *params,
        )
        if row is None:
            raise NotFoundError(f"claimed issue {subject_id} no longer exists")
        # Never substitute a different issue: the caller may already be acting
        # on this one, so a changed state is reported rather than papered over.
        if row["status"] != "active" or row["owner"] != owner:
            raise ConflictError(
                f"claimed issue {subject_id} is no longer active and owned by {owner!r}",
            )
        outbound, inbound = await fetch_edges(
            conn,
            subject_id,
            policy=self.access_policy,
            principal=principal,
        )
        issue = materialize(row, {subject_id: outbound}, {subject_id: inbound})
        assert isinstance(issue, Issue)
        return issue

    async def set_account(
        self,
        target_id: UUID,
        value: Inquiry.Actor,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Re-point the row's account to ``value``.

        ``account`` is required (NOT NULL): unlike ``owner`` there is no
        clear-to-NULL path. This setter does NOT itself check that ``value``
        is an active user -- that is an authorization concern enforced at the
        route boundary (``api/edit.py`` via ``auth.assert_account_active``),
        where the authenticated identity and ``users.status`` are in scope.
        The Store guarantees the column stays POPULATED: a blank / whitespace-only
        account is rejected here (the NOT NULL column accepts ``''``, which is not
        a real account), so a direct Store caller cannot blank a required field
        the route validates.

        After the change, in its transaction, the access policy validates the row
        as it now stands, so a refusal rolls the move back.

        Args:
          target_id: ID of the Inquiry to edit.
          value: The new account identifier (non-empty string).
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        Raises:
          ConflictError: ``value`` is empty or whitespace-only, or the access policy
            refuses the row's new state.

        """
        if not value.strip():
            raise ConflictError("account cannot be empty")
        return await self._set_field(
            target_id,
            value,
            column="account",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_status(
        self,
        target_id: UUID,
        value: Inquiry.Status,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="status",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def transition_status(
        self,
        target_id: UUID,
        *,
        expected_from: Inquiry.Status,
        to: Inquiry.Status,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Compare-and-set status: refuse if current ≠ ``expected_from``.

        Same race-class as the OG ``subscribe_self``: the CLI's
        ``close`` / ``done`` / ``wontfix`` / ``invalidate`` commands
        all want "transition this Issue from active to <terminal>",
        but ``set_status`` unconditionally overwrites. Two agents
        racing to close the same Issue both succeed; if one meant
        ``complete`` and one meant ``abandoned``, last writer wins.
        ``transition_status`` holds the row lock across the read of
        ``status`` and the UPDATE, so the second writer sees the
        post-edit state and gets ``ConflictError``.

        Args:
          target_id: ID of the Inquiry to edit.
          expected_from: Current status that must match before transition.
          to: Desired terminal status (complete, stopped, abandoned, or invalid).
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional explanation of the status change.

        Returns:
          result: The UUID | None.

        """
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            replay = await self._replay_field_change(
                conn,
                target_id,
                "status",
                actor=actor,
            )
            if replay is not None:
                return replay
            row = await self._read_field(conn, target_id, "status")
            replay = await self._replay_field_change(
                conn,
                target_id,
                "status",
                actor=actor,
            )
            if replay is not None:
                return replay
            current = cast(Inquiry.Status, row["status"])
            if current != expected_from:
                raise ConflictError(
                    f"status transition rejected: expected {expected_from!r}, "
                    f"found {current!r}",
                )
            if expected_from == to:
                return None
            await self._update_field(conn, target_id, "status", to)
            change_id, _ = await self._emit_field_change(
                conn,
                target_id,
                cast(Inquiry.InquiryKind, row["kind"]),
                "status",
                Snapshot(status=current),
                new=Snapshot(status=to),
                api_key_id=api_key_id,
                actor=actor,
                reason=reason,
            )
            return change_id

    async def set_judgement(
        self,
        target_id: UUID,
        value: Belief.Judgement | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="belief_judgement",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def transition_judgement(
        self,
        target_id: UUID,
        *,
        expected_from: Belief.Judgement | None,
        to: Belief.Judgement | None,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Compare-and-set judgement: refuse if current != ``expected_from``.

        The judgement analogue of :meth:`transition_status`: two
        reviewers racing to record a verdict on the same Belief would
        otherwise silently clobber each other (last writer wins). Holding
        the row lock across the read of ``judgement`` and the UPDATE makes
        the second writer observe the post-edit state and get a
        :class:`ConflictError`.

        Args:
          target_id: ID of the Belief to edit.
          expected_from: Current judgement that must match before transition.
          to: Desired terminal judgement (proved or disproved).
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional explanation of the judgement change.

        Returns:
          result: The UUID | None.

        """
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            replay = await self._replay_field_change(
                conn,
                target_id,
                "belief_judgement",
                actor=actor,
            )
            if replay is not None:
                return replay
            row = await self._read_field(
                conn,
                target_id,
                "belief_judgement",
                expected_kinds=frozenset({"Belief"}),
            )
            replay = await self._replay_field_change(
                conn,
                target_id,
                "belief_judgement",
                actor=actor,
            )
            if replay is not None:
                return replay
            current = cast(Belief.Judgement | None, row["belief_judgement"])
            if current != expected_from:
                raise ConflictError(
                    f"judgement transition rejected: expected {expected_from!r}, "
                    f"found {current!r}",
                )
            if expected_from == to:
                return None
            await self._update_field(conn, target_id, "belief_judgement", to)
            change_id, _ = await self._emit_field_change(
                conn,
                target_id,
                cast(Inquiry.InquiryKind, row["kind"]),
                "belief_judgement",
                Snapshot(belief_judgement=current),
                new=Snapshot(belief_judgement=to),
                api_key_id=api_key_id,
                actor=actor,
                reason=reason,
            )
            return change_id

    async def set_confidence(
        self,
        target_id: UUID,
        value: float | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="belief_confidence",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_issue_kind(
        self,
        target_id: UUID,
        value: Sequence[Issue.Kind] | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        if value is not None and not value:
            raise ConflictError("issue_kind must have at least one entry")
        return await self._set_field(
            target_id,
            value,
            column="issue_kind",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_validation(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="issue_validation",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_priority(
        self,
        target_id: UUID,
        value: Issue.Priority | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="issue_priority",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_outcome(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="experiment_outcome",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_config(
        self,
        target_id: UUID,
        value: dict[str, object] | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="experiment_config",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_app(
        self,
        target_id: UUID,
        value: dict[str, object] | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="app",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def transition_app(
        self,
        target_id: UUID,
        *,
        expected_from: dict[str, object] | None,
        to: dict[str, object] | None,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Compare-and-set a row's ``app``: refuse if current != ``expected_from``.

        The ``app`` analogue of :meth:`transition_judgement`. A writer that changes
        one field of ``app`` writes the whole object, so two writers racing on one
        row -- a lead correcting its verdict while a meter files a patch --
        would otherwise erase each other's field. Holding the row lock across the
        read of ``app`` and the UPDATE makes the second writer observe the first
        one's object and get a :class:`ConflictError`; it reads again and merges.

        Args:
          target_id: ID of the row to edit.
          expected_from: The whole ``app`` that must be current, as JSON; ``None``
            when it must be unset.
          to: The whole new ``app``; ``None`` clears it.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional explanation of the change.

        Returns:
          change_id: Audit change identifier, or ``None`` for a no-op.

        Raises:
          ConflictError: The current ``app`` differs from ``expected_from``, or
            ``to`` breaks the column's check.

        """
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            replay = await self._replay_field_change(
                conn,
                target_id,
                "app",
                actor=actor,
            )
            if replay is not None:
                return replay
            row = await self._read_field(conn, target_id, "app")
            replay = await self._replay_field_change(
                conn,
                target_id,
                "app",
                actor=actor,
            )
            if replay is not None:
                return replay
            current = cast(dict[str, object] | None, row["app"])
            # The objects run to 64 KiB, so the refusal does not quote them.
            if not _same_json(current, expected_from):
                raise ConflictError(
                    "app transition rejected: the app changed since it was read",
                )
            if _same_json(current, to):
                return None
            try:
                await self._update_field(conn, target_id, "app", to)
            except asyncpg.CheckViolationError as exc:
                raise ConflictError(
                    f"check constraint violated: {exc.detail or exc!s}",
                ) from exc
            change_id, _ = await self._emit_field_change(
                conn,
                target_id,
                cast(Inquiry.InquiryKind, row["kind"]),
                "app",
                Snapshot(app=current),
                new=Snapshot(app=to),
                api_key_id=api_key_id,
                actor=actor,
                reason=reason,
            )
            return change_id

    async def set_abstract(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="paper_abstract",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_authors(
        self,
        target_id: UUID,
        value: Sequence[str] | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="paper_authors",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def add_author(
        self,
        target_id: UUID,
        author: str,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically append one author to a Paper's byline.

        Args:
          target_id: ID of the Paper to edit.
          author: Author name to append.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            author,
            column="paper_authors",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=True,
        )

    # The race the OG ``subscribe_self`` fix prevented (GET inquiry → mutate list → POST
    # edit, with two writers clobbering one another) shows up for every multi-valued
    # column: ``subscribers``, ``labels``, ``issue_kind``, ``codechanges``. This driver
    # consolidates the read-lock-decide-update-audit pipeline once; each public
    # ``add_X``/``remove_X`` is one-line delegation.
    async def _mutate_list_field(
        self,
        target_id: UUID,
        item: object,
        *,
        column: str,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
        reason: str = "",
        include: bool,
        validate_item: (Callable[[Conn], Awaitable[None]] | None) = None,
    ) -> UUID | None:
        """Add to or remove from a list-valued column atomically."""
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            return await self._mutate_list_field_on_conn(
                conn,
                target_id,
                item,
                column=column,
                api_key_id=api_key_id,
                actor=actor,
                reason=reason,
                include=include,
                validate_item=validate_item,
            )

    # The shared core of :meth:`_mutate_list_field` (its own tx) and any caller already
    # inside a transaction (e.g. :meth:`_resume_session` applying ``--resume`` rooms).
    # Returns the change id, or ``None`` for an idempotent no-op (add-present / remove-
    # absent).
    async def _mutate_list_field_on_conn(
        self,
        conn: Conn,
        target_id: UUID,
        item: object,
        *,
        column: str,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
        reason: str = "",
        include: bool,
        validate_item: (Callable[[Conn], Awaitable[None]] | None) = None,
    ) -> UUID | None:
        """Atomic add/remove on a list column, on an already-open transaction."""
        spec = COLUMN_SPECS[column]
        hooks = RUNTIME_HOOKS.get(column, NO_HOOKS)
        expected = cast(
            frozenset[Inquiry.InquiryKind] | None,
            spec.applies_to_inquiry_kinds,
        )
        replay = await self._replay_field_change(
            conn,
            target_id,
            cast(Change.Kind, column),
            actor=actor,
        )
        if replay is not None:
            return replay
        row = await self._read_field(conn, target_id, column, expected_kinds=expected)
        replay = await self._replay_field_change(
            conn,
            target_id,
            cast(Change.Kind, column),
            actor=actor,
        )
        if replay is not None:
            return replay
        # ``old_snapshot`` preserves a stored NULL as None for the audit old side
        # (unset vs explicitly-cleared); ``working`` is the collapsed concrete
        # set the add/remove arithmetic operates on. Stay typed-loose for the
        # Snapshot spread below; ``_set_field`` uses the same pattern. Tightening
        # the annotation to a concrete element type makes basedpyright fail to
        # unify against every possible Snapshot field type.
        old_snapshot: object = hooks.decode_old(row[column])
        # Normalize the stored set the same way the new item is normalized, so
        # add/remove membership is consistent: a stored ``"Smith "`` and an added
        # ``"Smith"`` are one byline entry, not two.
        working = cast(
            tuple[object, ...],
            hooks.normalize(tuple(cast(Sequence[object], old_snapshot or ()))),
        )
        normalized = cast(tuple[object, ...], hooks.normalize((item,)))
        if len(normalized) != 1:
            raise ConflictError(f"{column} item must be non-empty")
        normalized_item = normalized[0]
        # A byline (``paper_authors``) is an ordered list where duplicates are
        # significant: add always appends, remove drops only the first match.
        # Every other list column is a canonical set: add is a no-op when
        # present, remove drops every occurrence.
        if not spec.is_byline and include and normalized_item in working:
            return None
        if not include and normalized_item not in working:
            return None
        if validate_item is not None:
            await validate_item(conn)
        # Removing the last item leaves the empty set, which is absence: collapse
        # to None so the audit snapshot matches the NULL that ``_update_field``
        # stores (one encoding of "unset"). A ``min_items`` column
        # (``issue_kind``) is exempt -- the empty set must reach the DB CHECK and
        # raise, not become NULL.
        new_value: object
        if include:
            new_value = (*working, normalized_item)
        else:
            if spec.is_byline:
                # Drop only the first occurrence: a repeated byline name is two
                # distinct contributors, so one removal clears one slot.
                idx = working.index(normalized_item)
                remainder = working[:idx] + working[idx + 1 :]
            else:
                remainder = tuple(x for x in working if x != normalized_item)
            new_value = (
                remainder if spec.min_items > 0 else empty_optional_to_none(remainder)
            )
        try:
            await self._update_field(conn, target_id, column, hooks.encode(new_value))
        except asyncpg.CheckViolationError as exc:
            raise ConflictError("This value is not valid for this record.") from exc
        extra_subs = (
            cast(tuple[Inquiry.Actor, ...], working)
            if hooks.notify_old_subscribers
            else ()
        )
        change_id, _ = await self._emit_field_change(
            conn,
            target_id,
            cast(Inquiry.InquiryKind, row["kind"]),
            cast(Change.Kind, column),
            _snapshot_field(column, old_snapshot),
            new=_snapshot_field(column, new_value),
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            extra_subscribers=extra_subs,
        )
        return change_id

    async def remove_author(
        self,
        target_id: UUID,
        author: str,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically remove one author from a Paper's byline.

        Args:
          target_id: ID of the Paper to edit.
          author: Author name to remove.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            author,
            column="paper_authors",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=False,
        )

    async def set_publication_type(
        self,
        target_id: UUID,
        value: Paper.PublicationType | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="paper_publication_type",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_venue(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="paper_venue",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_subvenue(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="paper_subvenue",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_publish_date(
        self,
        target_id: UUID,
        value: datetime | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="paper_publish_date",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_source(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Edit a :class:`Paper`'s ``source``.

        The one self-describing identifier whose scheme prefix names its kind
        (``arXiv:``, ``doi:``, ``http(s)://``, ``isbn:``, ...).

                Enforces the same ``<scheme>:<rest>`` shape as the create boundary
                (``SubmitPaper``) so the rule holds on both paths; a bare value that
                drops the scheme is a clean ``ConflictError`` (4xx), not a silent write.

        Args:
          target_id: ID of the Paper to edit.
          value: The new source identifier (scheme:value form, or None to clear).
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        if value is not None and value.strip() and not is_valid_source(value):
            raise ConflictError(
                "Enter a URL or an identifier with a prefix, such as arXiv:2405.16391.",
            )
        return await self._set_field(
            target_id,
            value,
            column="paper_source",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_google_scholar_cluster_id(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Edit a :class:`Paper`'s ``google_scholar_cluster_id`` (Scholar data-cid.

        The paper's stable Scholar identity, present when indexed).

                A plain optional identifier -- no scheme validation (unlike ``source``);
                an empty value clears it to NULL through ``_set_field``.

        Args:
          target_id: ID of the Paper to edit.
          value: Google Scholar cluster ID (or None to clear).
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._set_field(
            target_id,
            value,
            column="paper_google_scholar_cluster_id",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_google_scholar_cites_id(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Edit a :class:`Paper`'s ``google_scholar_cites_id`` (Scholar cites_id.

        The cited-by pivot handle, present only once the paper has citations).

                A plain optional identifier -- no scheme validation (unlike ``source``);
                an empty value clears it to NULL through ``_set_field``.

        Args:
          target_id: ID of the Paper to edit.
          value: Google Scholar cites ID (or None to clear).
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._set_field(
            target_id,
            value,
            column="paper_google_scholar_cites_id",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_query(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="websearch_query",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_provider(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="websearch_provider",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_labels(
        self,
        target_id: UUID,
        value: Sequence[str] | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="labels",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_subscribers(
        self,
        target_id: UUID,
        value: Sequence[Inquiry.Actor],
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="subscribers",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def add_subscriber(
        self,
        target_id: UUID,
        subscriber: Inquiry.Actor,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically add ``subscriber`` to ``target_id``'s subscribers.

        ``subscriber`` may differ from ``actor`` (the actor performing
        the change). The self-subscribe convenience is the CLI
        ``trax watch`` verb, which passes ``subscriber=actor``.

        Args:
          target_id: ID of the Inquiry to edit.
          subscriber: Subscriber identifier to add.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            subscriber,
            column="subscribers",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=True,
        )

    async def remove_subscriber(
        self,
        target_id: UUID,
        subscriber: Inquiry.Actor,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically remove ``subscriber`` from ``target_id``'s subscribers.

        Mirrors :meth:`add_subscriber`; ``subscriber`` may differ from
        ``actor``.

        Args:
          target_id: ID of the Inquiry to edit.
          subscriber: Subscriber identifier to remove.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            subscriber,
            column="subscribers",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=False,
        )

    async def add_label(
        self,
        target_id: UUID,
        label: str,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically add one label.

        Args:
          target_id: ID of the Inquiry to edit.
          label: Label string to add.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            label,
            column="labels",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=True,
        )

    async def remove_label(
        self,
        target_id: UUID,
        label: str,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically remove one label.

        Args:
          target_id: ID of the Inquiry to edit.
          label: Label string to remove.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            label,
            column="labels",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=False,
        )

    async def label_held(
        self,
        conn: Conn,
        target_id: UUID,
        label: str,
        *,
        include: bool,
        api_key_id: UUID | None,
        actor: Inquiry.Actor,
    ) -> UUID | None:
        """Add or remove one label inside the caller's transaction, audited.

        :meth:`add_label` and :meth:`remove_label` each open their own; this one
        keeps whatever ``conn``'s transaction already holds, such as a science chat's
        lock, until the edit is written. Wrap the transaction in
        ``notify_after_commit``.

        Args:
          conn: The connection, inside the caller's transaction.
          target_id: ID of the Inquiry to edit.
          label: The label.
          include: Add it; False removes it.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.

        Returns:
          change_id: The change's id; None when the label already stood as asked.

        Raises:
          NotFoundError: No inquiry has ``target_id``.

        """
        return await self._mutate_list_field_on_conn(
            conn,
            target_id,
            label,
            column="labels",
            api_key_id=api_key_id,
            actor=actor,
            include=include,
        )

    async def add_issue_kind(
        self,
        target_id: UUID,
        kind: Issue.Kind,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically add one issue_kind to an Issue's category set.

        Args:
          target_id: ID of the Issue to edit.
          kind: Issue kind to add.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            kind,
            column="issue_kind",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=True,
        )

    async def remove_issue_kind(
        self,
        target_id: UUID,
        kind: Issue.Kind,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically remove one issue_kind.

        Args:
          target_id: ID of the Issue to edit.
          kind: Issue kind to remove.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            kind,
            column="issue_kind",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=False,
        )

    async def add_codechange(
        self,
        target_id: UUID,
        codechange_id: UUID,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically append one CodeChange UUID to an Experiment.

        Validates that ``codechange_id`` is an existing ``CodeChange``
        row (matches submit/set semantics).

        Args:
          target_id: ID of the Experiment to edit.
          codechange_id: UUID of the CodeChange to append.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            codechange_id,
            column="experiment_codechanges",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=True,
            validate_item=lambda conn: validate_list_references(
                conn,
                [codechange_id],
                column="experiment_codechanges",
            ),
        )

    async def remove_codechange(
        self,
        target_id: UUID,
        codechange_id: UUID,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically remove one CodeChange UUID from an Experiment.

        Args:
          target_id: ID of the Experiment to edit.
          codechange_id: UUID of the CodeChange to remove.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            codechange_id,
            column="experiment_codechanges",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=False,
        )

    async def set_codechanges(
        self,
        target_id: UUID,
        value: Sequence[UUID] | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="experiment_codechanges",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_sha(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="codechange_sha",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_url(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="webresult_url",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_cli(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="agentsession_cli",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_cli_session_id(
        self,
        target_id: UUID,
        value: str | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="agentsession_cli_session_id",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_started(
        self,
        target_id: UUID,
        value: datetime | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="agentsession_started",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def set_rooms(
        self,
        target_id: UUID,
        value: Sequence[str] | None,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        return await self._set_field(
            target_id,
            value,
            column="agentsession_rooms",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
        )

    async def add_room(
        self,
        target_id: UUID,
        room: str,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically add one room to a session's membership.

        Args:
          target_id: ID of the AgentSession to edit.
          room: Room identifier to add.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            room,
            column="agentsession_rooms",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=True,
        )

    async def remove_room(
        self,
        target_id: UUID,
        room: str,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Atomically remove one room from a session's membership.

        Args:
          target_id: ID of the AgentSession to edit.
          room: Room identifier to remove.
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional audit context, stored on the change log entry.

        Returns:
          result: The UUID | None.

        """
        return await self._mutate_list_field(
            target_id,
            room,
            column="agentsession_rooms",
            api_key_id=api_key_id,
            actor=actor,
            reason=reason,
            include=False,
        )

    async def add_cost(
        self,
        target_id: UUID,
        delta: Cost,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            replay = await self._replay_field_change(
                conn,
                target_id,
                "marginal_cost",
                actor=actor,
            )
            if replay is not None:
                return replay
            # Lock before the second replay probe. A same-key winner can
            # commit while the first probe is waiting; the lock gives this
            # statement a fresh READ COMMITTED snapshot before the no-op test.
            kind = cast(
                Inquiry.InquiryKind | None,
                await conn.fetchval(
                    "SELECT kind FROM inquiries WHERE id = $1 FOR UPDATE",
                    target_id,
                ),
            )
            if kind is None:
                raise NotFoundError(f"inquiry {target_id} not found")
            replay = await self._replay_field_change(
                conn,
                target_id,
                "marginal_cost",
                actor=actor,
            )
            if replay is not None:
                return replay
            # A zero delta is a no-op for a *known* row: it would write a
            # marginal_cost audit row and cascade ``dependency_changed`` for
            # no actual change. Mirror ``set_cost_axis``'s short-circuit so
            # both cost paths obey one rule.
            if not delta:
                return None
            change_id, _ = await self.emit_change(
                conn,
                api_key_id=api_key_id,
                actor=actor,
                subject_id=target_id,
                subject_kind=kind,
                kind="marginal_cost",
                cost_delta=delta,
                reason=reason,
            )
            return change_id

    async def set_cost_axis(
        self,
        target_id: UUID,
        axis: Literal["agent_usd", "resource_usd"],
        value: float,
        *,
        api_key_id: UUID | None = None,
        actor: Inquiry.Actor,
        reason: str = "",
    ) -> UUID | None:
        """Overwrite one cost axis to ``value``; ``0`` clears it.

        Backs ``PUT`` / ``DELETE`` on ``marginal_cost_*``. Computes the
        signed delta against the current value under a row lock, then routes
        through the same audited ``marginal_cost`` emit as :meth:`add_cost`,
        keeping a single write path for cost. ``emit_change``'s floor guard
        rejects a delta that would drive the total negative.

        Args:
          target_id: ID of the Inquiry to edit.
          axis: Cost axis name (agent_usd for compute, resource_usd for data).
          value: New cost value in USD (0 to clear).
          api_key_id: ID of the API key used for this edit, if any.
          actor: Identifier of the user making this edit.
          reason: Optional explanation for the cost change.

        Returns:
          result: The UUID | None.

        """
        column = f"marginal_cost_{axis}"
        async with notify_after_commit(), self.engine.acquire() as conn, tx(conn):
            replay = await self._replay_field_change(
                conn,
                target_id,
                "marginal_cost",
                actor=actor,
            )
            if replay is not None:
                return replay
            row = await conn.fetchrow(
                vetted_sql(
                    "SELECT kind, ",
                    column,
                    " AS current FROM inquiries WHERE id = $1 FOR UPDATE",
                ),
                target_id,
            )
            if row is None:
                raise NotFoundError("inquiry not found")
            replay = await self._replay_field_change(
                conn,
                target_id,
                "marginal_cost",
                actor=actor,
            )
            if replay is not None:
                return replay
            if value < 0:
                raise ConflictError(f"{axis} cannot be negative")
            delta = Cost(**{axis: value - from_plain(row["current"], float)})
            if not delta:
                return None
            change_id, _ = await self.emit_change(
                conn,
                api_key_id=api_key_id,
                actor=actor,
                subject_id=target_id,
                subject_kind=cast(Inquiry.InquiryKind, row["kind"]),
                kind="marginal_cost",
                cost_delta=delta,
                reason=reason,
            )
            return change_id


# Python's ``==`` holds ``True == 1`` and ``1 == 1.0``, which JSON tells apart, so a
# guard compared that way would let a write through over a value that changed.
def _same_json(left: object, right: object) -> bool:
    """Whether two JSON values are the same value, key order aside."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
