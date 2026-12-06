"""The seam an access-control addon plugs into, and today's rules as its default.

Core asks one policy who may read, write or run a resource, and what a new
resource's grants are. Core never stores grants or groups: an addon that sets
``AddonManifest.access_policy`` keeps them in its own schema. With no such addon
installed, :class:`DefaultPolicy` answers, and every answer is the one the server
gave before the seam existed: roles and session audiences decide, as they always
did, at the call sites that already check them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from treekle import from_plain

from trackinizer.lib.postgres import DatabaseEngine
from trackinizer.server.auth import Role
from trackinizer.server.values import vetted_sql


if TYPE_CHECKING:
    from trackinizer.lib.postgres import Conn


__all__ = [
    "AccessDeniedError",
    "AccessPolicy",
    "Action",
    "ChangePings",
    "DefaultPolicy",
    "Principal",
    "Resource",
    "ResourceKind",
    "inquiry_read_filter",
    "reads_every_row",
]


type ResourceKind = Literal[
    "inquiry",
    "session",
    "canvas",
    "variable",
    "host",
    "terminal",
    "gpu_job",
    "host_job",
    "box",
]
"""Every kind of resource with an owner; a grant is keyed by kind and id."""

type Action = Literal["read", "write", "run"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Principal:
    """Who is asking, as the policy sees them.

    Attributes:
      email: The authenticated account, lowercase.
      role: The server-wide role, already the minimum of user and key.
      groups: The policy's own group ids for this account, computed once per
        request by :meth:`AccessPolicy.groups`; empty under the default policy.
      api_key_id: The API key the request used; ``None`` for a browser session or
        the system.
      reader: How the transcript test reads them, which a row filed from a science
        chat is read by as its chat is; ``None`` reads as a person who holds no
        ``staff`` and belongs to no organisation.

    """

    email: str
    role: Role
    groups: frozenset[str] = frozenset()
    api_key_id: UUID | None = None
    # Derived from who asks, so two principals for one caller compare equal.


@dataclass(frozen=True, slots=True, kw_only=True)
class Resource:
    """One resource a check is about.

    Attributes:
      kind: What the resource is.
      id: Its id as text: a UUID, a ``BIGSERIAL``, or a composite key's parts
        joined by ``/``, so one grant table keys every kind.
      account: The originator the resource is attributed to, when it has one.

    """

    kind: ResourceKind
    id: str
    account: str | None = None


class AccessDeniedError(Exception):
    """The policy refused an action; the route answers 403 with this message."""


class AccessPolicy(Protocol):
    """Who may read, write or run a resource, and what a new one's grants are.

    Where each method runs, and so what it may rely on:

    - ``on_create``, ``validate``, ``on_audience`` and ``on_purge`` run inside the
      store's write transaction, so what they write commits or rolls back with the
      change they follow.
    - ``check`` runs first inside each transaction of the guarded write, before
      ``prepare_account_change`` or ``prepare_audience_change`` and before core
      locks a row, so a refusal rolls the write back and the grant it read cannot
      move before the write commits. It must only read: a lock it took would come
      before the ones those hooks order.
    - ``groups`` runs once per request, outside any transaction.
    """

    async def groups(self, conn: Conn, principal: Principal) -> frozenset[str]:
        """Return the principal's groups; core calls this once per request."""
        ...

    def read_filter(
        self,
        kind: ResourceKind,
        alias: str,
        *,
        params: list[object],
        principal: Principal,
    ) -> str:
        """Return a SQL boolean over ``alias`` that holds for each readable row.

        Readers AND it into their WHERE clauses before pagination. For a session,
        ``session`` is the transcript (its records) and ``inquiry`` is the row,
        both keyed by the session's inquiry UUID. ``session`` is asked of science
        chats alone: ``TRUE`` leaves who reads one, and who posts into one, to core's
        rule; any other answer replaces that rule, and ``check`` with ``write`` on
        the transcript then decides who posts.

        Args:
          kind: The kind of the rows ``alias`` names.
          alias: The SQL alias of the table or subquery holding those rows.
          params: The query's positional parameters; append any the fragment binds.
          principal: The reader, with ``groups`` already filled.

        Returns:
          predicate: A boolean SQL expression, safe to ``AND`` into a WHERE clause.

        """
        ...

    async def check(
        self,
        conn: Conn,
        *,
        principal: Principal,
        resource: Resource,
        action: Action,
    ) -> None:
        """Raise :class:`AccessDeniedError` unless ``principal`` may act on it."""
        ...

    async def chat_reader_groups(
        self,
        conn: Conn,
        *,
        conversation: UUID,
    ) -> dict[str, frozenset[str]]:
        """Return each group a science chat is shared with, reading or writing.

        Core's copy into a chat (``chat_readers``) reads, for each, as no more than
        every member of it surely reads: one holding the groups it maps to.

        Args:
          conn: The caller's connection.
          conversation: The chat's conversation id.

        Returns:
          groups: Each group's id, with the groups every member of it holds.

        """
        ...

    async def on_create(
        self,
        conn: Conn,
        *,
        principal: Principal | None,
        resource: Resource,
    ) -> None:
        """Record a new resource's grants; ``principal`` is ``None`` for the system."""
        ...

    async def prepare_account_change(self, conn: Conn, *, resource: Resource) -> None:
        """Acquire policy locks before core locks the inquiry being reassigned."""
        ...

    async def validate(self, conn: Conn, *, resource: Resource) -> None:
        """Raise ``ConflictError`` when the resource's state breaks an invariant.

        Core calls it after a change to the resource's ``account``, in the same
        transaction, so the change rolls back with the refusal.

        Args:
          conn: The caller's connection, inside its transaction.
          resource: The resource as it stands after the change.

        """
        ...

    async def on_user(self, conn: Conn, *, email: str, role: Role) -> None:
        """Note an account's role, at every ``users`` insert and role change."""
        ...

    async def prepare_audience_change(self, conn: Conn) -> None:
        """Acquire policy locks before core locks the sessions whose audience it moves."""
        ...

    async def on_audience(
        self,
        conn: Conn,
        *,
        principal: Principal | None,
        resource: Resource,
    ) -> None:
        """Note who now reads a session's transcript.

        Core calls it after a session's audience changes, in the same transaction:
        a hide or a show by its owner, a private resume, a chat made ``staff``; and
        after a science chat's share is made, stopped, or let write or not, naming
        the chat's head session.

        Args:
          conn: The caller's connection, inside its transaction.
          principal: Who changed it; ``None`` for the system.
          resource: The transcript: kind ``session``, the session's id, its account.

        """
        ...

    async def on_purge(
        self,
        conn: Conn,
        *,
        resource: Resource,
        actor: str,
        api_key_id: UUID | None,
    ) -> None:
        """Forget every grant a purged resource's id keys, whatever its kind.

        Core calls it while the row still stands, in the purge's transaction, so a
        refusal keeps the row; a grant that outlived its row would name nothing.

        Args:
          conn: The caller's connection, inside its transaction.
          resource: The resource being purged.
          actor: Who the purge names.
          api_key_id: The API key the purge used; ``None`` for none.

        """
        ...


