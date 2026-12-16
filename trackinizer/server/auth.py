"""Authentication: secret hashing, bearer tokens, session cookies, bootstrap.

Two credential flows share one :class:`AuthIdentity` dataclass so route
handlers never branch on credential type: bearer tokens (host clients)
and Google-OAuth browser session cookies (interactive users).

The pieces:

* :class:`AuthIdentity` -- the principal injected by ``current_user``.
  ``api_key_id`` is ``None`` for session-authed requests, a real id for
  bearer requests.
* :func:`hash_secret` / :func:`verify_secret` -- secret hashing via stdlib
  :func:`hashlib.scrypt`, chosen to avoid a new dependency. The encoded
  hash carries its own parameters: ``scrypt$n$r$p$saltB64$keyB64``.
* :func:`current_user` -- the FastAPI dependency. Bearer header wins;
  otherwise the signed session cookie. 401 on no/bad credential or
  disabled user; 409 when a browser page's ``X-Page-Account`` names another
  account than its session's (:data:`PAGE_ACCOUNT_HEADER`), or its stream's
  ``page_user`` another user id (:data:`PAGE_USER_PARAM`); 403 for a key a start
  minted for an agent process on any route its process does not call
  (``wire_process_keys.PROCESS_KEY_ROUTES``).
* :func:`allowlist_match` -- matches an email against the allowlist for
  the OAuth callback; literal match wins over a ``*@domain`` wildcard.
* :func:`bootstrap_admin` -- seeds the first admin when ``users`` is empty.
* :func:`require_role` -- per-route minimum-role enforcement.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Final, Literal, Protocol, cast

import base64
import functools
import hashlib
import logging
import os
import secrets
import time
import uuid

from fastapi import Depends, HTTPException, Request

from trackinizer.lib.userdirs import data_dir
from trackinizer.server.api._origin import require_own_page_write
from trackinizer.server.audience import key_audiences, person_audiences
from trackinizer.server.notify import tx
from trackinizer.server.route_iter import matched_route_path
from trackinizer.server.session import read_session_cookie
from trackinizer.server.values import vetted_sql
from trackinizer.wire.audience import AUDIENCES, OPEN, PRIVATE
from trackinizer.wire.wire_daemon import CREDENTIAL_PREFIX, ENROLLMENT_PREFIX
from trackinizer.wire.wire_job import BOX_CREDENTIAL_PREFIX
from trackinizer.wire.wire_process_keys import (
    PROCESS_KEY_ROUTES,
    RECORD_WRITE_ROUTES,
    RECORDS_ROUTES,
    WEBSOCKET,
)
from trackinizer.wire.wire_service_accounts import is_service_address


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from asyncpg import Record
    from starlette.requests import HTTPConnection

    from trackinizer.lib.postgres import Conn, DatabaseEngine


logger = logging.getLogger(__name__)


__all__ = [
    "BOOTSTRAP_ADMIN_ENV",
    "BOOTSTRAP_TOKEN_FILE_ENV",
    "PAGE_ACCOUNT_HEADER",
    "PAGE_USER_PARAM",
    "PROCESS_KEY_PREFIX",
    "PROCESS_KEY_SESSION_SQL",
    "PROCESS_KEY_SQL",
    "ROLE_ORDER",
    "TOKEN_PREFIX_LEN",
    "AudienceCeilingError",
    "AuthIdentity",
    "ProcessKey",
    "Role",
    "RoleCeilingError",
    "UserObserver",
    "UserStatus",
    "allowlist_match",
    "bootstrap_admin",
    "create_api_key",
    "current_human",
    "current_user",
    "effective_role",
    "end_session",
    "extract_bearer",
    "generate_token",
    "hash_secret",
    "key_within_caller",
    "list_api_keys",
    "live_process_keys",
    "lookup_user_by_id",
    "mint_open_into",
    "process_key_minted",
    "process_key_name",
    "publish_token_file",
    "request_user",
    "require_role",
    "revoke_api_key",
    "revoke_host_login_keys",
    "revoke_host_process_keys",
    "revoke_process_key",
    "seed_no_auth_user",
    "set_api_key_role",
    "stage_token_file",
    "verify_secret",
]


# ``scrypt`` cost: ~50ms per hash, within the OWASP 2023 minimum. Encoded
# into every hash so a future bump rotates per-row, leaving old rows valid.
_SCRYPT_N: Final[int] = 2**14
_SCRYPT_R: Final[int] = 8
_SCRYPT_P: Final[int] = 1

# Entropy bytes in a freshly minted secret; 32 gives ~43 base64 chars.
# The ``trax_`` prefix tags leaked tokens so they're greppable in logs.
_TOKEN_BYTES: int = 32  # house-ignore[globals] -- Token entropy size (security parameter), shared by 2 call sites.

# Visible prefix stored per api_keys row. Drives UI display and scopes
# scrypt-verify to the rows sharing that prefix.
TOKEN_PREFIX_LEN: Final[int] = 12

PAGE_ACCOUNT_HEADER: Final[str] = "X-Page-Account"
"""The header a browser page sends with the email of the account it was read as."""

PAGE_USER_PARAM: Final[str] = "page_user"
"""The query parameter a browser page's stream sends with the id of the user it was read as.

An ``EventSource`` cannot send a header, and an id keeps the email out of URLs and logs.
"""

PROCESS_KEY_PREFIX: Final = "agent process "
"""How the name of every key minted for an agent process starts: its id follows, then
the session it was started for (:func:`process_key_name`)."""

_FOR_SESSION: Final = " for session "
"""What stands between a process key's process and its session in its name."""

# Older servers refuse the whole enrollment namespace instead of accepting a new
# foreground key as an unrestricted account credential on downgrade.
_FOREGROUND_BEARER: Final = f"{ENROLLMENT_PREFIX}run_"

PROCESS_KEY_SQL: Final = (
    f"(starts_with(credential.name, '{PROCESS_KEY_PREFIX}') AND "
    f"(credential.host_id IS NOT NULL OR "
    f"starts_with(credential.prefix, '{_FOREGROUND_BEARER}')))"
)
"""True of a key Trackinizer minted for a process, never of a user-chosen name alone."""

PROCESS_KEY_SESSION_SQL: Final = (
    f"NULLIF(split_part(credential.name, '{_FOR_SESSION}', 2), '')"
)
"""The session an ``api_keys`` row, read as ``credential``, that :data:`PROCESS_KEY_SQL`
is true of was minted for, as text, read from its name as :class:`ProcessKey` reads
it; NULL for a key minted before keys named their session."""

BOOTSTRAP_ADMIN_ENV: Final[str] = "TRACKINIZER_BOOTSTRAP_ADMIN"
BOOTSTRAP_TOKEN_FILE_ENV: Final[str] = "TRACKINIZER_BOOTSTRAP_TOKEN_FILE"  # noqa: S105 -- env-var name, not a credential.

# Throttle for ``last_used_at`` writes. Without it, a hot key (e.g. a CI
# bot) serializes every request on one row lock just to refresh a timestamp
# the UI shows at minute granularity. Each Store caps the write to one per
# key per interval. The entry cap bounds memory under a flood of distinct
# keys, evicting the oldest tracked entry when full.
LAST_USED_BUMP_INTERVAL_SEC: float = 60.0  # house-ignore[globals] -- Shared default consumed by store/core.py; threading would cross the module boundary.
LAST_USED_BUMPED_AT_MAX_ENTRIES: int = 10_000  # house-ignore[globals] -- Shared default consumed by store/core.py; threading would cross the module boundary.