def reads_every_row(
    policy: AccessPolicy,
    kind: ResourceKind,
    *,
    principal: Principal,
) -> bool:
    """Say whether ``policy``'s filter of ``kind`` for ``principal`` is ``TRUE``."""
    return policy.read_filter(kind, "t", params=[], principal=principal) == "TRUE"


def inquiry_read_filter(
    reference: str,
    *,
    policy: AccessPolicy | None,
    principal: Principal | None,
    params: list[object],
) -> str:
    """Gate a qualified inquiry-id SQL expression by its current row's visibility.

    Args:
      reference: Trusted, qualified SQL expression naming an inquiry UUID.
      policy: Deployment policy; None preserves trusted internal reads.
      principal: Request reader; None preserves trusted internal reads.
      params: Positional bindings extended by the policy.

    Returns:
      predicate: TRUE for unrestricted reads, otherwise a correlated EXISTS.

    """
    if policy is None or principal is None:
        return "TRUE"
    predicate = policy.read_filter(
        "inquiry",
        "readable_inquiry",
        params=params,
        principal=principal,
    )
    # The chat test above leaves no ``TRUE`` here; the export, which strips it, does.
    if predicate == "TRUE":  # pragma: no cover  # pragma: no mutate -- Export-only.
        return predicate
    return vetted_sql(
        "EXISTS (SELECT 1 FROM inquiries readable_inquiry WHERE readable_inquiry.id = ",
        reference,
        " AND (",
        predicate,
        "))",
    )