# Lifetime of a verified bearer result. scrypt is deliberately ~30ms
# (:data:`_SCRYPT_N`), which is correct for a login form and ruinous for an
# API key replayed on every request: it made auth 30ms of a 32ms request and
# capped the server at ~110 req/s regardless of core count. Caching the
# *verified* result collapses the repeat cost to a dict probe.
#
# The TTL is the revocation lag: a revoked key or disabled user keeps working
# until its entry expires. 60s matches the ``last_used_at`` interval above, so
# an expiry also re-runs the bump and neither clock needs the other.
VERIFIED_BEARER_TTL_SEC: float = 60.0  # house-ignore[globals] -- Shared default consumed by store/core.py; threading would cross the module boundary.
VERIFIED_BEARER_MAX_ENTRIES: int = 10_000  # house-ignore[globals] -- Shared default consumed by store/core.py; threading would cross the module boundary.
# Module-level so tests can monkeypatch the throttle's clock.
monotonic_clock = time.monotonic


type Role = Literal["viewer", "writer", "admin"]
type UserStatus = Literal["active", "disabled"]


# Weakest-to-strongest so role comparison is an index lookup. Viewers
# read, writers mutate, admins manage users.
ROLE_ORDER: Final[tuple[Role, ...]] = ("viewer", "writer", "admin")


class RoleCeilingError(Exception):
    """Requested role exceeds the caller's effective ceiling.

    Raised when a caller tries to mint or promote a key above the weaker of
    their user role and the credential they presented; the routes turn it
    into a 403 so a writer can never grant admin and a scoped-down key can
    never self-escalate.
    """


class AudienceCeilingError(Exception):
    """The requested pin exceeds what the minting caller opens into.

    Raised when a caller mints a key pinned to open into an audience the caller cannot
    open; the route turns it into a 403 so a key can never be handed more than its
    minter holds.
    """


def effective_role(user_role: Role, key_role: Role) -> Role:
    """Return the weaker of the user's role and the key's role ceiling.

    A bearer request is authorized at the minimum of the user's standing
    role and the presented key's ceiling. Session-authed requests carry no
    key, so that path just passes the user role through.

    Args:
      user_role: User's persistent role (viewer/writer/admin).
      key_role: API key's role ceiling (may differ from user's role).

    Returns:
      result: Minimum of the two roles per ROLE_ORDER (most restrictive).

    """
    return ROLE_ORDER[min(ROLE_ORDER.index(user_role), ROLE_ORDER.index(key_role))]


# Synthetic identity returned under ``--no-auth``. Fixed UUID so audit rows
# across runs share a key; the email is obviously fake.
_NO_AUTH_USER_ID: uuid.UUID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_NO_AUTH_EMAIL: Final[str] = "no-auth@localhost"


@dataclass(frozen=True, slots=True, kw_only=True)
class ProcessKey:
    """What a key a start minted for an agent process is for, read from its row.

    Attributes:
      process_id: The process it was minted for.
      session_id: The session that process was started for; ``None`` for a key
        minted before keys named their session, which acts for none.
      host_id: The daemon's host, or ``None`` for a foreground record key.

    """

    process_id: uuid.UUID
    session_id: uuid.UUID | None
    host_id: uuid.UUID | None


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthIdentity:
    """The authenticated principal for one request.

    Attributes:
      user_id: ``users.id`` of the resolved principal.
      api_key_id: ``api_keys.id`` of the credential used, or ``None`` for a
        session-cookie request. Stamped onto ``change_log.api_key_id``, so a
        NULL there marks a session-authed write.
      email: Principal's email; the human-readable identity.
      role: ``viewer`` / ``writer`` / ``admin``.
      read_audiences: Audiences whose session transcripts this credential may read:
        its owner's.
      open_audiences: Audiences it may open a session into: its owner's, or the
        key's pin when the owner still holds it.
      pinned_audience: The audience the key is pinned to open into, or ``None``. A pin
        the owner no longer holds leaves ``open_audiences`` empty.
      hosted_domain: Google's ``hd`` claim from the principal's last login, which
        makes them a member of their email domain's organisation; ``None`` for
        none.
      process: The process and session of a key a start minted for an agent
        process (:data:`PROCESS_KEY_SQL`), which reaches only the routes that
        process calls; ``None`` for any other credential.

    """

    user_id: uuid.UUID
    api_key_id: uuid.UUID | None
    email: str
    role: Role
    read_audiences: frozenset[str] = frozenset({OPEN, PRIVATE})
    open_audiences: frozenset[str] = frozenset({OPEN, PRIVATE})
    pinned_audience: str | None = None
    hosted_domain: str | None = None
    process: ProcessKey | None = None


def hash_secret(secret: str) -> str:
    """Hash a plaintext secret with scrypt and a random salt.

    Returns a self-describing ``scrypt$n$r$p$saltB64$keyB64`` string. The
    cost parameters are baked in per-row so a future bump rolls forward
    without invalidating old hashes; :func:`verify_secret` reads them back.

    Args:
      secret: Plaintext API key secret or password to hash.

    Returns:
      result: Self-describing scrypt hash with embedded parameters and salt.

    """
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}"
        f"${_b64encode(salt)}${_b64encode(key)}"
    )


def verify_secret(secret: str, encoded: str) -> bool:
    """Constant-time check of ``secret`` against a :func:`hash_secret` output.

    Returns ``True`` only when ``secret`` reproduces the stored key under the
    encoded parameters. A malformed ``encoded`` returns ``False`` rather than
    raising, so a corrupted row can't crash the auth middleware.

    Args:
      secret: Plaintext secret to verify.
      encoded: Hash from :func:`hash_secret` (format: ``scrypt$...$...``).

    Returns:
      result: True if the secret matches; False if malformed or mismatched.

    """
    parts = encoded.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = _b64decode(parts[4])
        expected = _b64decode(parts[5])
    except ValueError:
        return False
    if n < 2 or n > 2**20 or n & (n - 1) != 0 or r < 1 or r > 128 or p < 1 or p > 128:
        return False
    try:
        candidate = hashlib.scrypt(
            secret.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
    except ValueError:
        return False
    return secrets.compare_digest(candidate, expected)


def generate_token() -> tuple[str, str]:
    """Mint a fresh API-key secret and its stored prefix.

    Returns ``(secret, prefix)``. The secret is the full plaintext token,
    shown to the user once and never stored. The prefix is its first
    :data:`TOKEN_PREFIX_LEN` chars, persisted for display and lookup scoping.

    Returns:
      result: Tuple of (full_secret, prefix_for_storage); secret shown once.

    """
    secret = "trax_" + secrets.token_urlsafe(_TOKEN_BYTES)
    # A host or campaign-box credential starts ``trax_machine_`` or
    # ``trax_gpubox_``; an API key that did would be mistaken for one by
    # ``current_user``'s early 401. Odds 2^-48 per mint.
    while secret.startswith((CREDENTIAL_PREFIX, BOX_CREDENTIAL_PREFIX)):
        secret = "trax_" + secrets.token_urlsafe(_TOKEN_BYTES)
    return secret, secret[:TOKEN_PREFIX_LEN]


async def current_user(request: Request) -> AuthIdentity:
    """FastAPI dependency resolving the principal of an HTTP request; see :func:`request_user`."""
    return await request_user(request)


# A separate function, not a wider ``current_user``: FastAPI injects a dependency's
# parameter only when its annotation resolves at runtime, and ruff moves a type used
# only in annotations under ``TYPE_CHECKING``, which would turn ``request`` into a
# required query parameter and answer 422 for every route.
async def request_user(request: HTTPConnection) -> AuthIdentity:
    """Resolve the bearer-token or session-cookie principal of a request or WebSocket.

    Tries the ``Authorization: Bearer`` header first, then the signed
    ``trackinizer_session`` cookie, else raises 401. Bearer wins when both
    are present so an operator with a live browser session and a token in a
    curl wrapper sees the token's identity; the audit row records the
    credential actually presented.

    A session cookie on a request that changes state (any method but ``GET``,
    ``HEAD`` and ``OPTIONS``) must come from this server's own pages
    (:func:`~trackinizer.server.api._origin.require_own_page_write`), else 403:
    the browser sends the cookie with any same-site page's form, so every write
    a cookie authenticates is guarded here, once, whatever its route. A bearer
    is never sent by a browser on its own, so it needs no such check.

    A key a start minted for an agent process reaches only the routes that process
    calls (``wire_process_keys.PROCESS_KEY_ROUTES``), and a route listed for its tree
    only for the session its process was started for and the sessions its agents
    spawned (:func:`process_reaches`): anything else is 403 here, before the route's
    own code acts on it.

    ``request.app.state.store`` must hold the live :class:`Store` (it owns the
    engine and the ``last_used_at`` throttle). Raises 401 when no credential
    is present, or the credential is unknown, revoked, or owned by a disabled
    user.

    Args:
      request: The request or WebSocket (contains headers, cookies, app.state).

    Returns:
      identity: Resolved AuthIdentity with user_id, role, email, and key_id.

    """
    # ``--no-auth`` collapses the resolver to a synthetic admin -- demo mode
    # only. Tests that skip the lifespan leave ``config`` unset and fall
    # through to the bearer / session paths.
    state = cast("_AppLike", request.app).state
    config = _config(state)
    if config is not None and config.auth_disabled:
        return AuthIdentity(
            user_id=_NO_AUTH_USER_ID,
            api_key_id=None,
            email=_NO_AUTH_EMAIL,
            role="admin",
            read_audiences=AUDIENCES,
            open_audiences=AUDIENCES,
        )
    # Unset staff patterns, or a test that skipped the lifespan, make nobody staff.
    staff = () if config is None else config.staff
    # The Store carries the per-process ``last_used_at`` throttle.
    store = state.store
    bearer = extract_bearer(request)
    # A host credential, enrollment token or campaign-box credential is not a user
    # credential: refuse it before any lookup, with the answer an unknown bearer gets.
    if (
        bearer is not None
        and bearer.startswith(
            (CREDENTIAL_PREFIX, ENROLLMENT_PREFIX, BOX_CREDENTIAL_PREFIX),
        )
        and not bearer.startswith(_FOREGROUND_BEARER)
    ):
        raise HTTPException(status_code=401, detail="invalid bearer token")
    if bearer is not None:
        identity = await _resolve_identity(
            store,
            bearer,
            staff=staff,
            request_id=str(getattr(request.state, "request_id", "")),
        )
        if identity is None:
            raise HTTPException(status_code=401, detail="invalid bearer token")
        await _require_process_route(request, identity, store=store)
        return identity
    session = _try_read_session(request)
    if session is not None:
        require_own_page_write(request)
        identity = await _resolve_session_identity(store.engine, *session, staff=staff)
        if identity is not None:
            _refuse_another_page(request, identity)
            return identity
    raise HTTPException(status_code=401, detail="not authenticated")


async def process_reaches(
    store: _StoreLike,
    *,
    process: ProcessKey,
    session_id: uuid.UUID,
) -> bool:
    """Return whether a process key acts for ``session_id``.

    It acts for the session its process was started for, and each session an agent
    of that session spawned, at any depth; a key that names no session, for none.

    Args:
      store: Reads the ``produced_by`` edges between sessions.
      process: What the key was minted for.
      session_id: The session a request names.

    Returns:
      reaches: Whether the key may act for it.

    """
    own = process.session_id
    return own is not None and (
        session_id == own or await store.is_spawned_below(session_id, root=own)
    )


def extract_bearer(request: HTTPConnection) -> str | None:
    """Return the bearer secret from the Authorization header, or ``None``.

    A non-Bearer scheme yields ``None`` so :func:`current_user` can try the session
    path. An offered blank Bearer credential returns ``""`` and 401s downstream;
    only "no bearer offered" is silent. Authentication schemes are case-insensitive
    under HTTP semantics.

    Args:
      request: FastAPI request.

    Returns:
      secret: The credential after ``Bearer``, or ``None`` when none was offered.

    """
    header = request.headers.get("Authorization", "")
    scheme, separator, credentials = header.partition(" ")
    if scheme.casefold() != "bearer":
        return None
    if not separator:
        return ""
    return credentials.strip()


def require_role(min_role: Role) -> Callable[..., Awaitable[AuthIdentity]]:
    """Return a FastAPI dependency that requires ``min_role`` or higher.

    The dependency resolves the principal via :func:`current_user` (so
    missing or bad credentials still 401), then 403s when the resolved role
    ranks below ``min_role``. Otherwise it returns the identity unchanged.
    Use ``"viewer"`` on reads, ``"writer"`` on mutations, ``"admin"`` on
    user management.

    Args:
      min_role: Minimum required role (viewer/writer/admin).

    Returns:
      result: Dependency callable that validates role and returns identity.

    """
    return _RoleRequirement(min_role=min_role)


async def current_human(
    identity: Annotated[AuthIdentity, Depends(current_user)],
) -> AuthIdentity:
    """FastAPI dependency that answers a person and never a service account.

    The routes that mint, re-tier or revoke API keys depend on it, so a leaked service
    key cannot make more keys or end its siblings: an admin manages a service account's
    keys through ``/api/admin/service-accounts``.

    Args:
      identity: The principal :func:`current_user` resolved.

    Returns:
      identity: The same principal, a person.

    Raises:
      HTTPException: 403 when the principal is a service account.

    """
    if is_service_address(identity.email):
        raise HTTPException(
            status_code=403,
            detail="A service account cannot manage tokens; an admin does.",
        )
    return identity


async def create_api_key(
    conn: Conn,
    *,
    user_id: uuid.UUID,
    name: str,
    role: Role | None = None,
    ceiling: Role,
    open_into: str | None = None,
    minter: AuthIdentity | None = None,
    host_id: uuid.UUID | None = None,
    foreground: bool = False,
) -> tuple[uuid.UUID, str, str, Role]:
    """Insert a fresh ``api_keys`` row; return ``(key_id, secret, prefix, role)``.

    The mint is capped at the *effective ceiling*: the weaker of the owning
    user's role and ``ceiling`` (the role of the credential the caller
    presented). ``role`` defaults to that ceiling and a stronger value raises
    :class:`RoleCeilingError`. ``ceiling`` is mandatory and has no uncapped
    value -- an API-key-authenticated request passes ``ceiling=identity.role``
    so a scoped-down key cannot mint a stronger one; a credential-less internal
    caller (the bootstrap seed) passes the role it is provisioning. The
    returned ``secret`` is the plaintext token, shown once and never
    re-derivable from the row.

    The pin follows :func:`mint_open_into`: with a ``minter`` it stays inside what it
    opens; the credential-less bootstrap seed passes none and mints an unpinned key.

    Args:
      conn: Open connection; the INSERT runs on it directly.
      user_id: Owning ``users.id``.
      name: Human label for the key.
      role: Requested role; defaults to the effective ceiling.
      ceiling: Effective role of the presenting credential (or the seeded role
        for the credential-less bootstrap path).
      open_into: The one audience the key opens sessions into; ``None`` for no pin.
      minter: The identity that presented the request, or ``None`` for the
        bootstrap seed.
      host_id: The host a device login enrolled with the key, which logging
        that host out revokes it with; ``None`` for any other key.
      foreground: Mint a foreground run's record key, not an account key.

    Returns:
      result: Tuple of (key_id, secret, prefix, role) for the new key.

    Raises:
      RoleCeilingError: ``role`` is stronger than the effective ceiling.
      AudienceCeilingError: The pin exceeds what ``minter`` opens into.
      LookupError: ``user_id`` is not a row in ``users``.

    """
    user_role = await _fetch_user_role(conn, user_id)
    max_role = effective_role(user_role, ceiling)
    final_role: Role = max_role if role is None else role
    if ROLE_ORDER.index(final_role) > ROLE_ORDER.index(max_role):
        raise RoleCeilingError(
            f"requested role {final_role!r} exceeds ceiling {max_role!r}",
        )
    if minter is not None:
        open_into = mint_open_into(minter, open_into=open_into)
    key_id = uuid.uuid4()
    if foreground:
        secret = _FOREGROUND_BEARER + secrets.token_urlsafe(_TOKEN_BYTES)
        prefix = secret[:TOKEN_PREFIX_LEN]
    else:
        secret, prefix = generate_token()
    secret_hash = hash_secret(secret)
    await conn.execute(
        "INSERT INTO api_keys "
        "(id, user_id, name, secret_hash, prefix, role, open_into, host_id) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
        key_id,
        user_id,
        name,
        secret_hash,
        prefix,
        final_role,
        open_into,
        host_id,
    )
    return key_id, secret, prefix, final_role


def mint_open_into(minter: AuthIdentity, *, open_into: str | None) -> str | None:
    """Return the pin a key minted by ``minter`` is stored with.

    A key opens at most what its minter opens. A key that mints a key hands its own
    pin on when the request names none, so a pinned key cannot shed its pin by minting
    an unpinned one. A browser session carries no pin of its own, and its request
    stays as asked.

    Args:
      minter: The identity that presented the mint request.
      open_into: The requested pin, or ``None`` for no pin.

    Returns:
      pin: The audience to pin the key to, or ``None``.

    Raises:
      AudienceCeilingError: The request opens beyond the minter.

    """
    if open_into is not None and open_into not in minter.open_audiences:
        raise AudienceCeilingError(
            f"requested pin {open_into!r} exceeds the audiences the caller opens "
            f"into, {sorted(minter.open_audiences)}",
        )
    if open_into is None and minter.api_key_id is not None:
        return minter.pinned_audience
    return open_into


async def key_within_caller(
    conn: Conn,
    *,
    identity: AuthIdentity,
    key_id: uuid.UUID,
) -> bool:
    """Return whether ``identity`` may revoke or re-tier the owner's key ``key_id``.

    A browser session and an unpinned key may manage any of the owner's keys. A pinned
    key may manage its own key, and a key pinned to an audience it opens into.
    Otherwise a campaign key could revoke the operator's unpinned key, or move it to
    another role, through the owner's key list. A key that is absent, foreign or
    revoked passes, so the caller's own 404 answers for it and nothing here tells the
    cases apart.

    Args:
      conn: Open database connection.
      identity: The presenting credential.
      key_id: ``api_keys.id`` to manage.

    Returns:
      within: ``False`` when the key opens beyond the caller.

    """
    if identity.pinned_audience is None or identity.api_key_id == key_id:
        return True
    row = await conn.fetchrow(
        "SELECT open_into FROM api_keys "
        "WHERE id = $1 AND user_id = $2 AND revoked_at IS NULL",
        key_id,
        identity.user_id,
    )
    return row is None or row["open_into"] in identity.open_audiences


async def set_api_key_role(
    conn: Conn,
    *,
    key_id: uuid.UUID,
    user_id: uuid.UUID,
    role: Role,
    ceiling: Role,
) -> bool:
    """Re-tier one of ``user_id``'s keys to ``role`` within the effective ceiling.

    The ceiling is the weaker of the owning user's role and ``ceiling`` (the
    role of the credential the caller presented); pass ``ceiling=identity.role``
    on any API-key-authenticated request so a scoped-down key cannot promote a
    key above itself. ``ceiling`` is mandatory and has no uncapped value.

    The UPDATE is scoped to ``(key_id, user_id)`` so one user can never
    re-tier another's key. Returns ``True`` only when a live row matched;
    ``False`` covers unknown id, foreign owner, and already-revoked keys
    alike, so a UUID-probing attacker can't tell them apart.

    Existence is checked before the ceiling: a re-tier of a key that
    doesn't exist (or isn't the caller's) returns ``False`` -> 404 even
    when ``role`` exceeds the ceiling, so a 403 never leaks that an id was
    absent rather than over-privileged. The ceiling check only fires for a
    key the caller genuinely owns.

    Args:
      conn: Open connection.
      key_id: ``api_keys.id`` to re-tier.
      user_id: Owning ``users.id``; scopes the UPDATE.
      role: Target role.
      ceiling: Effective role of the presenting credential.


    Returns:
      result: True if one live key was updated; False if unknown/revoked/foreign.

    Raises:
      RoleCeilingError: ``role`` exceeds the effective ceiling for an owned,
        live key (no UPDATE run).
      LookupError: ``user_id`` is not a row in ``users``.

    """
    user_role = await _fetch_user_role(conn, user_id)
    max_role = effective_role(user_role, ceiling)
    above_ceiling = ROLE_ORDER.index(role) > ROLE_ORDER.index(max_role)
    if above_ceiling:
        # Check existence before raising: a 403 on an absent key would
        # leak that it never existed. Skip revoked keys -- a dead
        # credential is "not found" for re-tiering purposes.
        exists = await conn.fetchval(
            "SELECT 1 FROM api_keys "
            "WHERE id = $1 AND user_id = $2 AND revoked_at IS NULL",
            key_id,
            user_id,
        )
        if exists is None:
            return False
        raise RoleCeilingError(f"requested role {role!r} exceeds ceiling {max_role!r}")
    # Skip revoked keys: re-tiering a dead credential would only confuse the UI.
    result = await conn.execute(
        "UPDATE api_keys SET role = $3 "
        "WHERE id = $1 AND user_id = $2 AND revoked_at IS NULL",
        key_id,
        user_id,
        role,
    )
    return result.endswith(" 1")


async def list_api_keys(conn: Conn, *, user_id: uuid.UUID) -> list[dict[str, object]]:
    """List one user's API keys, newest first, for ``GET /api/me/tokens``.

    Only this user's rows are returned -- the trust boundary against
    cross-user enumeration. ``secret_hash`` is omitted; it must never reach
    the wire.

    Args:
      conn: Open database connection.
      user_id: Owning user's UUID for scope and authorization.

    Returns:
      result: List of key dicts (id, name, prefix, role, pin, timestamps,
        status).

    """
    rows = await conn.fetch(
        "SELECT id, name, prefix, role, open_into, created_at, "
        "last_used_at, revoked_at FROM api_keys WHERE user_id = $1 "
        "ORDER BY created_at DESC, id DESC",
        user_id,
    )
    return [dict(row) for row in rows]


async def revoke_api_key(conn: Conn, *, key_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    """Revoke one of the caller's keys.

    Scoped to ``user_id`` so one user can't revoke another's key. Returns
    ``True`` only when a live key flipped to revoked; ``False`` (unknown,
    foreign, or already-revoked) maps to 404 at the route so a UUID-probing
    attacker can't distinguish the cases.

    Args:
      conn: Open database connection.
      key_id: API key UUID to revoke.
      user_id: Owning user's UUID for scope and authorization.

    Returns:
      result: True if one live key was revoked; False if not found/revoked.

    """
    result = await conn.execute(
        "UPDATE api_keys SET revoked_at = clock_timestamp() "
        "WHERE id = $1 AND user_id = $2 AND revoked_at IS NULL",
        key_id,
        user_id,
    )
    # ``asyncpg`` returns "UPDATE n"; a trailing " 1" means one row changed.
    return result.endswith(" 1")


def process_key_name(process_id: uuid.UUID, *, session_id: uuid.UUID) -> str:
    """Return the name of the key minted for an agent process: its id, and its session's.

    The key is found again by this name, so nothing has to remember its own id across
    a server restart, and what it may act for is read from it on every request
    (:class:`ProcessKey`).

    Args:
      process_id: The process.
      session_id: The session it is started for.

    Returns:
      name: :data:`PROCESS_KEY_PREFIX`, the process's id, and its session's.

    """
    return f"{PROCESS_KEY_PREFIX}{process_id}{_FOR_SESSION}{session_id}"


async def process_key_minted(conn: Conn, *, process_id: uuid.UUID) -> bool:
    """Return whether a daemon start minted the process's socket key.

    Args:
      conn: Open database connection.
      process_id: The process.

    Returns:
      minted: Whether one was; a process none was minted for is a person's own.

    """
    return (
        await conn.fetchval(
            vetted_sql(
                "SELECT 1 FROM api_keys AS credential "
                "WHERE starts_with(credential.name, $1) AND ",
                PROCESS_KEY_SQL,
                " AND credential.host_id IS NOT NULL",
            ),
            _process_key_head(process_id),
        )
        is not None
    )


async def revoke_process_key(
    conn: Conn,
    *,
    process_id: uuid.UUID,
    host_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Revoke the key minted for an agent process; a key nobody minted for it is kept.

    Args:
      conn: Open database connection.
      process_id: The process whose key goes.
      host_id: The host the key must be bound to, when a daemon reports the process
        ended, so it reaches no other host's process; ``None`` for any.

    Returns:
      revoked: The id of each live key revoked, which the caller forgets from the
        verified-bearer cache once the revoke commits; empty for none.

    """
    rows = await conn.fetch(
        vetted_sql(
            "UPDATE api_keys AS credential SET revoked_at = clock_timestamp() "
            "WHERE starts_with(credential.name, $1) "
            "AND credential.revoked_at IS NULL AND ",
            PROCESS_KEY_SQL,
            " AND ($2::uuid IS NULL OR credential.host_id = $2::uuid) "
            "RETURNING credential.id",
        ),
        _process_key_head(process_id),
        host_id,
    )
    return [cast(uuid.UUID, row["id"]) for row in rows]


async def live_process_keys(conn: Conn) -> list[uuid.UUID]:
    """Return the process of each live key minted for an agent process, by its id.

    Args:
      conn: Open database connection.

    Returns:
      process_ids: Each process a live key was minted for, read from its name.

    """
    rows = await conn.fetch(
        vetted_sql(
            "SELECT credential.name, credential.host_id FROM api_keys AS credential "
            "WHERE credential.revoked_at IS NULL AND ",
            PROCESS_KEY_SQL,
        ),
    )
    return [_process_key(row).process_id for row in rows]


async def revoke_host_process_keys(
    conn: Conn,
    *,
    host_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Revoke every key minted for an agent process bound to a host taken out of service.

    Args:
      conn: Open database connection.
      host_id: The host.

    Returns:
      revoked: The id of each live key revoked, which the caller forgets from the
        verified-bearer cache once the revoke commits.

    """
    rows = await conn.fetch(
        vetted_sql(
            "UPDATE api_keys AS credential SET revoked_at = clock_timestamp() "
            "WHERE credential.host_id = $1 AND credential.revoked_at IS NULL AND ",
            PROCESS_KEY_SQL,
            " RETURNING credential.id",
        ),
        host_id,
    )
    return [cast(uuid.UUID, row["id"]) for row in rows]


async def revoke_host_login_keys(conn: Conn, *, host_id: uuid.UUID) -> list[uuid.UUID]:
    """Revoke every key bound to a host that no start minted for a process: its logins.

    A device login binds the key it issues to the host it logged in, and a KnowHost's
    login is bound to its host the same way. Deleting the host would otherwise leave
    each such key live and bound to nothing (``api_keys.host_id`` is ``ON DELETE SET
    NULL``).

    Args:
      conn: Open database connection.
      host_id: The host.

    Returns:
      revoked: The id of each live key revoked.

    """
    rows = await conn.fetch(
        vetted_sql(
            "UPDATE api_keys AS credential SET revoked_at = clock_timestamp() "
            "WHERE credential.host_id = $1 AND credential.revoked_at IS NULL AND NOT ",
            PROCESS_KEY_SQL,
            " RETURNING credential.id",
        ),
        host_id,
    )
    return [cast(uuid.UUID, row["id"]) for row in rows]


async def allowlist_match(conn: Conn, *, email: str) -> Role | None:
    """Return the role the allowlist grants ``email``, or ``None`` to deny.

    The allowlist holds literal emails (``user@example.com``) and domain
    wildcards (``*@example.com``). A literal row wins when both would match,
    so an individual override beats the domain default. The wildcard lookup
    runs only on a literal miss, keeping the common case one indexed probe.
    Matching is case-insensitive.

    Args:
      conn: Open database connection.
      email: User email to check against the allowlist.

    Returns:
      result: Granted role (viewer/writer/admin) or None if not allowed.

    """
    # A service account never signs in, so no row admits its address: not its own, not
    # ``*@service.invalid``, whoever wrote it. The table is not even read.
    if is_service_address(email):
        return None
    literal = cast(
        Role | None,
        await conn.fetchval(
            "SELECT role FROM allowlist WHERE lower(email_or_pattern) = lower($1)",
            email,
        ),
    )
    if literal is not None:
        return literal
    # Wildcards share the column with literals; the ``*@`` anchor skips them.
    at_index = email.rfind("@")
    if at_index == -1:
        return None
    domain = email[at_index + 1 :]
    pattern_role = cast(
        Role | None,
        await conn.fetchval(
            "SELECT role FROM allowlist "
            "WHERE email_or_pattern LIKE '*@%' "
            "AND lower(substring(email_or_pattern FROM 3)) = lower($1) "
            "LIMIT 1",
            domain,
        ),
    )
    if pattern_role is None:
        return None
    return pattern_role


async def lookup_user_by_id(
    conn: Conn,
    *,
    user_id: uuid.UUID,
    generation: int,
    staff: Sequence[str],
) -> AuthIdentity | None:
    """Resolve a ``users.id`` to an :class:`AuthIdentity` for session auth.

    Session requests have no ``api_keys`` row, so ``api_key_id`` is ``None``.
    A missing or disabled user returns ``None`` -- indistinguishable cases,
    so a stolen-cookie attacker learns nothing. A service account is one of them: only
    a person has a browser session. So is a cookie a logout ended: one signed at
    another ``generation`` than the user's now (:func:`end_session`).

    Args:
      conn: Open database connection.
      user_id: User UUID to look up.
      generation: The session generation the cookie was signed at.
      staff: The configured staff patterns, which decide whether the user holds
        ``staff``.

    Returns:
      result: AuthIdentity if active; None if not found, disabled, or logged out.

    """
    row = await conn.fetchrow(
        "SELECT id, email, role, status, hosted_domain FROM users "
        "WHERE id = $1 AND session_generation = $2",
        user_id,
        generation,
    )
    # A browser session is a person's. A service account's row answers as an absent one,
    # so a cookie naming it opens nothing, whoever signed it.
    if (
        row is None
        or row["status"] != "active"
        or is_service_address(cast("str", row["email"]))
    ):
        return None
    row_id = row["id"]
    email = row["email"]
    assert isinstance(row_id, uuid.UUID)
    assert isinstance(email, str)
    hosted_domain = cast("str | None", row["hosted_domain"])
    owner = person_audiences(email, hosted_domain=hosted_domain, staff=staff)
    return AuthIdentity(
        user_id=row_id,
        api_key_id=None,
        email=email,
        role=cast(Role, row["role"]),
        read_audiences=owner,
        open_audiences=owner,
        hosted_domain=hosted_domain,
    )


# A cookie is signed and stateless, so one alone cannot be revoked without a record of
# each session; the user's generation ends them all. A cookie a logout already ended
# matches no row, so a copy of it cannot end the person's later sessions.
async def end_session(request: HTTPConnection) -> None:
    """End every browser session of the session cookie's user, if the cookie is live.

    Raises ``users.session_generation``, so :func:`lookup_user_by_id` refuses every
    cookie signed before, on each route and socket. API keys are untouched.

    Args:
      request: The request carrying the session cookie; one with none changes nothing.

    """
    session = _try_read_session(request)
    if session is None:
        return
    store = cast("_AppLike", request.app).state.store
    async with store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE users SET session_generation = session_generation + 1 "
            "WHERE id = $1 AND session_generation = $2",
            *session,
        )


async def assert_account_active(engine: DatabaseEngine, account: str) -> None:
    """Reject an inquiry ``account`` that is not a live, active user.

    The "an inquiry is attributed only to an active user" rule is an
    authorization concern: ``users.status`` is meaningful only for a real
    authenticated identity, so the check lives here at the auth boundary,
    not in the Store (whose internal callers have no auth context). The
    submit and ``set_account`` routes call this on the resolved account
    before delegating to the Store, which enforces only NOT NULL.

    The check guards the value being written, never the row's existing
    account: a user disabled after being stamped is not swept.

    Args:
      engine: Database engine for connection acquisition.
      account: User email to validate against active users.

    Raises:
      HTTPException: ``account`` has no ``active`` row in ``users`` (422).

    """
    async with engine.acquire() as conn:
        live = await conn.fetchval(
            "SELECT 1 FROM users WHERE email = $1 AND status = 'active'",
            account,
        )
    if live is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"account {account!r} is not an active user; an inquiry must be "
                "attributed to an authenticated active account"
            ),
        )