@dataclass(slots=True, kw_only=True)
class ChangePings:
    """Which changes a live stream tells its viewer of.

    A change's ping names its inquiry, and the viewer hears of it when they read the
    row as it stands (:func:`inquiry_read_filter`), or when the row is gone: a purge
    leaves no grant to ask, and a page showing the row must drop it. A row no chat
    filed, under a policy whose filter holds for every row, is read by every viewer,
    so its ping is heard without asking. A write to a
    session's transcript names the session's audience too, and ``transcripts`` says
    whether the viewer reads that transcript. Each row's answer is asked of the
    database once and kept for ``keep_sec``, so a grant moved while the stream is open
    is heard within ``keep_sec``.

    Attributes:
      engine: The database the answers are asked of.
      policy: The deployment's access policy.
      principal: The stream's viewer, as the request that opened it found them.
      transcripts: Whether the viewer hears of a write to a session's transcript,
        given the session and the audience its ping names.
      keep_sec: How long a row's answer is kept.
      most_kept: How many answers are kept before every one is asked afresh.

    """

    engine: DatabaseEngine
    policy: AccessPolicy
    principal: Principal
    transcripts: Callable[[UUID, str], Awaitable[bool]]
    keep_sec: float = 30.0
    most_kept: int = 4_096
    _kept: dict[UUID, tuple[float, bool]] = field(default_factory=dict, init=False)

    async def hears(self, subject_id: UUID, audience: str | None, filed: bool) -> bool:
        """Say whether the viewer hears of a change to an inquiry.

        Args:
          subject_id: The inquiry that changed.
          audience: For a write to a session's transcript, the audience its ping
            names; ``None`` for a change to the row.
          filed: Whether a chat may have filed the row; False only when its ping
            says no chat did.

        Returns:
          heard: True when the viewer reads what changed.

        """
        if audience is not None:
            return await self.transcripts(subject_id, audience)
        # ``inquiry_read_filter`` adds only the chat filing test to the policy's
        # filter; a term added there must be added here, or this opens what it hides.
        if not filed and reads_every_row(
            self.policy,
            "inquiry",
            principal=self.principal,
        ):
            return True
        now = monotonic()
        kept = self._kept.get(subject_id)
        if kept is not None and now - kept[0] < self.keep_sec:
            return kept[1]
        params: list[object] = [subject_id]
        readable = inquiry_read_filter(
            "$1::uuid",
            policy=self.policy,
            principal=self.principal,
            params=params,
        )
        async with self.engine.acquire() as conn:
            heard = from_plain(
                await conn.fetchval(
                    vetted_sql(
                        "SELECT NOT EXISTS (SELECT 1 FROM inquiries WHERE id = $1::uuid) "
                        "OR ",
                        readable,
                    ),
                    *params,
                ),
                bool,
            )
        if len(self._kept) >= self.most_kept:
            self._kept.clear()
        self._kept[subject_id] = (now, heard)
        return heard


@dataclass(frozen=True, slots=True, kw_only=True)
class DefaultPolicy:
    """Today's rules: roles and audiences decide where they already did."""

    async def groups(self, conn: Conn, principal: Principal) -> frozenset[str]:
        """Return no groups: the default policy keeps none."""
        del conn, principal
        return frozenset[str]()

    def read_filter(
        self,
        kind: ResourceKind,
        alias: str,
        *,
        params: list[object],
        principal: Principal,
    ) -> str:
        """Return ``TRUE``: audiences and core's chat rule, not this seam, decide."""
        del kind, alias, params, principal
        return "TRUE"

    async def check(
        self,
        conn: Conn,
        *,
        principal: Principal,
        resource: Resource,
        action: Action,
    ) -> None:
        """Allow: the route's role and audience guards decide by default."""
        del conn, principal, resource, action

    async def chat_reader_groups(
        self,
        conn: Conn,
        *,
        conversation: UUID,
    ) -> dict[str, frozenset[str]]:
        """Return none: the default policy keeps no groups to share a chat with."""
        del conn, conversation
        return {}

    async def on_create(
        self,
        conn: Conn,
        *,
        principal: Principal | None,
        resource: Resource,
    ) -> None:
        """Record nothing: the default policy keeps no grants."""
        del conn, principal, resource

    async def prepare_account_change(self, conn: Conn, *, resource: Resource) -> None:
        """Acquire no locks: the default policy keeps no mutable grants."""
        del conn, resource

    async def validate(self, conn: Conn, *, resource: Resource) -> None:
        """Accept every state: the default policy holds no invariants."""
        del conn, resource

    async def on_user(self, conn: Conn, *, email: str, role: Role) -> None:
        """Note nothing: the default policy keeps no memberships."""
        del conn, email, role

    async def prepare_audience_change(self, conn: Conn) -> None:
        """Acquire no locks: the default policy keeps no mutable grants."""
        del conn

    async def on_audience(
        self,
        conn: Conn,
        *,
        principal: Principal | None,
        resource: Resource,
    ) -> None:
        """Note nothing: audiences, not grants, decide reads by default."""
        del conn, principal, resource

    async def on_purge(
        self,
        conn: Conn,
        *,
        resource: Resource,
        actor: str,
        api_key_id: UUID | None,
    ) -> None:
        """Forget nothing: the default policy keeps no grants."""
        del conn, resource, actor, api_key_id