async def bootstrap_admin(conn: Conn, *, policy: UserObserver) -> None:
    """Seed the first admin (allowlist + user + api_key) when ``users`` is empty.

    Takes a fresh deployment to "operator can call the API immediately":
    seeds the allowlist row, the admin ``users`` row, and an api_key, then
    writes the secret to a known file (mode 0600) the operator reads once.

    Reads ``TRACKINIZER_BOOTSTRAP_ADMIN``; returns immediately if unset.
    Idempotent: once any user exists this is a no-op.

    The token file path is ``$TRACKINIZER_BOOTSTRAP_TOKEN_FILE`` or
    ``<data_dir>/trackinizer/bootstrap_token``. The write is two-phase:
    the secret is fsynced to a ``.tmp`` sibling inside the tx (an FS failure
    rolls the DB back), then renamed into place after COMMIT (a COMMIT
    failure leaves no live secret at the final path, only an orphan ``.tmp``).

    Args:
      conn: Open database connection within a transaction context.
      policy: The deployment's access policy, told of the admin it seeds.

    Raises:
      ValueError: The variable names an address at the service-account domain, when
        the seed would otherwise run.

    """
    # Lowercase to match the admin-UI canonical form and the read path; the
    # column is case-sensitive, so a mixed-case env value would duplicate.
    email = os.environ.get(BOOTSTRAP_ADMIN_ENV, "").strip().lower()
    if not email:
        return
    existing_user = await conn.fetchval("SELECT 1 FROM users LIMIT 1")
    if existing_user is not None:
        return
    # The seed is a person on the allowlist; an address at the service domain names a
    # service account, which neither signs in nor sits on the allowlist.
    if is_service_address(email):
        raise ValueError(
            f"{BOOTSTRAP_ADMIN_ENV} names {email!r}, a service account address; "
            "the first admin is a person who signs in",
        )
    # Two-phase write across DB + FS so a rolled-back api_keys row never
    # leaves a live plaintext secret at the final path. See the docstring.
    token_path = _bootstrap_token_path()
    user_id = uuid.uuid4()
    seeded = False
    async with tx(conn):
        await conn.execute(
            "INSERT INTO allowlist (email_or_pattern, role, added_by) "
            "VALUES ($1, 'admin', NULL) "
            "ON CONFLICT (email_or_pattern) DO NOTHING",
            email,
        )
        # Name = email local part so the identity column isn't blank;
        # status='active' so the minted key works immediately. The empty-users
        # probe above is outside this tx, so two servers booting against one
        # database (a redeploy overlap) can both clear it; ``ON CONFLICT
        # (email) DO NOTHING`` makes the loser's insert a no-op instead of a
        # unique-violation crash. ``RETURNING id`` distinguishes winner from
        # loser: a NULL means another process already seeded the admin, so this
        # one must not mint a second key or publish a token for a credential it
        # does not own.
        inserted_id = await conn.fetchval(
            "INSERT INTO users (id, email, name, role, status) "
            "VALUES ($1, $2, $3, 'admin', 'active') "
            "ON CONFLICT (email) DO NOTHING RETURNING id",
            user_id,
            email,
            email.split("@", 1)[0],
        )
        if inserted_id is not None:
            await policy.on_user(conn, email=email, role="admin")
            seeded = True
            # The seed provisions an admin user with no presented credential,
            # so the ceiling is the admin role it is creating.
            _key_id, secret, _prefix, _role = await create_api_key(
                conn,
                user_id=user_id,
                name="bootstrap",
                ceiling="admin",
            )
            stage_token_file(token_path, secret)
    if seeded:
        publish_token_file(token_path)
        logger.warning(
            "bootstrap admin token written to %s (read once, then rotate)",
            token_path,
        )


async def seed_no_auth_user(conn: Conn, *, policy: UserObserver) -> None:
    """Seed the synthetic ``--no-auth`` principal as an active admin user.

    ``--no-auth`` collapses every request to a synthetic admin identity
    (``no-auth@localhost``) that never goes through the ``users`` table. The
    account-attribution gate (``assert_account_active``) validates a submit's
    account against ``users``, so without a real row for that email every
    write in demo mode would 422. Seeding the row -- with the same fixed id
    the resolver hands out -- makes no-auth submits attribute to a valid
    active account. Idempotent via ``ON CONFLICT``.

    Args:
      conn: Open database connection for INSERT.
      policy: The deployment's access policy, told of the user when it is new.

    """
    async with tx(conn):
        inserted = await conn.fetchval(
            "INSERT INTO users (id, email, name, role, status) "
            "VALUES ($1, $2, 'no-auth', 'admin', 'active') "
            "ON CONFLICT (email) DO NOTHING RETURNING id",
            _NO_AUTH_USER_ID,
            _NO_AUTH_EMAIL,
        )
        if inserted is not None:
            await policy.on_user(conn, email=_NO_AUTH_EMAIL, role="admin")


# An ``OSError`` here propagates so ``tx(conn)`` rolls back. ``O_TRUNC`` overwrites any
# ``.tmp`` orphan from a prior crash so re-bootstrap can't inherit a stale plaintext.
def stage_token_file(token_path: Path, secret: str) -> None:
    """Stage the secret: fsync it to ``<final>.tmp`` inside the DB transaction.

    Args:
      token_path: Where the secret is published once the transaction commits.
      secret: The plaintext key, written with a trailing newline, mode 0600.

    """
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = token_path.with_name(token_path.name + ".tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(secret + "\n")
        f.flush()
        os.fsync(f.fileno())
    # The target is the caller's chosen path; 0o600 is the token's contract.
    tmp_path.chmod(
        0o600,
    )  # house-ignore[mkdir-mode] -- The caller chose the path; 0o600 is the token's contract.


# Runs after the transaction commits. The POSIX rename is atomic (no partial file ever
# visible) and the dir fsync makes it crash-durable. A failure here is a real outage --
# the commit landed but the secret never materialized -- so the ``.tmp`` is left for
# manual recovery.
def publish_token_file(token_path: Path) -> None:
    """Publish the staged secret: rename ``.tmp`` to final and fsync the dir.

    Args:
      token_path: The path :func:`stage_token_file` staged it for.

    """
    tmp_path = token_path.with_name(token_path.name + ".tmp")
    tmp_path.replace(token_path)
    dir_fd = os.open(token_path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


# The session path is off when ``app.state.config`` is absent (tests that skip the
# lifespan) or ``Config.session_secret`` is unset (OAuth not configured); bearer auth is
# unaffected either way.
def _try_read_session(request: HTTPConnection) -> tuple[uuid.UUID, int] | None:
    """Return the ``users.id`` and generation of the signed session cookie, or ``None``."""
    config = _config(cast("_AppLike", request.app).state)
    if config is None or not config.session_secret:
        return None
    cookie = read_session_cookie(
        request.cookies,
        secret=config.session_secret,
        max_age_seconds=config.session_max_age_seconds,
    )
    if cookie is None:
        return None
    try:
        return uuid.UUID(cookie.user_id), cookie.generation
    except ValueError:
        return None


# One browser shares one session cookie across its tabs. A tab left open while another
# tab signs in as someone else would otherwise show the first account and act as the
# second: its ``X-Page-Account`` names whom it shows, and its streams' ``page_user``,
# which cannot carry a header. A request with neither, a WebSocket or another client's,
# is the session's own.
def _refuse_another_page(request: HTTPConnection, identity: AuthIdentity) -> None:
    """Refuse a request from a page read as another account than the session's."""
    page = request.headers.get(PAGE_ACCOUNT_HEADER)
    user = request.query_params.get(PAGE_USER_PARAM)
    if page is not None and page.casefold() != identity.email.casefold():
        shown = page
    elif user is not None and user != str(identity.user_id):
        shown = "another account"
    else:
        return
    raise HTTPException(
        status_code=409,
        detail={
            "code": "other_account",
            "message": f"Nothing was sent: this page was read as {shown}, and you are "
            f"signed in as {identity.email} now. Reload it to see {identity.email}'s.",
        },
    )


# A process key acts for its account in its process alone: a key or host credential it
# made would outlive the process, and a line it sent, a stop or a revoke would reach
# every session and host of the account. Refused where a bearer becomes an identity, so
# a route nobody listed is refused too, before its own code runs; ``scope["route"]`` is
# the route the router matched, the one each list entry names.
async def _require_process_route(
    connection: HTTPConnection,
    identity: AuthIdentity,
    *,
    store: _StoreLike,
) -> None:
    """Refuse a process key on a route its process does not call, or outside its tree."""
    process = identity.process
    if process is None:
        return
    refused = HTTPException(
        status_code=403,
        detail="an agent process's key reaches only what its process calls, for its "
        "own session and the sessions its agents spawned",
    )
    path = matched_route_path(connection)
    if path is None:
        raise refused
    method = (
        WEBSOCKET
        if connection.scope["type"] == "websocket"
        else cast(str, connection.scope["method"])
    )
    route = (method, path)
    if (
        process.host_id is None
        and route not in RECORDS_ROUTES
        and route not in RECORD_WRITE_ROUTES
    ):
        raise refused
    scope = PROCESS_KEY_ROUTES.get(route)
    named = cast(
        "str | None",
        connection.path_params.get("session_id")
        or connection.path_params.get("target_id"),
    )
    if (
        process.session_id is not None
        and scope is not None
        and (
            scope == "account"
            or (
                named is not None
                and await _reaches_named(
                    store,
                    process=process,
                    named=named,
                    descendants_only=scope == "descendant",
                    account=identity.email
                    if "session_id" in connection.path_params
                    else None,
                )
            )
        )
    ):
        return
    raise refused


async def _reaches_named(
    store: _StoreLike,
    *,
    process: ProcessKey,
    named: str,
    descendants_only: bool,
    account: str | None,
) -> bool:
    """Return whether ``process`` reaches the named session for this route's scope."""
    try:
        session_id = uuid.UUID(named)
    except ValueError:
        return False
    if descendants_only and session_id == process.session_id:
        return False
    if not await process_reaches(store, process=process, session_id=session_id):
        return False
    if not descendants_only or account is None:
        return True
    async with store.engine.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT account FROM inquiries WHERE id = $1 AND kind = 'AgentSession'",
            session_id,
        )
    return row is not None and cast(str, row["account"]).lower() == account.lower()


async def _resolve_session_identity(
    engine: DatabaseEngine,
    user_id: uuid.UUID,
    generation: int,
    *,
    staff: Sequence[str],
) -> AuthIdentity | None:
    """Look up the ``users`` row for a session-cookie principal."""
    async with engine.acquire() as conn:
        return await lookup_user_by_id(
            conn,
            user_id=user_id,
            generation=generation,
            staff=staff,
        )


# Returns ``None`` (a 401 at the route) when no live key matches. Disabled users also
# return ``None``, so "unknown token" and "valid token, disabled user" are
# indistinguishable.
#
# A previously verified secret short-circuits on the Store's cache: scrypt costs ~30ms
# by design, so re-deriving it per request made auth the entire server-side latency.
# Only successes are cached, so a wrong secret still pays the full verify and the
# constant-time floor below is unaffected.
#
# A cache hit still runs the ``last_used_at`` throttle. The two clocks are independent:
# skipping the bump on a hit would freeze the column at first contact for any key polled
# faster than the cache TTL -- the busiest keys, which are exactly the ones the column
# is consulted for.
async def _resolve_identity(
    store: _StoreLike,
    secret: str,
    *,
    staff: Sequence[str],
    request_id: str,
) -> AuthIdentity | None:
    """Resolve a bearer secret to an identity, bumping ``last_used_at``."""
    started = time.perf_counter()
    cached = store.cached_bearer_identity(secret)
    if cached is not None:
        await _bump_last_used(store, cached.api_key_id)
        _log_auth_resolution(
            request_id=request_id,
            lookup_mode="cache",
            outcome="success",
            query_sec=0.0,
            verify_sec=0.0,
            duration_sec=time.perf_counter() - started,
        )
        return cached
    prefix = secret[:TOKEN_PREFIX_LEN]
    async with store.engine.acquire() as conn:
        query_started = time.perf_counter()
        rows = await conn.fetch(
            vetted_sql(
                "SELECT credential.id AS key_id, credential.secret_hash, "
                "credential.role AS key_role, credential.open_into, credential.name, "
                "credential.host_id, ",
                PROCESS_KEY_SQL,
                " AS process, u.id AS user_id, u.email, u.role AS user_role, "
                "u.status, u.hosted_domain "
                "FROM api_keys credential JOIN users u ON u.id = credential.user_id "
                "WHERE credential.prefix = $1 AND credential.revoked_at IS NULL",
            ),
            prefix,
        )
        query_sec = time.perf_counter() - query_started
        if not rows:
            verify_started = time.perf_counter()
            verify_secret(secret, _dummy_verify_hash())
            _log_auth_resolution(
                request_id=request_id,
                lookup_mode="miss",
                outcome="rejected",
                query_sec=query_sec,
                verify_sec=time.perf_counter() - verify_started,
                duration_sec=time.perf_counter() - started,
            )
            return None
        verify_sec = 0.0
        for row in rows:
            verify_started = time.perf_counter()
            secret_hash = row["secret_hash"]
            assert isinstance(secret_hash, str)
            verified = verify_secret(secret, secret_hash)
            verify_sec += time.perf_counter() - verify_started
            if not verified:
                continue
            if row["status"] != "active":
                # Prefix is shared, so a disabled match mustn't exclude an
                # active match later in the list.
                continue
            key_id = row["key_id"]
            assert isinstance(key_id, uuid.UUID)
            if store.should_bump_api_key_last_used(key_id):
                await conn.execute(
                    "UPDATE api_keys SET last_used_at = clock_timestamp() "
                    "WHERE id = $1",
                    key_id,
                )
            user_id = row["user_id"]
            email = row["email"]
            assert isinstance(user_id, uuid.UUID)
            assert isinstance(email, str)
            hosted_domain = cast("str | None", row["hosted_domain"])
            audiences = key_audiences(
                person_audiences(email, hosted_domain=hosted_domain, staff=staff),
                open_into=cast("str | None", row["open_into"]),
            )
            identity = AuthIdentity(
                user_id=user_id,
                api_key_id=key_id,
                email=email,
                role=effective_role(
                    cast(Role, row["user_role"]),
                    cast(Role, row["key_role"]),
                ),
                read_audiences=audiences.read,
                open_audiences=audiences.opening,
                pinned_audience=audiences.pinned,
                hosted_domain=hosted_domain,
                process=_process_key(row) if row["process"] is True else None,
            )
            store.remember_bearer_identity(secret, identity)
            _log_auth_resolution(
                request_id=request_id,
                lookup_mode="prefix",
                outcome="success",
                query_sec=query_sec,
                verify_sec=verify_sec,
                duration_sec=time.perf_counter() - started,
            )
            return identity
    _log_auth_resolution(
        request_id=request_id,
        lookup_mode="prefix",
        outcome="rejected",
        query_sec=query_sec,
        verify_sec=verify_sec,
        duration_sec=time.perf_counter() - started,
    )
    return None


def _process_key(row: Record) -> ProcessKey:
    """Read what a process key's row says it is for: its name and the host it is bound to."""
    process, _, session = (
        cast("str", row["name"])
        .removeprefix(PROCESS_KEY_PREFIX)
        .partition(_FOR_SESSION)
    )
    return ProcessKey(
        process_id=uuid.UUID(process),
        session_id=uuid.UUID(session) if session else None,
        host_id=cast("uuid.UUID | None", row["host_id"]),
    )


# Takes its own connection because the cache path never opens one -- that is the point
# of the cache. The throttle keeps this to one write per key per
# :data:`LAST_USED_BUMP_INTERVAL_SEC`, so the common hit still touches no connection at
# all.
async def _bump_last_used(store: _StoreLike, key_id: uuid.UUID | None) -> None:
    """Refresh ``last_used_at`` for a cache-hit auth, subject to the throttle."""
    # Every cached entry came from the bearer path, which always sets a key.
    if key_id is None:
        raise ValueError("Cached bearer identity has no API key id.")
    if not store.should_bump_api_key_last_used(key_id):
        return
    async with store.engine.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET last_used_at = clock_timestamp() WHERE id = $1",
            key_id,
        )


def _log_auth_resolution(
    *,
    request_id: str,
    lookup_mode: str,
    outcome: str,
    query_sec: float,
    verify_sec: float,
    duration_sec: float,
) -> None:
    logger.info(
        "event=trackinizer_auth_completed stage=bearer_auth outcome=%s "
        "lookup_mode=%s query_sec=%.6f verify_sec=%.6f duration_sec=%.6f "
        "request_id=%s",
        outcome,
        lookup_mode,
        query_sec,
        verify_sec,
        duration_sec,
        request_id,
        extra={
            "event": "trackinizer_auth_completed",
            "stage": "bearer_auth",
            "outcome": outcome,
            "lookup_mode": lookup_mode,
            "query_sec": query_sec,
            "verify_sec": verify_sec,
            "duration_sec": duration_sec,
            "request_id": request_id,
        },
    )


# Verified against on a bearer prefix miss so the miss pays the same ~50ms scrypt cost
# as a hit, closing the timing oracle on which key prefixes exist. No minted token ever
# reproduces it: the sentinel is never returned by :func:`generate_token`. Lazy so
# module import (and test collection) doesn't eat a scrypt round on every process.
@functools.cache
def _dummy_verify_hash() -> str:
    """Return a scrypt hash of an unguessable sentinel, computed once per process."""
    return hash_secret(secrets.token_urlsafe(_TOKEN_BYTES))


def _b64encode(raw: bytes) -> str:
    """URL-safe base64 without ``=`` padding (round-tripped by ``_b64decode``)."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(encoded: str) -> bytes:
    """Inverse of :func:`_b64encode`; restores padding before decoding."""
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


class _ConfigLike(Protocol):
    auth_disabled: bool
    staff: tuple[str, ...]
    session_secret: str
    session_max_age_seconds: int


# The part of ``access_policy.AccessPolicy`` the seeds call, named here instead of
# imported: a service that imports this module and not the policy is redeployed only
# when a file it imports changes, so that import would leave it on a stale copy.
class UserObserver(Protocol):
    """What is told of each account a seed makes: the access policy, or a stand-in."""

    async def on_user(self, conn: Conn, *, email: str, role: Role) -> None:
        """Hear of ``email``, made at ``role`` on ``conn``, inside its transaction."""
        ...


class _StoreLike(Protocol):
    engine: DatabaseEngine

    def cached_bearer_identity(self, secret: str) -> AuthIdentity | None: ...

    def should_bump_api_key_last_used(self, key_id: uuid.UUID) -> bool: ...

    def remember_bearer_identity(self, secret: str, identity: AuthIdentity) -> None: ...

    async def is_spawned_below(
        self,
        session_id: uuid.UUID,
        *,
        root: uuid.UUID,
    ) -> bool: ...


# Starlette's ``State`` is a bag of dynamic attributes; this names the two the
# lifespan installs. ``config`` is ABSENT (not None) in tests that skip the
# lifespan, so it is read with ``getattr(..., None)`` rather than directly.
class _StateLike(Protocol):
    store: _StoreLike
    config: _ConfigLike | None


class _AppLike(Protocol):
    state: _StateLike


def _config(state: _StateLike) -> _ConfigLike | None:
    """Return the lifespan-installed config, or ``None`` when no lifespan ran."""
    return cast("_ConfigLike | None", getattr(state, "config", None))  # pyrefly: ignore[redundant-cast] -- ty reads `getattr` as `Any | None`; pyrefly already infers it.


@dataclass(frozen=True, slots=True, kw_only=True)
class _RoleRequirement:
    min_role: Role

    async def __call__(
        self,
        identity: Annotated[AuthIdentity, Depends(current_user)],
    ) -> AuthIdentity:
        if ROLE_ORDER.index(identity.role) < ROLE_ORDER.index(self.min_role):
            raise HTTPException(
                status_code=403,
                detail=f"role {identity.role!r} insufficient; need {self.min_role!r}",
            )
        return identity


async def _fetch_user_role(conn: Conn, user_id: uuid.UUID) -> Role:
    """Return one user's role; raise when the user id is unknown."""
    user_role_raw = cast(
        Role | None,
        await conn.fetchval("SELECT role FROM users WHERE id = $1", user_id),
    )
    if user_role_raw is None:
        raise LookupError(f"unknown user {user_id}")
    return user_role_raw


def _bootstrap_token_path() -> Path:
    """Resolve the final bootstrap-token path from env override or default."""
    override = os.environ.get(BOOTSTRAP_TOKEN_FILE_ENV, "").strip()
    return (
        Path(override)
        if override
        else data_dir() / "rekursiv-ai" / "trackinizer" / "bootstrap_token"
    )


# A key minted before keys named their session holds the head whole, so it is still
# found by its process; an id is of one length, so no other process's name starts so.
def _process_key_head(process_id: uuid.UUID) -> str:
    """Return how the name of the key minted for ``process_id`` starts."""
    return f"{PROCESS_KEY_PREFIX}{process_id}"
