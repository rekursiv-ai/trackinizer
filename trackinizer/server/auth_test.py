"""Tests for :mod:`trackinizer.auth`.

Three layers:

* :class:`TestHashSecret` -- pure ``hash_secret`` / ``verify_secret``
  roundtrip and tampering guarantees. No I/O.
* :class:`TestCurrentUser` -- the FastAPI Bearer-token dependency
  against the :class:`FakeEngine` from ``conftest``. Covers valid,
  missing, malformed, revoked, unknown, and disabled-user paths.
* :class:`TestBootstrapAdmin` -- the empty-``users`` env-driven seed
  path; verifies the env-var gate, the emptiness gate (rerun is a
  no-op), and the SQL it emits.
"""

from __future__ import annotations

from copy import copy
from dataclasses import replace
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final, Literal, NoReturn, cast
from unittest.mock import AsyncMock, MagicMock

import itertools
import logging
import os
import secrets
import uuid

from fastapi import FastAPI, HTTPException, Request
from starlette.requests import HTTPConnection
from starlette.routing import BaseRoute, Route, WebSocketRoute
from treekle import from_plain

import pytest

from trackinizer.conftest import (
    ExchangeEngine,
    FakeEngine,
    Says,
    executed_sql,
    make_conn,
)
from trackinizer.lib.postgres import Conn, DatabaseEngine, PostgresEngine
from trackinizer.lib.userdirs import data_dir
from trackinizer.server import auth, web
from trackinizer.server.access_policy import DefaultPolicy
from trackinizer.server.api.app import app
from trackinizer.server.auth import (
    BOOTSTRAP_ADMIN_ENV,
    BOOTSTRAP_TOKEN_FILE_ENV,
    PAGE_ACCOUNT_HEADER,
    PAGE_USER_PARAM,
    PROCESS_KEY_SQL,
    TOKEN_PREFIX_LEN,
    AudienceCeilingError,
    AuthIdentity,
    ProcessKey,
    RoleCeilingError,
    allowlist_match,
    assert_account_active,
    bootstrap_admin,
    create_api_key,
    current_human,
    current_user,
    effective_role,
    end_session,
    generate_token,
    hash_secret,
    key_within_caller,
    list_api_keys,
    live_process_keys,
    lookup_user_by_id,
    process_key_minted,
    process_key_name,
    publish_token_file,
    request_user,
    require_role,
    revoke_api_key,
    revoke_host_login_keys,
    revoke_host_process_keys,
    revoke_process_key,
    seed_no_auth_user,
    set_api_key_role,
    stage_token_file,
    verify_secret,
)
from trackinizer.server.config import Config
from trackinizer.server.route_iter import iter_route_leaves
from trackinizer.server.session import (
    SESSION_COOKIE_NAME,
    read_session_cookie,
    set_session_cookie,
)
from trackinizer.server.store.core import Store
from trackinizer.server.values import vetted_sql
from trackinizer.wire.wire_process_keys import PROCESS_KEY_ROUTES, WEBSOCKET
from trackinizer.wire.wire_session_relay import SESSION_PROCESS_WS_PATH


if TYPE_CHECKING:
    from trackinizer.mock_test_support import MockCall


class TestHashSecret:
    """Pure secret-hashing behaviour."""

    def test_roundtrip_matches(self) -> None:
        encoded = hash_secret("hunter2")
        assert verify_secret("hunter2", encoded)

    def test_wrong_secret_rejected(self) -> None:
        encoded = hash_secret("hunter2")
        assert not verify_secret("hunter3", encoded)

    @pytest.mark.parametrize(
        ("raw", "encoded"),
        [
            (b"", ""),
            (b"\xfb", "-w"),
            (b"\xfb\xef", "--8"),
            (b"abc", "YWJj"),
            (b"\x00\x00\x17", "AAAX"),
        ],
    )
    def test_hash_fields_use_unpadded_urlsafe_base64(
        self,
        raw: bytes,
        encoded: str,
    ) -> None:
        assert auth._b64encode(raw) == encoded
        assert auth._b64decode(encoded) == raw

    def test_distinct_hashes_for_same_secret(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Salts must randomize per call; two hashes of the same input
        # must differ -- otherwise the hash leaks a fingerprint. The work factor is
        # no part of that, and four hashes at the server's cost 0.11 s on x86.
        monkeypatch.setattr(auth, "_SCRYPT_N", 16)
        a = hash_secret("hunter2")
        b = hash_secret("hunter2")
        assert a != b
        assert verify_secret("hunter2", a)
        assert verify_secret("hunter2", b)

    def test_encoded_format_is_self_describing(self) -> None:
        encoded = hash_secret("x")
        parts = encoded.split("$")
        assert parts[0] == "scrypt"
        assert len(parts) == 6
        # N, r, p must round-trip as ints so a future cost bump can
        # rotate per-row without orphaning historical rows.
        int(parts[1])
        int(parts[2])
        int(parts[3])

    def test_the_prefix_miss_hash_is_one_unguessable_scrypt_hash_per_process(
        self,
    ) -> None:
        # Cached per process, so another file's miss may have filled it first.
        auth._dummy_verify_hash.cache_clear()

        sentinel = auth._dummy_verify_hash()

        assert sentinel.startswith("scrypt$")
        assert auth._dummy_verify_hash() is sentinel
        assert not verify_secret("", sentinel)

    def test_verify_rejects_malformed_hash(self) -> None:
        # Corrupted rows should surface as ``False``, never as an
        # exception that would 500 the auth middleware.
        assert not verify_secret("x", "not-an-encoded-hash")
        assert not verify_secret("x", "scrypt$bad$8$1$AAAA$BBBB")
        assert not verify_secret("x", "scrypt$16384$8$1$AAAA$")
        assert not verify_secret("x", "")
        encoded = hash_secret("x")
        assert not verify_secret("x", encoded.replace("scrypt$", "unknown$", 1))
        assert not verify_secret("x", encoded.rsplit("$", 1)[0])

    def test_verify_rejects_oversized_scrypt_params(self) -> None:
        encoded = hash_secret("x")
        _prefix, _n, r, p, salt, key = encoded.split("$")
        bad_hash = "$".join(("scrypt", str(2**30), r, p, salt, key))
        assert not verify_secret("x", bad_hash)

    @pytest.mark.parametrize(
        ("n", "r", "p", "accepted"),
        [
            (2, 1, 1, True),
            (2**20, 1, 1, True),
            (2, 128, 1, True),
            (2, 1, 128, True),
            (0, 1, 1, False),
            (1, 1, 1, False),
            (3, 1, 1, False),
            (2**21, 1, 1, False),
            (2, 0, 1, False),
            (2, 129, 1, False),
            (2, 1, 0, False),
            (2, 1, 129, False),
        ],
    )
    def test_verifier_bounds_work_before_deriving_the_stored_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
        n: int,
        r: int,
        p: int,
        *,
        accepted: bool,
    ) -> None:
        derive = MagicMock(return_value=b"k")
        monkeypatch.setattr(auth, "hashlib", SimpleNamespace(scrypt=derive))

        assert verify_secret("secret", f"scrypt${n}${r}${p}$cw$aw") is accepted

        if accepted:
            derive.assert_called_once_with(b"secret", salt=b"s", n=n, r=r, p=p, dklen=1)
        else:
            derive.assert_not_called()

    def test_generate_token_shape(self) -> None:
        secret, prefix = generate_token()
        assert secret.startswith("trax_")
        assert prefix == secret[:TOKEN_PREFIX_LEN]
        # Two calls must produce distinct secrets -- a token collision
        # would silently authenticate one user as another.
        secret2, _ = generate_token()
        assert secret != secret2

    def test_no_api_key_starts_with_the_box_credential_prefix(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        draws = iter(("gpubox_" + "A" * 36, "C" * 43))

        def token_urlsafe(nbytes: int) -> str:
            del nbytes
            return next(draws)

        monkeypatch.setattr(
            auth,
            "secrets",
            SimpleNamespace(token_urlsafe=token_urlsafe),
        )

        secret, _ = generate_token()

        assert secret == "trax_" + "C" * 43

    def test_no_api_key_starts_with_machine_prefix(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        draws = iter(("machine_" + "A" * 35, "machine_" + "B" * 35, "C" * 43))

        def token_urlsafe(nbytes: int) -> str:
            del nbytes
            return next(draws)

        monkeypatch.setattr(
            auth,
            "secrets",
            SimpleNamespace(token_urlsafe=token_urlsafe),
        )

        secret, prefix = generate_token()

        assert secret == "trax_" + "C" * 43
        assert prefix == secret[:TOKEN_PREFIX_LEN]


# ---- current_user tests ---------------------------------------------------


# The legacy ``role`` kwarg sets both ``user_role`` and ``key_role`` so tests written
# before the per-key ceiling landed keep working without edits; tests that want a
# min(user, key) split set them explicitly.
def _row(
    *,
    secret_hash: str,
    user_id: uuid.UUID | None = None,
    status: str = "active",
    role: str = "writer",
    email: str = "u@example.com",
    key_id: uuid.UUID | None = None,
    user_role: str | None = None,
    key_role: str | None = None,
    hosted_domain: str | None = None,
    open_into: str | None = None,
    process: bool = False,
    name: str = "k",
    host_id: uuid.UUID | None = None,
) -> dict[str, object]:
    """Build one ``api_keys JOIN users`` row as ``_resolve_identity`` reads it."""
    return {
        "process": process,
        "name": name,
        "host_id": host_id,
        "key_id": key_id or uuid.uuid4(),
        "secret_hash": secret_hash,
        "user_id": user_id or uuid.uuid4(),
        "email": email,
        "user_role": role if user_role is None else user_role,
        "key_role": role if key_role is None else key_role,
        "status": status,
        "hosted_domain": hosted_domain,
        "open_into": open_into,
    }


# ``app.state.config`` defaults to a vanilla :class:`Config` (auth on, no session
# secret) so ``current_user``'s no-auth short-circuit doesn't fire on tests that don't
# care about it. Pass ``Config(auth_disabled=True)`` to opt in.
#
# A fresh :class:`Store` is bound on ``app.state.store`` by default so the per-instance
# ``last_used_at`` throttle is hermetic per call; tests that care about throttle
# behaviour across multiple requests pass an explicit ``store`` to reuse one.
# ``route`` is the route the router matched, and ``session_id`` the session its path
# names; a ``WebSocketRoute`` makes it a socket's handshake.
def _request_with(
    engine: FakeEngine,
    authorization: str | None,
    *,
    cookies: dict[str, str] | None = None,
    config: Config | None = None,
    store: Store | None = None,
    method: str = "GET",
    origin: str | None = None,
    page_account: str | None = None,
    page_user: str | None = None,
    route: BaseRoute | None = None,
    session_id: uuid.UUID | str | None = None,
) -> Request:
    """Build a fake :class:`fastapi.Request` carrying its headers + the engine."""
    request = MagicMock()
    request.app = SimpleNamespace(
        state=SimpleNamespace(
            engine=engine,
            config=Config() if config is None else config,
            store=Store(cast(DatabaseEngine, engine)) if store is None else store,
        ),
    )
    request.state = SimpleNamespace(request_id="")
    request.scope = (
        {"type": "websocket", "route": route}
        if isinstance(route, WebSocketRoute)
        else {"type": "http", "method": method, "route": route}
    )
    path_params: dict[str, str] = (
        {} if session_id is None else {"session_id": str(session_id)}
    )
    request.path_params = path_params
    headers: dict[str, str] = {"host": "trax.test"}
    if authorization is not None:
        headers["Authorization"] = authorization
    if origin is not None:
        headers["origin"] = origin
    if page_account is not None:
        headers[PAGE_ACCOUNT_HEADER] = page_account
    request.headers = headers
    query: dict[str, str] = {} if page_user is None else {PAGE_USER_PARAM: page_user}
    request.query_params = query
    request.cookies = cookies or {}
    return cast(Request, request)


@pytest.mark.usefixtures("cheap_scrypt")
class TestCurrentUser:
    """Bearer-token middleware behaviour."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bearer",
        [
            "trax_machine_" + "0" * 32 + "_" + "A" * 43,
            "enr_" + "0" * 32 + "_" + "A" * 43,
            "trax_gpubox_" + "0" * 32 + "_" + "A" * 43,
        ],
        ids=["credential", "enrollment", "gpu-box"],
    )
    async def test_a_host_secret_is_401_before_any_lookup(self, bearer: str) -> None:
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(bearer))]

        with pytest.raises(HTTPException) as exc:
            await current_user(_request_with(engine, f"Bearer {bearer}"))

        assert exc.value.status_code == 401
        engine.conn.fetch.assert_not_called()
        engine.conn.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_valid_token_returns_identity(self) -> None:
        secret, _ = generate_token()
        user_id = uuid.uuid4()
        key_id = uuid.uuid4()
        row = _row(
            secret_hash=hash_secret(secret),
            user_id=user_id,
            key_id=key_id,
            email="alice@example.com",
            role="admin",
        )
        engine = FakeEngine()
        engine.conn.fetch.return_value = [row]
        identity = await current_user(_request_with(engine, f"Bearer {secret}"))
        assert identity == AuthIdentity(
            user_id=user_id,
            api_key_id=key_id,
            email="alice@example.com",
            role="admin",
        )
        # ``last_used_at`` must be bumped on a successful auth so the UI can
        # show "this key was used 5 minutes ago". Coalescing across repeats
        # is ``test_last_used_at_coalesces_repeat_hits``; the bump firing at
        # all is this one.
        sqls = [_sql(c) for c in engine.conn.execute.call_args_list]
        assert any("UPDATE api_keys SET last_used_at" in s for s in sqls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("named", [True, False], ids=["now", "before sessions"])
    async def test_a_key_minted_for_an_agent_process_says_for_what(
        self,
        named: bool,
    ) -> None:
        secret, _ = generate_token()
        process, session, host = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
        row = _row(
            secret_hash=hash_secret(secret),
            process=True,
            name=process_key_name(process, session_id=session)
            if named
            else f"agent process {process}",
            host_id=host,
        )
        engine = ExchangeEngine(
            Says(
                method="fetch",
                sql=vetted_sql(
                    "SELECT credential.id AS key_id, credential.secret_hash, "
                    "credential.role AS key_role, credential.open_into, "
                    "credential.name, credential.host_id, ",
                    PROCESS_KEY_SQL,
                    " AS process, u.id AS user_id, u.email, u.role AS user_role, "
                    "u.status, u.hosted_domain "
                    "FROM api_keys credential JOIN users u "
                    "ON u.id = credential.user_id "
                    "WHERE credential.prefix = $1 AND credential.revoked_at IS NULL",
                ),
                args=(secret[:TOKEN_PREFIX_LEN],),
                answer=[row],
            ),
            Says(
                method="execute",
                sql="UPDATE api_keys SET last_used_at = clock_timestamp() "
                "WHERE id = $1",
                args=(row["key_id"],),
                answer="UPDATE 1",
            ),
        )

        identity = await auth._resolve_identity(
            Store(cast(DatabaseEngine, engine)),
            secret,
            staff=(),
            request_id="",
        )

        assert identity is not None
        assert identity.process == ProcessKey(
            process_id=process,
            session_id=session if named else None,
            host_id=host,
        )
        assert engine.done

    @pytest.mark.asyncio
    async def test_bearer_auth_logs_correlated_stage_timings(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(secret))]
        request = _request_with(engine, f"Bearer {secret}")
        request.state.request_id = "request-123"

        with caplog.at_level(logging.INFO):
            await current_user(request)

        record = next(
            record
            for record in caplog.records
            if getattr(record, "event", "") == "trackinizer_auth_completed"
        )
        fields = record.__dict__
        assert fields["request_id"] == "request-123"
        assert fields["lookup_mode"] == "prefix"
        assert fields["outcome"] == "success"
        assert fields["query_sec"] >= 0
        assert fields["verify_sec"] >= 0
        assert fields["duration_sec"] >= fields["query_sec"] + fields["verify_sec"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("found", "logged"),
        [
            ("cache", ("cache", "success", 0.0, 0.0, 1.0)),
            ("none", ("miss", "rejected", 1.0, 1.0, 5.0)),
            ("two that do not verify", ("prefix", "rejected", 1.0, 2.0, 7.0)),
            ("one that verifies", ("prefix", "success", 1.0, 1.0, 5.0)),
        ],
    )
    async def test_each_resolution_logs_its_own_timings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        found: str,
        logged: tuple[str, str, float, float, float],
    ) -> None:
        """Each read of the clock is a second later than the last."""
        secret, _ = generate_token()
        engine = FakeEngine()
        store = Store(cast(DatabaseEngine, engine))
        if found == "cache":
            store.remember_bearer_identity(
                secret,
                AuthIdentity(
                    user_id=uuid.uuid4(),
                    api_key_id=uuid.uuid4(),
                    email="ada@example.com",
                    role="writer",
                ),
            )
        engine.conn.fetch.return_value = {
            "cache": [],
            "none": [],
            "two that do not verify": [
                _row(secret_hash=hash_secret("another")) for _ in range(2)
            ],
            "one that verifies": [_row(secret_hash=hash_secret(secret))],
        }[found]
        # Not from zero: a duration of ``now + started`` must read differently.
        ticks = itertools.count(100)
        monkeypatch.setattr(
            auth,
            "time",
            SimpleNamespace(perf_counter=lambda: float(next(ticks))),
        )

        with caplog.at_level(logging.INFO):
            _ = await auth._resolve_identity(
                store,
                secret,
                staff=(),
                request_id="request-123",
            )

        [fields] = [
            record.__dict__
            for record in caplog.records
            if getattr(record, "event", "") == "trackinizer_auth_completed"
        ]
        assert (
            fields["request_id"],
            fields["lookup_mode"],
            fields["outcome"],
            fields["query_sec"],
            fields["verify_sec"],
            fields["duration_sec"],
        ) == ("request-123", *logged)

    @pytest.mark.asyncio
    async def test_effective_role_is_min_of_user_and_key(self) -> None:
        """Admin-user + writer-key resolves as writer.

        Per docs/design.md (Auth) the credential ceiling caps the user's
        standing role; this is the wire-side proof that
        :class:`AuthIdentity.role` carries the floor.
        """
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), user_role="admin", key_role="writer"),
        ]
        identity = await current_user(_request_with(engine, f"Bearer {secret}"))
        assert identity.role == "writer"

    @pytest.mark.asyncio
    async def test_effective_role_is_min_when_key_stronger(self) -> None:
        # A writer user holding an admin-roled key (impossible to mint
        # through ``create_api_key``, but a useful invariant against
        # direct-SQL drift) still resolves as writer.
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), user_role="writer", key_role="admin"),
        ]
        identity = await current_user(_request_with(engine, f"Bearer {secret}"))
        assert identity.role == "writer"

    @pytest.mark.asyncio
    async def test_missing_header_raises_401(self) -> None:
        engine = FakeEngine()
        with pytest.raises(HTTPException) as exc_info:
            await current_user(_request_with(engine, None))
        # Asserting on status_code directly is fine now that the
        # pytest.raises is typed to HTTPException.
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_non_bearer_scheme_raises_401(self) -> None:
        engine = FakeEngine()
        with pytest.raises(HTTPException) as exc_info:
            await current_user(_request_with(engine, "Basic abc"))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_empty_bearer_raises_401(self) -> None:
        engine = FakeEngine()
        with pytest.raises(HTTPException) as exc_info:
            await current_user(_request_with(engine, "Bearer    "))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_unknown_token_raises_401(self) -> None:
        secret, _ = generate_token()
        engine = FakeEngine()
        # No matching prefix row in the DB.
        engine.conn.fetch.return_value = list[dict[str, object]]()
        with pytest.raises(HTTPException) as exc_info:
            await current_user(_request_with(engine, f"Bearer {secret}"))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_prefix_miss_runs_dummy_scrypt_for_constant_time(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A prefix that matches no live key must still pay one scrypt
        # verify (against a fixed sentinel hash) so an attacker can't use
        # the response-time gap between "prefix absent" (~one PG round
        # trip) and "prefix present" (~50ms scrypt) to probe which key
        # prefixes exist. The dummy verify is the constant-time floor.
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = list[dict[str, object]]()  # `prefix` miss.

        calls: list[str] = []
        real_verify = auth.verify_secret

        def _spy(candidate: str, encoded: str) -> bool:
            calls.append(encoded)
            return real_verify(candidate, encoded)

        monkeypatch.setattr(auth, "verify_secret", _spy)
        with pytest.raises(HTTPException):
            await current_user(_request_with(engine, f"Bearer {secret}"))
        # Exactly one verify ran even though no row matched, and it used a
        # valid scrypt-encoded sentinel (so the cost actually applies).
        assert len(calls) == 1
        assert real_verify("anything", calls[0]) is False

    @pytest.mark.asyncio
    async def test_revoked_token_is_unknown(self) -> None:
        # ``_resolve_identity``'s SQL filters ``revoked_at IS NULL`` so
        # a revoked key is invisible -- the test simulates that by
        # returning no rows, mirroring what the live query would do.
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = list[dict[str, object]]()
        with pytest.raises(HTTPException) as exc_info:
            await current_user(_request_with(engine, f"Bearer {secret}"))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_wrong_secret_with_matching_prefix_rejected(self) -> None:
        # Prefix collision is rare but possible: same first 12 chars,
        # different rest. The scrypt verify is the second gate.
        real_secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(real_secret))]
        # Submit a different secret with the same prefix.
        bad = real_secret[:TOKEN_PREFIX_LEN] + "DIFFERENT_TAIL"
        with pytest.raises(HTTPException) as exc_info:
            await current_user(_request_with(engine, f"Bearer {bad}"))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_disabled_user_rejected(self) -> None:
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), status="disabled"),
        ]
        with pytest.raises(HTTPException) as exc_info:
            await current_user(_request_with(engine, f"Bearer {secret}"))
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rejected", ["wrong-secret", "disabled"])
    async def test_prefix_collision_disabled_then_active_resolves_active(
        self,
        rejected: str,
    ) -> None:
        secret, _ = generate_token()
        key_id, user_id = uuid.uuid4(), uuid.uuid4()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(
                secret_hash=hash_secret(
                    "wrong" if rejected == "wrong-secret" else secret,
                ),
                status="disabled" if rejected == "disabled" else "active",
                email="ghost@example.com",
            ),
            _row(
                secret_hash=hash_secret(secret),
                key_id=key_id,
                user_id=user_id,
                email="alice@example.com",
            ),
        ]

        identity = await current_user(_request_with(engine, f"Bearer {secret}"))

        assert identity.api_key_id == key_id
        assert identity.user_id == user_id
        assert identity.email == "alice@example.com"
        assert [call.args[1:] for call in engine.conn.execute.await_args_list] == [
            (key_id,),
        ]

    @pytest.mark.asyncio
    async def test_last_used_at_coalesces_repeat_hits(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A hot key (one CI bot driving the bulk of traffic) would
        # serialize every authenticated request on the same row-level
        # write lock if ``last_used_at`` were UPDATEd per call. The
        # resolver coalesces bumps via a per-``Store`` throttle keyed on
        # ``api_keys.id``: the first hit writes, subsequent hits inside
        # the interval skip the UPDATE, and a hit past the interval
        # writes again.
        secret, _ = generate_token()
        key_id = uuid.uuid4()
        row = _row(secret_hash=hash_secret(secret), key_id=key_id)
        engine = FakeEngine()
        engine.conn.fetch.return_value = [row]
        # One ``Store`` reused across calls so the throttle stays the
        # subject of the test rather than the fixture.
        store = Store(cast(DatabaseEngine, engine))

        clock: list[float] = [1_000.0]
        monkeypatch.setattr(auth, "monotonic_clock", lambda: clock[0])

        for _ in range(5):
            await current_user(_request_with(engine, f"Bearer {secret}", store=store))
        bump_sqls = [
            c
            for c in engine.conn.execute.call_args_list
            if "UPDATE api_keys SET last_used_at" in _sql(c)
        ]
        # First hit primes the cache and writes; the next four collapse.
        assert len(bump_sqls) == 1

        # Advance past the interval; the next hit writes again.
        clock[0] += 120.0
        await current_user(_request_with(engine, f"Bearer {secret}", store=store))
        bump_sqls = [
            c
            for c in engine.conn.execute.call_args_list
            if "UPDATE api_keys SET last_used_at" in _sql(c)
        ]
        assert len(bump_sqls) == 2

    @pytest.mark.asyncio
    async def test_last_used_at_throttle_is_per_store(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The throttle lifecycle matches the ``Store``, not the module:
        # two ``Store`` instances sharing one engine must each get their
        # own first-hit write for the same ``api_keys.id``. A
        # module-level throttle would silently suppress the second
        # store's UPDATE.
        secret, _ = generate_token()
        key_id = uuid.uuid4()
        row = _row(secret_hash=hash_secret(secret), key_id=key_id)
        engine = FakeEngine()
        engine.conn.fetch.return_value = [row]
        store_a = Store(cast(DatabaseEngine, engine))
        store_b = Store(cast(DatabaseEngine, engine))
        monkeypatch.setattr(auth, "monotonic_clock", lambda: 1_000.0)

        await current_user(_request_with(engine, f"Bearer {secret}", store=store_a))
        await current_user(_request_with(engine, f"Bearer {secret}", store=store_b))

        bump_sqls = [
            c
            for c in engine.conn.execute.call_args_list
            if "UPDATE api_keys SET last_used_at" in _sql(c)
        ]
        assert len(bump_sqls) == 2


@pytest.mark.usefixtures("cheap_scrypt")
class TestVerifiedBearerCache:
    """The verified-bearer cache: scrypt runs once per key per TTL."""

    @pytest.mark.asyncio
    async def test_repeat_hits_skip_scrypt(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # ``scrypt`` is ~30ms by design, so re-deriving it per request made auth
        # the whole of a 32ms response and capped the server near 110 req/s.
        # A verified secret must cost one dict probe on the second hit.
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(secret))]
        store = Store(cast(DatabaseEngine, engine))
        monkeypatch.setattr(auth, "monotonic_clock", lambda: 1_000.0)

        verifies: list[str] = []
        real_verify = auth.verify_secret

        def _spy(candidate: str, encoded: str) -> bool:
            verifies.append(encoded)
            return real_verify(candidate, encoded)

        monkeypatch.setattr(auth, "verify_secret", _spy)
        first = await current_user(
            _request_with(engine, f"Bearer {secret}", store=store),
        )
        for _ in range(4):
            repeat = await current_user(
                _request_with(engine, f"Bearer {secret}", store=store),
            )
            assert repeat == first
        # Only the first request paid a scrypt round.
        assert len(verifies) == 1

    @pytest.mark.asyncio
    async def test_cache_hit_still_bumps_last_used_past_the_interval(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The bump lives past the cache fast path, so a key polled faster
        # than the TTL would never re-verify and never bump -- freezing
        # ``last_used_at`` at first contact for precisely the BUSIEST keys,
        # which is the opposite of what the column is for. The two clocks are
        # independent: a cache hit must still consult the bump throttle.
        secret, _ = generate_token()
        key_id = uuid.uuid4()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), key_id=key_id),
        ]
        store = Store(cast(DatabaseEngine, engine))
        clock = [1_000.0]
        monkeypatch.setattr(auth, "monotonic_clock", lambda: clock[0])
        # TTL well past the bump interval so the entry is still cached when
        # the bump comes due -- the case the fast path would swallow.
        monkeypatch.setattr(auth, "VERIFIED_BEARER_TTL_SEC", 600.0)

        await current_user(_request_with(engine, f"Bearer {secret}", store=store))
        clock[0] += 2 * auth.LAST_USED_BUMP_INTERVAL_SEC
        await current_user(_request_with(engine, f"Bearer {secret}", store=store))

        bump_sqls = [
            c
            for c in engine.conn.execute.call_args_list
            if "UPDATE api_keys SET last_used_at" in _sql(c)
        ]
        assert len(bump_sqls) == 2
        assert [call.args[1:] for call in bump_sqls] == [(key_id,), (key_id,)]

    @pytest.mark.asyncio
    async def test_cache_hit_inside_the_interval_skips_the_bump(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The complement: bumping on every cache hit would put the row-lock
        # write back on the hot path the throttle exists to keep it off.
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(secret))]
        store = Store(cast(DatabaseEngine, engine))
        monkeypatch.setattr(auth, "monotonic_clock", lambda: 1_000.0)

        for _ in range(5):
            await current_user(_request_with(engine, f"Bearer {secret}", store=store))
        bump_sqls = [
            c
            for c in engine.conn.execute.call_args_list
            if "UPDATE api_keys SET last_used_at" in _sql(c)
        ]
        assert len(bump_sqls) == 1

    @pytest.mark.asyncio
    async def test_cache_hit_is_logged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Without a hit log, ``trackinizer_auth_completed`` drops to the miss
        # rate and its ``outcome=success`` count silently stops meaning
        # "successful auths".
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(secret))]
        store = Store(cast(DatabaseEngine, engine))
        monkeypatch.setattr(auth, "monotonic_clock", lambda: 1_000.0)

        await current_user(_request_with(engine, f"Bearer {secret}", store=store))
        caplog.clear()
        with caplog.at_level(logging.INFO):
            await current_user(_request_with(engine, f"Bearer {secret}", store=store))

        record = next(
            record
            for record in caplog.records
            if getattr(record, "event", "") == "trackinizer_auth_completed"
            and getattr(record, "lookup_mode", "") == "cache"
        )
        assert record.__dict__["outcome"] == "success"
        # A hit pays no scrypt; that saving is the reason the cache exists.
        assert record.__dict__["verify_sec"] == 0.0

    @pytest.mark.asyncio
    async def test_entry_expires_after_ttl(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(secret))]
        store = Store(cast(DatabaseEngine, engine))
        clock = [1_000.0]
        monkeypatch.setattr(auth, "monotonic_clock", lambda: clock[0])

        verifies: list[str] = []
        real_verify = auth.verify_secret

        def _spy(candidate: str, encoded: str) -> bool:
            verifies.append(encoded)
            return real_verify(candidate, encoded)

        monkeypatch.setattr(auth, "verify_secret", _spy)
        await current_user(_request_with(engine, f"Bearer {secret}", store=store))
        clock[0] += auth.VERIFIED_BEARER_TTL_SEC + 1.0
        await current_user(_request_with(engine, f"Bearer {secret}", store=store))
        # The TTL is the revocation lag; if it did not expire, a revoked key
        # would be honored forever.
        assert len(verifies) == 2

    @pytest.mark.asyncio
    async def test_wrong_secret_is_never_cached(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Caching a rejection would let a prefix-miss skip the dummy scrypt
        # on replay, reopening the timing oracle
        # ``test_prefix_miss_runs_dummy_scrypt_for_constant_time`` closes.
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = list[dict[str, object]]()
        store = Store(cast(DatabaseEngine, engine))
        monkeypatch.setattr(auth, "monotonic_clock", lambda: 1_000.0)

        verifies: list[str] = []
        real_verify = auth.verify_secret

        def _spy(candidate: str, encoded: str) -> bool:
            verifies.append(encoded)
            return real_verify(candidate, encoded)

        monkeypatch.setattr(auth, "verify_secret", _spy)
        for _ in range(3):
            with pytest.raises(HTTPException):
                await current_user(
                    _request_with(engine, f"Bearer {secret}", store=store),
                )
        assert len(verifies) == 3

    @pytest.mark.asyncio
    async def test_forget_drops_the_users_entries(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Revoke / re-tier / disable / delete all route through this, so a
        # cached entry must not outlive the credential change.
        secret, _ = generate_token()
        user_id = uuid.uuid4()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), user_id=user_id),
        ]
        store = Store(cast(DatabaseEngine, engine))
        monkeypatch.setattr(auth, "monotonic_clock", lambda: 1_000.0)

        await current_user(_request_with(engine, f"Bearer {secret}", store=store))
        assert store.cached_bearer_identity(secret) is not None
        store.forget_bearer_identities(user_id)
        assert store.cached_bearer_identity(secret) is None

    @pytest.mark.asyncio
    async def test_forget_spares_other_users(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        kept_secret, _ = generate_token()
        kept_user = uuid.uuid4()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(kept_secret), user_id=kept_user),
        ]
        store = Store(cast(DatabaseEngine, engine))
        monkeypatch.setattr(auth, "monotonic_clock", lambda: 1_000.0)

        await current_user(_request_with(engine, f"Bearer {kept_secret}", store=store))
        store.forget_bearer_identities(uuid.uuid4())
        assert store.cached_bearer_identity(kept_secret) is not None


class TestCurrentUserNoAuth:
    """``Config.auth_disabled`` short-circuits the resolver."""

    @pytest.mark.asyncio
    async def test_returns_synthetic_admin_without_credentials(self) -> None:
        engine = FakeEngine()
        config = Config(auth_disabled=True)
        identity = await current_user(_request_with(engine, None, config=config))
        assert identity.role == "admin"
        assert identity.api_key_id is None
        assert identity.email == "no-auth@localhost"
        # No DB hit -- the synthetic path skips the engine.
        engine.conn.execute.assert_not_called()
        engine.conn.fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_synthetic_user_id_is_stable(self) -> None:
        engine = FakeEngine()
        config = Config(auth_disabled=True)
        first = await current_user(_request_with(engine, None, config=config))
        second = await current_user(_request_with(engine, None, config=config))
        assert first.user_id == second.user_id

    @pytest.mark.asyncio
    async def test_bearer_ignored_in_no_auth_mode(self) -> None:
        # Even a bogus Bearer header collapses to the synthetic identity
        # -- no DB lookup, no 401, no token verification.
        engine = FakeEngine()
        config = Config(auth_disabled=True)
        identity = await current_user(
            _request_with(engine, "Bearer not-a-real-token", config=config),
        )
        assert identity.role == "admin"
        engine.conn.fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_synthetic_admin_holds_every_audience(self) -> None:
        """A demo server has one tenant, so nothing is hidden from it."""
        identity = await current_user(
            _request_with(FakeEngine(), None, config=Config(auth_disabled=True)),
        )
        assert identity.read_audiences == {"open", "private", "staff"}
        assert identity.open_audiences == {"open", "private", "staff"}
        assert identity.pinned_audience is None


# ---- audiences ------------------------------------------------------------


@pytest.fixture
def cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep hashing real without production cost or a process-shared sentinel."""
    monkeypatch.setattr(auth, "_SCRYPT_N", 2)
    monkeypatch.setattr(
        auth,
        "_dummy_verify_hash",
        cache(auth._dummy_verify_hash.__wrapped__),
    )


async def _bearer_identity(
    *,
    email: str,
    staff: tuple[str, ...] = (),
    hosted_domain: str | None = None,
    open_into: str | None = None,
) -> AuthIdentity:
    """Resolve one bearer request against a canned ``api_keys JOIN users`` row."""
    secret, _ = generate_token()
    engine = FakeEngine()
    engine.conn.fetch.return_value = [
        _row(
            secret_hash=hash_secret(secret),
            email=email,
            hosted_domain=hosted_domain,
            open_into=open_into,
        ),
    ]
    return await current_user(
        _request_with(engine, f"Bearer {secret}", config=Config(staff=staff)),
    )


@pytest.mark.usefixtures("cheap_scrypt")
class TestBearerAudiences:
    """A key reads what its owner reads and opens into its pin, if any."""

    @pytest.mark.asyncio
    async def test_unset_staff_means_nobody_holds_staff(self) -> None:
        identity = await _bearer_identity(email="ada@example.com")
        assert identity.read_audiences == {"open", "private"}
        assert identity.open_audiences == {"open", "private"}
        assert identity.pinned_audience is None

    @pytest.mark.asyncio
    async def test_a_literal_staff_pattern_matches_the_email(self) -> None:
        identity = await _bearer_identity(
            email="ada@example.com",
            staff=("ada@example.com",),
        )
        assert identity.read_audiences == {"open", "private", "staff"}
        assert identity.open_audiences == {"open", "private", "staff"}

    @pytest.mark.asyncio
    async def test_a_domain_pattern_needs_the_hosted_domain_claim(self) -> None:
        staff = ("*@example.com",)
        member = await _bearer_identity(
            email="ada@example.com",
            hosted_domain="example.com",
            staff=staff,
        )
        consumer = await _bearer_identity(email="ada@example.com", staff=staff)
        assert member.read_audiences == {"open", "private", "staff"}
        assert member.hosted_domain == "example.com"
        assert consumer.read_audiences == {"open", "private"}

    @pytest.mark.asyncio
    async def test_a_pinned_key_opens_only_its_pin(self) -> None:
        identity = await _bearer_identity(
            email="ada@example.com",
            staff=("ada@example.com",),
            open_into="staff",
        )
        assert identity.read_audiences == {"open", "private", "staff"}
        assert identity.open_audiences == {"staff"}
        assert identity.pinned_audience == "staff"

    @pytest.mark.asyncio
    async def test_a_pin_the_owner_does_not_hold_opens_nothing(self) -> None:
        identity = await _bearer_identity(email="bob@example.com", open_into="staff")
        assert identity.open_audiences == frozenset()
        assert identity.pinned_audience == "staff"

    @pytest.mark.asyncio
    async def test_the_cache_keeps_the_audiences_for_the_ttl(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A repeat hit returns the same sets without reading the owner again."""
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), email="ada@example.com"),
        ]
        store = Store(cast(DatabaseEngine, engine))
        monkeypatch.setattr(auth, "monotonic_clock", lambda: 1_000.0)
        config = Config(staff=("ada@example.com",))
        request = _request_with(engine, f"Bearer {secret}", config=config, store=store)

        first = await current_user(request)
        again = await current_user(request)

        assert again == first
        assert again.read_audiences == {"open", "private", "staff"}
        assert engine.conn.fetch.await_count == 1

    @pytest.mark.asyncio
    async def test_a_new_email_changes_the_audiences_once_the_entry_expires(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Staff is recomputed from the owner's current email, not stored on the key."""
        secret, _ = generate_token()
        engine = FakeEngine()
        store = Store(cast(DatabaseEngine, engine))
        clock = [1_000.0]
        monkeypatch.setattr(auth, "monotonic_clock", lambda: clock[0])
        request = _request_with(
            engine,
            f"Bearer {secret}",
            config=Config(staff=("ada@example.com",)),
            store=store,
        )
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), email="ada@example.com"),
        ]
        before = await current_user(request)
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), email="ada@other.org"),
        ]
        clock[0] += auth.VERIFIED_BEARER_TTL_SEC + 1.0

        after = await current_user(request)

        assert before.read_audiences == {"open", "private", "staff"}
        assert after.read_audiences == {"open", "private"}


# ``page_account`` is the ``X-Page-Account`` the request carries, if any.
async def _session_identity(
    *,
    email: str,
    hosted_domain: str | None = None,
    staff: tuple[str, ...] = (),
    page_account: str | None = None,
    page_user: str | None = None,
    user_id: uuid.UUID | None = None,
) -> AuthIdentity:
    """Resolve a signed session cookie for a canned active ``users`` row."""
    user_id = uuid.uuid4() if user_id is None else user_id
    signing_key = "session-signing-x"
    engine = FakeEngine()
    engine.conn.fetchrow = AsyncMock(
        return_value={
            "id": user_id,
            "email": email,
            "role": "writer",
            "status": "active",
            "hosted_domain": hosted_domain,
        },
    )
    return await current_user(
        _request_with(
            engine,
            authorization=None,
            cookies={SESSION_COOKIE_NAME: _session_cookie_value(user_id, signing_key)},
            config=replace(_config_with_session_secret(signing_key), staff=staff),
            page_account=page_account,
            page_user=page_user,
        ),
    )


class TestSessionAudiences:
    """A browser session holds what its user holds, with no key limits."""

    @pytest.mark.asyncio
    async def test_a_canvas_member_of_the_staff_domain_holds_staff(self) -> None:
        identity = await _session_identity(
            email="ada@example.com",
            hosted_domain="example.com",
            staff=("*@example.com",),
        )
        assert identity.read_audiences == {"open", "private", "staff"}
        assert identity.open_audiences == {"open", "private", "staff"}
        assert identity.pinned_audience is None
        assert identity.hosted_domain == "example.com"

    @pytest.mark.asyncio
    async def test_a_consumer_account_on_the_staff_domain_holds_open_only(self) -> None:
        identity = await _session_identity(
            email="ada@example.com",
            hosted_domain=None,
            staff=("*@example.com",),
        )
        assert identity.read_audiences == {"open", "private"}
        assert identity.open_audiences == {"open", "private"}


class TestPageAccount:
    """A page read as one account sends nothing as another the browser signed in as."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("page", [None, "ada@example.com", "Ada@Example.com"])
    async def test_a_page_of_the_signed_in_account_passes(
        self,
        page: str | None,
    ) -> None:
        identity = await _session_identity(email="ada@example.com", page_account=page)
        assert identity.email == "ada@example.com"

    @pytest.mark.asyncio
    async def test_a_page_of_another_account_is_refused_with_409(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await _session_identity(
                email="sam@example.com",
                page_account="ada@example.com",
            )
        assert refused.value.status_code == 409
        assert refused.value.detail == {
            "code": "other_account",
            "message": "Nothing was sent: this page was read as ada@example.com, "
            "and you are signed in as sam@example.com now. Reload it to see "
            "sam@example.com's.",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("page_account", "page_user"),
        [("ada@example.com", None), (None, str(uuid.UUID(int=7)))],
    )
    async def test_a_bearer_is_not_a_page(
        self,
        page_account: str | None,
        page_user: str | None,
    ) -> None:
        """A token names its own account: the header and ``page_user`` are a page's."""
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), email="sam@example.com"),
        ]
        request = _request_with(
            engine,
            f"Bearer {secret}",
            page_account=page_account,
            page_user=page_user,
        )
        assert (await current_user(request)).email == "sam@example.com"

    @pytest.mark.asyncio
    async def test_a_stream_of_the_signed_in_user_passes(self) -> None:
        """A stream names its page's user by id, as an ``EventSource`` sends no header."""
        user_id = uuid.uuid4()
        identity = await _session_identity(
            email="ada@example.com",
            user_id=user_id,
            page_user=str(user_id),
        )
        assert identity.user_id == user_id

    @pytest.mark.asyncio
    @pytest.mark.parametrize("page_user", [str(uuid.UUID(int=7)), "not-an-id"])
    async def test_a_stream_of_another_user_is_refused_with_409(
        self,
        page_user: str,
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            await _session_identity(email="sam@example.com", page_user=page_user)
        assert refused.value.status_code == 409
        assert refused.value.detail == {
            "code": "other_account",
            "message": "Nothing was sent: this page was read as another account, "
            "and you are signed in as sam@example.com now. Reload it to see "
            "sam@example.com's.",
        }


# ---- service accounts -----------------------------------------------------


_OWN_SESSION: Final = uuid.UUID(int=2)
"""The session the process of :func:`_let_through`'s key was started for."""


@cache
def _served_app() -> FastAPI:
    """Return every route the live server serves: the API, and the web surface's."""
    served = FastAPI()
    served.router.routes.extend(app.routes)
    web.attach(served)
    return served


def _calls(route: BaseRoute) -> list[str]:
    """Return how a request reaches ``route``: each HTTP method, or the socket's."""
    if isinstance(route, WebSocketRoute):
        return [WEBSOCKET]
    if isinstance(route, Route):
        return sorted((route.methods or set()) - {"HEAD"})
    return []


# ``spawned_below`` is the database's answer to whether ``named`` was spawned below
# ``session_id``.
async def _let_through(
    route: BaseRoute | None,
    *,
    method: str = "GET",
    named: uuid.UUID | str | None = None,
    session_id: uuid.UUID | None = _OWN_SESSION,
    engine: FakeEngine | None = None,
    spawned_below: bool = False,
) -> bool:
    """Say whether a process key of ``session_id`` is let through to ``route``."""
    if engine is None:
        engine = FakeEngine()
        engine.conn.fetchrow = AsyncMock(return_value={"account": "ada@example.com"})
    engine.conn.fetchval.return_value = spawned_below
    store = Store(cast(DatabaseEngine, engine))
    store.remember_bearer_identity(
        "trax_process",
        AuthIdentity(
            user_id=uuid.uuid4(),
            api_key_id=uuid.uuid4(),
            email="ada@example.com",
            role="writer",
            process=ProcessKey(
                process_id=uuid.UUID(int=1),
                session_id=session_id,
                host_id=uuid.UUID(int=3),
            ),
        ),
    )
    request = _request_with(
        engine,
        "Bearer trax_process",
        store=store,
        method=method,
        route=route,
        session_id=named,
    )
    if isinstance(route, Route) and "{target_id}" in route.path and named is not None:
        request.path_params["target_id"] = request.path_params.pop("session_id")
    try:
        _ = await request_user(request)
    except HTTPException as error:
        refused = error
    else:
        return True
    assert (refused.status_code, refused.detail) == (
        403,
        (
            "an agent process's key reaches only what its process calls, for its own "
            "session and the sessions its agents spawned"
        ),
    )
    return False


class TestProcessKeyRoutes:
    """A process key reaches only what its process calls, for its own session's tree."""

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("cheap_scrypt")
    @pytest.mark.parametrize(
        ("path", "allowed"),
        [("/api/inquiries/batch", True), ("/api/messages", False)],
    )
    async def test_foreground_bearer_reaches_records_only(
        self,
        path: str,
        *,
        allowed: bool,
    ) -> None:
        secret = f"enr_run_{uuid.uuid4().hex}"
        engine = FakeEngine()
        process_id = uuid.UUID(int=7)
        engine.conn.fetch.return_value = [
            _row(
                secret_hash=hash_secret(secret),
                process=True,
                name=process_key_name(process_id, session_id=_OWN_SESSION),
            ),
        ]
        request = _request_with(
            engine,
            f"Bearer {secret}",
            method="POST",
            route=dict(iter_route_leaves(_served_app()))[path],
        )

        if allowed:
            identity = await current_user(request)
            assert identity.process == ProcessKey(
                process_id=process_id,
                session_id=_OWN_SESSION,
                host_id=None,
            )
        else:
            with pytest.raises(HTTPException) as raised:
                _ = await current_user(request)
            assert raised.value.status_code == 403

    @pytest.mark.asyncio
    async def test_every_route_of_the_server_refuses_it_unless_listed(self) -> None:
        """A route added tomorrow is refused until someone lists it."""
        passed: set[tuple[str, str]] = set()
        refused: set[tuple[str, str]] = set()
        # One engine for the walk: an engine apiece builds a mock connection for
        # each of some 250 routes, which was most of this test's 0.2 s.
        engine = FakeEngine()
        engine.conn.fetchrow = AsyncMock(return_value={"account": "ada@example.com"})
        for path, original in iter_route_leaves(_served_app()):
            route = copy(original)
            if isinstance(route, Route | WebSocketRoute):
                route.path = path
            for method in _calls(route):
                own = (
                    uuid.UUID(int=9)
                    if "{session_id}" in path or "{target_id}" in path
                    else None
                )
                let = await _let_through(
                    route,
                    method=method,
                    named=own,
                    engine=engine,
                    spawned_below=True,
                )
                (passed if let else refused).add((method, path))

        # The canvas routes are the app's; a server without the app serves none.
        assert passed == PROCESS_KEY_ROUTES.keys() & (passed | refused)
        assert len(refused) > len(passed)

    @pytest.mark.asyncio
    async def test_a_listed_route_takes_it_for_its_own_session_and_its_children(
        self,
    ) -> None:
        routes = dict(iter_route_leaves(_served_app()))
        records = routes["/api/sessions/{session_id}/records"]
        socket = routes[SESSION_PROCESS_WS_PATH]
        messages = routes["/api/messages"]
        child = uuid.UUID(int=9)

        assert await _let_through(socket, named=_OWN_SESSION)
        assert await _let_through(records, method="POST", named=_OWN_SESSION)
        assert await _let_through(messages, method="POST")
        assert await _let_through(
            records,
            method="POST",
            named=child,
            spawned_below=True,
        )
        assert not await _let_through(socket, named=child)
        assert not await _let_through(records, method="POST", named=child)
        assert not await _let_through(records, method="POST", named="not-an-id")
        # A key minted before keys named their session acts for none.
        assert not await _let_through(messages, method="POST", session_id=None)
        # A request no route matched names no route a process calls.
        assert not await _let_through(None, method="POST")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path",
        ["/api/sessions/{session_id}/parts", "/api/sessions/{session_id}/records"],
    )
    async def test_a_transcript_read_reaches_past_its_tree_to_the_route(
        self,
        path: str,
    ) -> None:
        """The route's transcript test decides: a key reads what its person reads."""
        route = dict(iter_route_leaves(_served_app()))[path]

        assert await _let_through(route, named=uuid.UUID(int=9))

    @pytest.mark.asyncio
    async def test_route_scope_comes_from_the_allowlist(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = "/api/sessions/{session_id}/records"
        monkeypatch.setattr(auth, "PROCESS_KEY_ROUTES", {("GET", path): "descendant"})
        route = dict(iter_route_leaves(_served_app()))[path]

        assert not await _let_through(route, named=_OWN_SESSION, spawned_below=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path", "account_checked"),
        [
            ("PUT", "/api/sessions/{session_id}/process", True),
            ("POST", "/api/sessions/{session_id}/records", False),
            ("GET", "/api/inquiries/{target_id}", False),
        ],
    )
    @pytest.mark.parametrize(
        "account",
        ["ada@example.com", "ADA@EXAMPLE.COM", "bob@example.com", None],
    )
    async def test_descendant_account_is_checked_before_the_handler(
        self,
        method: str,
        path: str,
        account: str | None,
        *,
        account_checked: bool,
    ) -> None:
        engine = FakeEngine()
        engine.conn.fetchrow = AsyncMock(
            return_value=None if account is None else {"account": account},
        )
        route = dict(iter_route_leaves(_served_app()))[path]

        assert await _let_through(
            route,
            method=method,
            named=uuid.UUID(int=9),
            spawned_below=True,
            engine=engine,
        ) is (
            not account_checked
            or (account is not None and account.lower() == "ada@example.com")
        )
        if account_checked:
            engine.conn.fetchrow.assert_awaited_once_with(
                "SELECT account FROM inquiries WHERE id = $1 AND kind = 'AgentSession'",
                uuid.UUID(int=9),
            )
        else:
            engine.conn.fetchrow.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("PUT", "/api/sessions/{session_id}/process"),
            ("DELETE", "/api/sessions/{session_id}/process"),
            ("GET", "/api/sessions/{session_id}/process"),
            ("GET", "/api/sessions/{session_id}/lines"),
            ("GET", "/api/inquiries/{target_id}"),
        ],
    )
    @pytest.mark.parametrize(
        ("named", "below", "allowed"),
        [
            (_OWN_SESSION, False, False),
            (_OWN_SESSION, True, False),
            (uuid.UUID(int=9), True, True),
            (uuid.UUID(int=9), False, False),
            ("not-an-id", True, False),
        ],
        ids=["own", "own-in-cycle", "descendant", "sibling", "invalid"],
    )
    async def test_launch_management_reaches_only_descendants(
        self,
        method: str,
        path: str,
        named: uuid.UUID | str,
        *,
        below: bool,
        allowed: bool,
    ) -> None:
        route = dict(iter_route_leaves(_served_app()))[path]
        assert (
            await _let_through(route, method=method, named=named, spawned_below=below)
            is allowed
        )

    @pytest.mark.asyncio
    async def test_a_person_s_key_is_let_through_wherever_its_route_lets_it(
        self,
    ) -> None:
        store = Store(cast(DatabaseEngine, FakeEngine()))
        person = AuthIdentity(
            user_id=uuid.uuid4(),
            api_key_id=uuid.uuid4(),
            email="ada@example.com",
            role="writer",
        )
        store.remember_bearer_identity("trax_person", person)

        found = await request_user(
            _request_with(FakeEngine(), "Bearer trax_person", store=store),
        )

        assert found is person


class TestCurrentHuman:
    """Routes that manage credentials answer a person and never a service account."""

    @pytest.mark.asyncio
    async def test_a_person_passes_unchanged(self) -> None:
        person = AuthIdentity(
            user_id=uuid.uuid4(),
            api_key_id=uuid.uuid4(),
            email="ada@example.com",
            role="writer",
        )
        assert await current_human(person) is person

    @pytest.mark.asyncio
    async def test_a_service_account_is_refused_with_403(self) -> None:
        service = AuthIdentity(
            user_id=uuid.uuid4(),
            api_key_id=uuid.uuid4(),
            email="campaign@service.invalid",
            role="writer",
        )
        with pytest.raises(HTTPException) as refused:
            await current_human(service)
        assert (refused.value.status_code, refused.value.detail) == (
            403,
            "A service account cannot manage tokens; an admin does.",
        )

    @pytest.mark.asyncio
    async def test_a_session_resolves_only_a_person(self) -> None:
        """No cookie opens the row of a service account, whoever signed it."""
        conn = make_conn()
        conn.fetchrow = AsyncMock(
            return_value={
                "id": uuid.uuid4(),
                "email": "campaign@service.invalid",
                "role": "writer",
                "status": "active",
                "hosted_domain": None,
            },
        )
        assert (
            await lookup_user_by_id(
                cast(Conn, conn),
                user_id=uuid.uuid4(),
                generation=0,
                staff=(),
            )
            is None
        )


# ---- bootstrap_admin tests ------------------------------------------------


# The id the race-safe ``INSERT INTO users ... RETURNING id`` hands back on the
# winning path; any non-None value drives the seed past the loser short-circuit.
_BOOTSTRAP_WINNER_ID: uuid.UUID = uuid.UUID("44444444-4444-4444-4444-444444444444")


@pytest.mark.usefixtures("cheap_scrypt")
class TestBootstrapAdmin:
    """``TRACKINIZER_BOOTSTRAP_ADMIN`` env-driven seed path."""

    @pytest.mark.parametrize("override", [None, "", " \t"])
    def test_token_path_without_an_override_uses_the_user_data_directory(
        self,
        monkeypatch: pytest.MonkeyPatch,
        override: str | None,
    ) -> None:
        if override is None:
            monkeypatch.delenv(BOOTSTRAP_TOKEN_FILE_ENV, raising=False)
        else:
            monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, override)
        assert auth._bootstrap_token_path() == (
            data_dir() / "rekursiv-ai" / "trackinizer" / "bootstrap_token"
        )

    @pytest.mark.asyncio
    async def test_seeds_admin_when_users_empty(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(tmp_path / "bt"))
        conn = make_conn()
        # Three fetchval calls in order: emptiness probe (``SELECT 1 FROM
        # users``) -> None; the race-safe ``INSERT INTO users ... RETURNING id``
        # -> the winner id; then ``create_api_key`` looks up the just-inserted
        # bootstrap admin's role.
        conn.fetchval = AsyncMock(side_effect=[None, _BOOTSTRAP_WINNER_ID, "admin"])
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        inserts = [
            c for c in conn.execute.call_args_list if "INSERT INTO allowlist" in _sql(c)
        ]
        assert len(inserts) == 1
        # The seeded email must round-trip verbatim.
        assert inserts[0].args[1] == "admin@example.com"

    @pytest.mark.asyncio
    async def test_lost_race_skips_api_key_and_token(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # The empty-users probe cleared, but a concurrent server committed the
        # admin first: the ``INSERT INTO users ... ON CONFLICT DO NOTHING
        # RETURNING id`` returns None. This process must NOT mint a second
        # api_key or publish a token for a credential it does not own -- it just
        # rolls its no-op tx forward and returns.
        token_file = tmp_path / "bootstrap_token"
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(token_file))
        conn = make_conn()
        # Probe -> None (looked empty); users insert RETURNING id -> None (lost).
        conn.fetchval = AsyncMock(side_effect=[None, None])
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        sqls = [_sql(c) for c in conn.execute.call_args_list]
        # No api_key minted, and the tx still committed (no rollback).
        assert not any("INSERT INTO api_keys" in s for s in sqls)
        assert any(s.strip().upper().startswith("COMMIT") for s in sqls)
        assert not any(s.strip().upper().startswith("ROLLBACK") for s in sqls)
        # No token published for a credential this process never created.
        assert not token_file.exists()

    @pytest.mark.asyncio
    async def test_skips_when_env_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(BOOTSTRAP_ADMIN_ENV, raising=False)
        conn = make_conn()
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        # No SQL at all when the env var is missing -- offline tests
        # and dev bootstraps must not require it.
        assert conn.execute.call_count == 0
        assert conn.fetchval.call_count == 0

    @pytest.mark.asyncio
    async def test_skips_when_env_blank(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "   ")
        conn = make_conn()
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        assert conn.execute.call_count == 0

    @pytest.mark.asyncio
    async def test_skips_when_users_present(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Once any user exists the seed must no-op -- the path is
        # "first run only", not "every startup".
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value=1)
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        inserts = [
            c for c in conn.execute.call_args_list if "INSERT INTO allowlist" in _sql(c)
        ]
        assert inserts == []

    @pytest.mark.asyncio
    async def test_refuses_to_seed_a_person_at_a_service_address(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """An address at the service domain names a service account, never a person."""
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "Root@Service.Invalid")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(tmp_path / "bt"))
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value=None)
        with pytest.raises(ValueError, match="service"):
            await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        assert conn.execute.call_count == 0
        assert not (tmp_path / "bt").exists()

    def test_bootstrap_token_file_is_created_private_before_chmod(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # The staged ``.tmp`` carries the same mode-0600 invariant as the
        # final path: a wide-open umask must not race a permission bump.
        # ``stage_token_file`` opens with ``O_CREAT, 0o600`` then
        # chmods to 0o600 explicitly; both steps must land before any
        # readable mode is observable on the file.
        token_path = tmp_path / "nested" / "tokens" / "bootstrap_token"
        tmp_token_path = token_path.with_name("bootstrap_token.tmp")
        original_chmod = Path.chmod
        observed_modes: list[int] = []

        def spy_chmod(path: Path, mode: int) -> None:
            if path == tmp_token_path:
                observed_modes.append(path.stat().st_mode & 0o777)
            original_chmod(path, mode)

        monkeypatch.setattr(Path, "chmod", spy_chmod)
        old_umask = os.umask(0o022)
        try:
            stage_token_file(token_path, "secret")
            publish_token_file(token_path)
        finally:
            os.umask(old_umask)
        assert observed_modes == [0o600]
        assert token_path.read_text() == "secret\n"
        # The staged sibling must be consumed by the rename -- a
        # lingering ``.tmp`` would confuse the next bootstrap.
        assert not tmp_token_path.exists()

    @pytest.mark.asyncio
    async def test_idempotent_on_rerun(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Two back-to-back calls with the same env var. The second
        # call sees a "user already exists" world (in real life: the
        # bootstrap admin has now logged in) and must not double-insert.
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(tmp_path / "bt"))
        conn = make_conn()
        # First call: emptiness probe -> None; ``create_api_key`` role
        # lookup -> "admin". Second call: emptiness probe -> 1 (the
        # bootstrap admin is now present) and the function short-circuits
        # before ``create_api_key``.
        conn.fetchval = AsyncMock(side_effect=[None, _BOOTSTRAP_WINNER_ID, "admin", 1])
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        inserts = [
            c for c in conn.execute.call_args_list if "INSERT INTO allowlist" in _sql(c)
        ]
        assert len(inserts) == 1

    @pytest.mark.asyncio
    async def test_seeds_user_and_api_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Beyond the allowlist row, bootstrap must also create the
        # ``users`` row and an ``api_keys`` row so the operator can
        # call the API immediately (no OAuth flow needed).
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(tmp_path / "bootstrap_token"))
        conn = make_conn()
        conn.fetchval.side_effect = [None, _BOOTSTRAP_WINNER_ID, "admin"]
        policy = _HeardUsers()
        await bootstrap_admin(cast(Conn, conn), policy=policy)
        user_insert = conn.fetchval.await_args_list[1]
        user_id = user_insert.args[1]
        assert isinstance(user_id, uuid.UUID)
        assert user_insert.args[1:] == (user_id, "admin@example.com", "admin")
        assert policy.heard == [(conn, "admin@example.com", "admin")]
        key_insert = next(
            call
            for call in conn.execute.await_args_list
            if "INSERT INTO api_keys" in _sql(call)
        )
        assert key_insert.args[2:4] == (user_id, "bootstrap")
        sqls = [_sql(c) for c in conn.execute.call_args_list]
        # The users insert is a ``fetchval`` now (it reads back ``RETURNING id``
        # to tell the race winner from a loser), so it lands among the queries,
        # not the plain executes.
        fetched = [_sql(c) for c in conn.fetchval.call_args_list]
        assert any("INSERT INTO allowlist" in s for s in sqls)
        assert any("INSERT INTO users" in s for s in fetched)
        assert any("INSERT INTO api_keys" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_writes_token_file_mode_0600(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        token_file = tmp_path / "bootstrap_token"
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(token_file))
        conn = make_conn()
        conn.fetchval = AsyncMock(side_effect=[None, _BOOTSTRAP_WINNER_ID, "admin"])
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        assert token_file.exists()
        # Sensitive: secret is auth-equivalent to a password.
        assert (token_file.stat().st_mode & 0o777) == 0o600
        secret = token_file.read_text().strip()
        # The minted secret carries the ``trax_`` brand prefix that
        # ``generate_token`` stamps on every key.
        assert secret.startswith("trax_")

    @pytest.mark.asyncio
    async def test_token_file_write_failure_rolls_back_bootstrap(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # The api_keys row stores ``secret_hash`` only -- the plaintext
        # is never re-derivable. If the token file write fails AFTER
        # the DB tx commits, the operator is locked out: the gate
        # ``SELECT 1 FROM users`` traps retries into a permanent no-op
        # and the only credential the row authorizes is unrecoverable.
        # The token write is therefore part of the bootstrap unit of
        # work: an OSError must propagate and the surrounding
        # ``tx(conn)`` must ROLLBACK so the operator's retry succeeds.
        bad_path = tmp_path / "nonexistent" / "ro" / "token"
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(bad_path))
        conn = make_conn()
        conn.fetchval = AsyncMock(side_effect=[None, _BOOTSTRAP_WINNER_ID, "admin"])
        original_mkdir = Path.mkdir

        def _failing_mkdir(self: Path, *args: object, **kwargs: object) -> None:
            del self, args, kwargs
            raise OSError("simulated read-only filesystem")

        monkeypatch.setattr(Path, "mkdir", _failing_mkdir)
        try:
            with pytest.raises(OSError, match="simulated read-only filesystem"):
                await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        finally:
            monkeypatch.setattr(Path, "mkdir", original_mkdir)
        sqls = executed_sql(conn)
        assert any(s.strip().upper().startswith("BEGIN") for s in sqls)
        assert any(s.strip().upper().startswith("ROLLBACK") for s in sqls)
        assert not any(s.strip().upper().startswith("COMMIT") for s in sqls)

    @pytest.mark.asyncio
    async def test_commit_failure_leaves_no_orphan_token_file(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # The bootstrap unit-of-work spans two storage layers (DB +
        # filesystem). If the token file is published at its final path
        # BEFORE COMMIT and the commit then fails (connection loss,
        # deadlock, deferred constraint), the rolled-back ``api_keys``
        # row leaves an orphan plaintext token on disk for a credential
        # the DB doesn't know. The fix: write to a sibling ``<final>.tmp``
        # inside the tx and rename to the final path only after COMMIT
        # has returned cleanly. On COMMIT failure the final path stays
        # absent; only the ``.tmp`` may remain (and is then clearly an
        # orphan that the next bootstrap attempt can clear).
        token_file = tmp_path / "bootstrap_token"
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(token_file))
        conn = make_conn()
        conn.fetchval = AsyncMock(side_effect=[None, _BOOTSTRAP_WINNER_ID, "admin"])

        async def execute(sql: str, *args: object) -> str:
            del args
            if sql.strip().upper().startswith("COMMIT"):
                raise RuntimeError("simulated commit failure")
            return "UPDATE 1"

        conn.execute = AsyncMock(side_effect=execute)
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        # The final path must NOT exist: a rolled-back DB tx and a
        # plaintext credential on disk are an unrecoverable mismatch.
        assert not token_file.exists()
        # Any sibling that survived must wear the ``.tmp`` suffix --
        # operator tooling that reads the final-named file can never
        # surface an orphan secret as a live credential.
        leftovers = [p.name for p in tmp_path.iterdir() if p.is_file()]  # noqa: ASYNC240 -- The authentication test uses a blocking fixture to model the server boundary..
        assert all(name.endswith(".tmp") for name in leftovers), leftovers

    @pytest.mark.asyncio
    async def test_rolls_back_users_insert_when_api_key_creation_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Idempotency claim in the docstring depends on the multi-INSERT
        # bootstrap being atomic: if ``create_api_key`` raises after the
        # ``users`` row landed, the gate ``SELECT 1 FROM users`` would
        # see that orphan and permanently no-op on retry. Bootstrap must
        # wrap the sequence in ``tx(conn)`` so the failure rolls back.
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "admin@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(tmp_path / "bt"))
        conn = make_conn()
        conn.fetchval = AsyncMock(side_effect=[None, _BOOTSTRAP_WINNER_ID, "admin"])

        async def boom(*args: object, **kwargs: object) -> NoReturn:
            del args, kwargs
            raise RuntimeError("simulated api_key insert failure")

        monkeypatch.setattr("trackinizer.server.auth.create_api_key", boom)
        with pytest.raises(RuntimeError, match="simulated api_key insert failure"):
            await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        sqls = executed_sql(conn)
        # Atomic bootstrap: BEGIN must precede the INSERTs and ROLLBACK
        # must follow the failure -- the gate row is undone, retry works.
        assert any(s.strip().upper().startswith("BEGIN") for s in sqls)
        assert any(s.strip().upper().startswith("ROLLBACK") for s in sqls)

    @pytest.mark.asyncio
    async def test_lowercases_email_before_insert(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # ``_canonical_allowlist_entry`` (admin UI) lowercases on insert
        # and ``allowlist_match`` lowercases on read, so the bootstrap
        # path must lowercase too -- otherwise "Foo@Bar.com" from env
        # and "foo@bar.com" from the admin UI become two distinct rows
        # (the column literal is case-sensitive) and the admin listing
        # shows duplicates.
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "Foo@Bar.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(tmp_path / "bt"))
        conn = make_conn()
        conn.fetchval = AsyncMock(side_effect=[None, _BOOTSTRAP_WINNER_ID, "admin"])
        await bootstrap_admin(cast(Conn, conn), policy=DefaultPolicy())
        allowlist_inserts = [
            c for c in conn.execute.call_args_list if "INSERT INTO allowlist" in _sql(c)
        ]
        assert len(allowlist_inserts) == 1
        assert allowlist_inserts[0].args[1] == "foo@bar.com"
        # The users insert reads back ``RETURNING id`` via fetchval, so its
        # lowercased email argument lands on the fetchval call, not an execute.
        users_inserts = [
            c for c in conn.fetchval.call_args_list if "INSERT INTO users" in _sql(c)
        ]
        assert len(users_inserts) == 1
        assert users_inserts[0].args[2] == "foo@bar.com"


class _SeedAfterUsersProbe:
    """Connection wrapper that commits a competing admin before the users insert.

    Delegates every attribute to a real connection, but the first
    ``INSERT INTO users`` it sees first commits an identical-email admin row on
    an independent connection -- reproducing the probe-stale window where a
    second server has already won. Used to drive ``bootstrap_admin`` through the
    exact interleaving that triggers K3-BOOTSTRAP-RACE.
    """

    def __init__(self, conn: object, engine: PostgresEngine) -> None:
        self._conn = conn
        self._engine = engine
        self._seeded = False

    async def execute(self, sql: str, *args: object) -> object:
        if not self._seeded and "INSERT INTO users" in sql:
            self._seeded = True
            async with self._engine.acquire() as competitor:
                await competitor.execute(
                    "INSERT INTO users (id, email, name, role, status) "
                    "VALUES ($1, 'race@example.com', 'race', 'admin', 'active')",
                    uuid.uuid4(),
                )
        return await cast(Conn, self._conn).execute(sql, *args)

    def __getattr__(self, name: str) -> object:
        value: object = getattr(self._conn, name)  # pyright: ignore[reportAny] -- the delegated connection surface is intentionally dynamic.
        return value


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("integ_store")
class TestBootstrapAdminRace:
    """Concurrent ``bootstrap_admin`` on empty ``users`` must not crash a server.

    Two servers booting against one ``--engine pg`` database (a redeploy
    overlap) can both pass the empty-``users`` probe before either commits its
    admin row. Without ``ON CONFLICT`` the loser hits the ``users.email``
    unique violation and dies at startup (K3-BOOTSTRAP-RACE). The seed must
    instead converge on exactly one admin row, no exception, regardless of
    interleaving.
    """

    async def test_loser_bootstrap_on_committed_admin_does_not_crash(
        self,
        integ_engine: PostgresEngine,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(BOOTSTRAP_ADMIN_ENV, "race@example.com")
        monkeypatch.setenv(BOOTSTRAP_TOKEN_FILE_ENV, str(tmp_path / "token"))
        async with integ_engine.acquire() as setup_conn:
            await setup_conn.execute("DELETE FROM api_keys")
            await setup_conn.execute("DELETE FROM users")

        # Reproduce the TOCTOU deterministically: between ``bootstrap_admin``'s
        # own empty-``users`` probe and its ``INSERT INTO users``, a competing
        # server commits the admin row. A connection wrapper interposes on the
        # first users-insert -- rather than racing two coroutines on one event
        # loop -- so the probe-stale window is pinned every run. The insert must
        # converge on that row, not crash on the unique constraint.
        async with integ_engine.acquire() as conn_b:
            # The wrapper is a structural Conn stand-in (delegates every attr);
            # cast at the call site so the test exercises the real signature.
            await bootstrap_admin(
                cast(Conn, _SeedAfterUsersProbe(conn_b, integ_engine)),
                policy=DefaultPolicy(),
            )

        async with integ_engine.acquire() as conn:
            admin_count = await conn.fetchval(
                "SELECT count(*) FROM users WHERE email = 'race@example.com'",
            )
        assert admin_count == 1


# ---- session-cookie tests -------------------------------------------------


class _FakeResponse:
    """Minimal stand-in for :class:`fastapi.Response` that satisfies the.

    :class:`session._SetsCookies` Protocol -- captures cookies.

        Signature mirrors the Protocol exactly so structural-typing checkers
        accept it without casts.
    """

    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}

    def set_cookie(
        self,
        key: str,
        value: str = "",
        *,
        max_age: int | None = None,
        httponly: bool = False,
        secure: bool = False,
        samesite: Literal["lax", "strict", "none"] | None = "lax",
        path: str | None = "/",
    ) -> None:
        del max_age, httponly, secure, samesite, path
        self.cookies[key] = value

    def delete_cookie(
        self,
        key: str,
        *,
        path: str = "/",
        httponly: bool = False,
        secure: bool = False,
        samesite: Literal["lax", "strict", "none"] | None = "lax",
    ) -> None:
        del path, httponly, secure, samesite
        self.cookies.pop(key, None)


class TestSessionCookieRoundTrip:
    """The signed-session-cookie helpers must round-trip cleanly."""

    def test_set_and_read_recovers_user_id(self) -> None:
        secret = "test-session-secret-32-bytes-or-so"  # noqa: S105 -- test fixture.
        response = _FakeResponse()
        user_id = uuid.uuid4()
        set_session_cookie(
            response,
            user_id=str(user_id),
            generation=2,
            secret=secret,
            max_age_seconds=600,
        )
        recovered = read_session_cookie(
            {SESSION_COOKIE_NAME: response.cookies[SESSION_COOKIE_NAME]},
            secret=secret,
            max_age_seconds=600,
        )
        assert recovered == (str(user_id), 2)

    def test_expired_cookie_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Forge an expired cookie by lying about the clock during
        # ``set_session_cookie``: itsdangerous stamps the signature time
        # from ``itsdangerous.timed.time.time``, so a backdated clock at
        # sign-time produces a token that the live clock sees as old.
        # ``time`` is monkey-patched by string path -- importing
        # ``itsdangerous.timed.time`` directly trips the private-export
        # type-check warning.
        secret = "another-session-secret"  # noqa: S105 -- test fixture.
        monkeypatch.setattr("itsdangerous.timed.time.time", lambda: 1_000_000.0)
        response = _FakeResponse()
        set_session_cookie(
            response,
            user_id="abc",
            generation=0,
            secret=secret,
            max_age_seconds=600,
        )
        monkeypatch.setattr(
            "itsdangerous.timed.time.time",
            lambda: 1_000_000.0 + 10_000.0,
        )
        assert (
            read_session_cookie(
                {SESSION_COOKIE_NAME: response.cookies[SESSION_COOKIE_NAME]},
                secret=secret,
                max_age_seconds=600,
            )
            is None
        )

    def test_tampered_cookie_returns_none(self) -> None:
        secret = "secret-x"  # noqa: S105 -- test fixture.
        response = _FakeResponse()
        set_session_cookie(
            response,
            user_id="abc",
            generation=0,
            secret=secret,
            max_age_seconds=600,
        )
        # Flip one character in the signed payload, not the final base64
        # signature character where unused pad bits can decode identically.
        cookie = response.cookies[SESSION_COOKIE_NAME]
        head, sep, tail = cookie.partition(".")
        assert sep
        tampered = head[:-1] + ("Z" if head[-1] != "Z" else "A") + sep + tail
        assert (
            read_session_cookie(
                {SESSION_COOKIE_NAME: tampered},
                secret=secret,
                max_age_seconds=600,
            )
            is None
        )

    def test_wrong_secret_returns_none(self) -> None:
        response = _FakeResponse()
        set_session_cookie(
            response,
            user_id="abc",
            generation=0,
            secret="signing-secret",  # noqa: S106 -- test fixture.
            max_age_seconds=600,
        )
        assert (
            read_session_cookie(
                {SESSION_COOKIE_NAME: response.cookies[SESSION_COOKIE_NAME]},
                secret="different-secret",  # noqa: S106 -- test fixture.
                max_age_seconds=600,
            )
            is None
        )

    def test_missing_cookie_returns_none(self) -> None:
        assert (
            read_session_cookie(
                {},
                secret="x",  # noqa: S106 -- test fixture.
                max_age_seconds=600,
            )
            is None
        )


# ---- current_user session/bearer precedence -------------------------------


def _session_cookie_value(
    user_id: uuid.UUID,
    secret: str,
    *,
    generation: int = 0,
) -> str:
    """Build a freshly-signed session cookie for a given ``user_id``."""
    response = _FakeResponse()
    set_session_cookie(
        response,
        user_id=str(user_id),
        generation=generation,
        secret=secret,
        max_age_seconds=600,
    )
    return response.cookies[SESSION_COOKIE_NAME]


def _config_with_session_secret(secret: str) -> Config:
    """Return a :class:`Config` carrying just enough fields for the session path."""
    return Config(session_secret=secret, session_max_age_seconds=600)


@pytest.mark.usefixtures("cheap_scrypt")
class TestUserOf:
    """The resolver behind ``current_user``, which a WebSocket handshake also uses."""

    @pytest.mark.asyncio
    async def test_current_user_answers_what_user_of_answers(self) -> None:
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(secret))]
        request = _request_with(engine, f"Bearer {secret}")

        assert await current_user(request) == await request_user(request)

    @pytest.mark.asyncio
    async def test_a_websocket_handshake_resolves_like_a_request(self) -> None:
        secret, _ = generate_token()
        key_id = uuid.uuid4()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [
            _row(secret_hash=hash_secret(secret), key_id=key_id),
        ]
        handshake = HTTPConnection(
            {
                "type": "websocket",
                "headers": [(b"authorization", f"Bearer {secret}".encode())],
                "app": SimpleNamespace(
                    state=SimpleNamespace(
                        engine=engine,
                        config=Config(),
                        store=Store(cast(DatabaseEngine, engine)),
                    ),
                ),
            },
        )

        assert (await request_user(handshake)).api_key_id == key_id

    @pytest.mark.asyncio
    async def test_auth_disabled_resolves_a_synthetic_admin_with_an_id(self) -> None:
        engine = FakeEngine()

        identity = await request_user(
            _request_with(engine, None, config=Config(auth_disabled=True)),
        )

        assert isinstance(identity.user_id, uuid.UUID)
        assert (identity.role, identity.api_key_id) == ("admin", None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bearer",
        [
            "trax_machine_" + "0" * 32 + "_" + "A" * 43,
            "enr_" + "0" * 32 + "_" + "A" * 43,
            "trax_gpubox_" + "0" * 32 + "_" + "A" * 43,
        ],
    )
    async def test_a_host_secret_gets_the_unknown_bearer_answer(
        self,
        bearer: str,
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            await request_user(_request_with(FakeEngine(), f"Bearer {bearer}"))

        assert (refused.value.status_code, refused.value.detail) == (
            401,
            "invalid bearer token",
        )

    @pytest.mark.asyncio
    async def test_an_unknown_bearer_is_401_invalid_bearer_token(self) -> None:
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = list[dict[str, object]]()

        with pytest.raises(HTTPException) as refused:
            await request_user(_request_with(engine, f"Bearer {secret}"))

        assert (refused.value.status_code, refused.value.detail) == (
            401,
            "invalid bearer token",
        )

    @pytest.mark.asyncio
    async def test_no_credential_is_401_not_authenticated(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await request_user(_request_with(FakeEngine(), None))

        assert (refused.value.status_code, refused.value.detail) == (
            401,
            "not authenticated",
        )

    @pytest.mark.asyncio
    async def test_the_cookie_user_is_the_one_looked_up(self) -> None:
        user_id = uuid.uuid4()
        signing_key = "session-secret-x"
        engine = FakeEngine()
        engine.conn.fetchrow = AsyncMock(
            return_value={
                "id": user_id,
                "email": "u@example.com",
                "role": "writer",
                "status": "active",
                "hosted_domain": None,
            },
        )
        cookie = _session_cookie_value(user_id, signing_key, generation=4)
        request = _request_with(
            engine,
            None,
            cookies={SESSION_COOKIE_NAME: cookie},
            config=_config_with_session_secret(signing_key),
        )

        await request_user(request)

        # The row must hold the generation the cookie was signed at: a logout since
        # raised it, and the row then answers as absent.
        assert engine.conn.fetchrow.call_args.args[1:] == (user_id, 4)

    @pytest.mark.asyncio
    async def test_a_cookie_a_logout_ended_is_not_authenticated(self) -> None:
        user_id = uuid.uuid4()
        signing_key = "session-secret-x"
        engine = FakeEngine()
        # What ``WHERE id = $1 AND session_generation = $2`` finds once it was raised.
        engine.conn.fetchrow = AsyncMock(return_value=None)
        request = _request_with(
            engine,
            None,
            cookies={SESSION_COOKIE_NAME: _session_cookie_value(user_id, signing_key)},
            config=_config_with_session_secret(signing_key),
        )

        with pytest.raises(HTTPException) as refused:
            await request_user(request)

        assert refused.value.status_code == 401

    @pytest.mark.asyncio
    async def test_a_request_without_an_id_logs_an_empty_one(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret, _ = generate_token()
        engine = FakeEngine()
        engine.conn.fetch.return_value = [_row(secret_hash=hash_secret(secret))]
        request = _request_with(engine, f"Bearer {secret}")
        cast(MagicMock, request).state = SimpleNamespace()

        with caplog.at_level(logging.INFO):
            await request_user(request)

        logged = [
            record.__dict__["request_id"]
            for record in caplog.records
            if getattr(record, "event", "") == "trackinizer_auth_completed"
        ]
        assert logged == [""]


class TestEndSession:
    """A logout raises the cookie's user's generation, from the one it was signed at."""

    @pytest.mark.asyncio
    async def test_a_live_cookie_raises_its_users_generation_from_its_own(self) -> None:
        user_id = uuid.uuid4()
        engine = FakeEngine()
        request = _request_with(
            engine,
            None,
            cookies={
                SESSION_COOKIE_NAME: _session_cookie_value(user_id, "k", generation=4),
            },
            config=_config_with_session_secret("k"),
        )

        await end_session(request)

        engine.conn.execute.assert_awaited_once_with(
            "UPDATE users SET session_generation = session_generation + 1 "
            "WHERE id = $1 AND session_generation = $2",
            user_id,
            4,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("forged", [False, True], ids=["no cookie", "forged"])
    async def test_no_live_cookie_changes_nothing(self, *, forged: bool) -> None:
        engine = FakeEngine()
        cookie = _session_cookie_value(uuid.uuid4(), "another key")
        request = _request_with(
            engine,
            None,
            cookies={SESSION_COOKIE_NAME: cookie} if forged else {},
            config=_config_with_session_secret("k"),
        )

        await end_session(request)

        engine.conn.execute.assert_not_awaited()


@pytest.mark.usefixtures("cheap_scrypt")
class TestCurrentUserSession:
    """Session-cookie branch of :func:`current_user`."""

    @pytest.mark.asyncio
    async def test_session_resolves_when_user_active(self) -> None:
        user_id = uuid.uuid4()
        secret = "session-secret-x"  # noqa: S105 -- test fixture.
        engine = FakeEngine()
        engine.conn.fetchrow = AsyncMock(
            return_value={
                "id": user_id,
                "email": "u@example.com",
                "role": "writer",
                "status": "active",
                "hosted_domain": None,
            },
        )
        request = _request_with(
            engine,
            authorization=None,
            cookies={SESSION_COOKIE_NAME: _session_cookie_value(user_id, secret)},
            config=_config_with_session_secret(secret),
        )
        identity = await current_user(request)
        assert identity.user_id == user_id
        assert identity.api_key_id is None
        assert identity.email == "u@example.com"
        assert identity.role == "writer"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "origin", "refused"),
        [
            ("POST", "http://trax.test", False),
            ("DELETE", "http://trax.test", False),
            ("POST", "http://evil.trax.test", True),
            ("PUT", None, True),
            ("GET", "http://evil.trax.test", False),
            ("HEAD", None, False),
        ],
    )
    async def test_a_session_write_from_another_page_is_refused_before_any_lookup(
        self,
        method: str,
        origin: str | None,
        refused: bool,
    ) -> None:
        user_id = uuid.uuid4()
        secret = "session-secret-x"  # noqa: S105 -- test fixture.
        engine = FakeEngine()
        engine.conn.fetchrow = AsyncMock(
            return_value={
                "id": user_id,
                "email": "u@example.com",
                "role": "admin",
                "status": "active",
                "hosted_domain": None,
            },
        )
        request = _request_with(
            engine,
            authorization=None,
            cookies={SESSION_COOKIE_NAME: _session_cookie_value(user_id, secret)},
            config=_config_with_session_secret(secret),
            method=method,
            origin=origin,
        )
        if refused:
            with pytest.raises(HTTPException) as caught:
                await current_user(request)
            assert caught.value.status_code == 403
            engine.conn.fetchrow.assert_not_awaited()
        else:
            assert (await current_user(request)).user_id == user_id

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("cheap_scrypt")
    async def test_a_bearer_write_needs_no_origin(self) -> None:
        engine = FakeEngine()
        request = _request_with(
            engine,
            authorization="Bearer trax_unknown",
            method="POST",
        )
        with pytest.raises(HTTPException) as caught:
            await current_user(request)
        # Refused for the key, which matches nothing, never for the missing Origin.
        assert (caught.value.status_code, caught.value.detail) == (
            401,
            "invalid bearer token",
        )

    @pytest.mark.asyncio
    async def test_session_rejected_when_user_disabled(self) -> None:
        user_id = uuid.uuid4()
        secret = "session-secret-x"  # noqa: S105 -- test fixture.
        engine = FakeEngine()
        engine.conn.fetchrow = AsyncMock(
            return_value={
                "id": user_id,
                "email": "u@example.com",
                "role": "writer",
                "status": "disabled",
            },
        )
        request = _request_with(
            engine,
            authorization=None,
            cookies={SESSION_COOKIE_NAME: _session_cookie_value(user_id, secret)},
            config=_config_with_session_secret(secret),
        )
        with pytest.raises(HTTPException) as exc_info:
            await current_user(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_session_rejected_when_user_missing(self) -> None:
        secret = "session-secret-x"  # noqa: S105 -- test fixture.
        engine = FakeEngine()
        engine.conn.fetchrow = AsyncMock(return_value=None)
        request = _request_with(
            engine,
            authorization=None,
            cookies={SESSION_COOKIE_NAME: _session_cookie_value(uuid.uuid4(), secret)},
            config=_config_with_session_secret(secret),
        )
        with pytest.raises(HTTPException) as exc_info:
            await current_user(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_no_credentials_at_all_is_401(self) -> None:
        # No bearer header, no session cookie -- the canonical 401 path.
        engine = FakeEngine()
        request = _request_with(
            engine,
            authorization=None,
            config=_config_with_session_secret("s"),
        )
        with pytest.raises(HTTPException) as exc_info:
            await current_user(request)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    async def test_a_cookie_is_not_a_session_when_the_app_has_no_config(self) -> None:
        engine = FakeEngine()
        request = _request_with(
            engine,
            authorization=None,
            cookies={SESSION_COOKIE_NAME: _session_cookie_value(uuid.uuid4(), "s")},
        )
        # A test that skips the lifespan leaves the app without a config.
        cast("MagicMock", request).app = SimpleNamespace(
            state=SimpleNamespace(store=Store(cast(DatabaseEngine, engine))),
        )
        with pytest.raises(HTTPException) as exc_info:
            await current_user(request)
        assert exc_info.value.status_code == 401
        engine.conn.fetchrow.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_cookie_older_than_the_ttl_is_not_a_session(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        signing_key = "session-signing-x"
        monkeypatch.setattr("itsdangerous.timed.time.time", lambda: 1_000_000.0)
        cookie = _session_cookie_value(uuid.uuid4(), signing_key)
        monkeypatch.setattr(
            "itsdangerous.timed.time.time",
            lambda: 1_000_000.0 + 10_000.0,
        )
        engine = FakeEngine()
        request = _request_with(
            engine,
            authorization=None,
            cookies={SESSION_COOKIE_NAME: cookie},
            config=_config_with_session_secret(signing_key),
        )
        with pytest.raises(HTTPException) as exc_info:
            await current_user(request)
        assert exc_info.value.status_code == 401
        engine.conn.fetchrow.assert_not_called()

    @pytest.mark.asyncio
    async def test_bearer_wins_when_both_present(self) -> None:
        # An interactive operator with both a browser session and a
        # token loaded in curl must see the *token's* identity; the
        # session cookie is silently ignored so the audit log records
        # the credential actually presented.
        bearer_user_id = uuid.uuid4()
        bearer_key_id = uuid.uuid4()
        session_user_id = uuid.uuid4()
        secret_token, _ = generate_token()
        bearer_row = _row(
            secret_hash=hash_secret(secret_token),
            user_id=bearer_user_id,
            key_id=bearer_key_id,
            email="bearer@example.com",
            role="writer",
        )
        engine = FakeEngine()
        engine.conn.fetch.return_value = [bearer_row]
        # ``fetchrow`` would be hit if the session path ran; assert it
        # doesn't by leaving it as the default ``None`` and verifying
        # the resolved identity is the bearer one.
        request = _request_with(
            engine,
            authorization=f"Bearer {secret_token}",
            cookies={
                SESSION_COOKIE_NAME: _session_cookie_value(
                    session_user_id,
                    "session-secret",
                ),
            },
            config=_config_with_session_secret("session-secret"),
        )
        identity = await current_user(request)
        assert identity.user_id == bearer_user_id
        assert identity.api_key_id == bearer_key_id
        assert identity.email == "bearer@example.com"

    @pytest.mark.asyncio
    async def test_bearer_scheme_is_case_insensitive(self) -> None:
        secret_token, _ = generate_token()
        bearer_key_id = uuid.uuid4()
        bearer_row = _row(
            secret_hash=hash_secret(secret_token),
            user_id=uuid.uuid4(),
            key_id=bearer_key_id,
        )
        engine = FakeEngine()
        engine.conn.fetch.return_value = [bearer_row]
        request = _request_with(
            engine,
            authorization=f"bEaReR {secret_token}",
            cookies={
                SESSION_COOKIE_NAME: _session_cookie_value(
                    uuid.uuid4(),
                    "session-secret",
                ),
            },
            config=_config_with_session_secret("session-secret"),
        )

        identity = await current_user(request)

        assert identity.api_key_id == bearer_key_id
        engine.conn.fetchrow.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_blank_bearer_does_not_fall_back_to_session(self) -> None:
        engine = FakeEngine()
        request = _request_with(
            engine,
            authorization="Bearer    ",
            cookies={
                SESSION_COOKIE_NAME: _session_cookie_value(
                    uuid.uuid4(),
                    "session-secret",
                ),
            },
            config=_config_with_session_secret("session-secret"),
        )

        with pytest.raises(HTTPException) as exc_info:
            await current_user(request)

        assert exc_info.value.status_code == 401
        engine.conn.fetchrow.assert_not_awaited()


# ---- allowlist_match tests ------------------------------------------------


class TestAllowlistMatch:
    """Literal-first, pattern-fallback allowlist resolution."""

    @pytest.mark.asyncio
    async def test_literal_match_returns_role(self) -> None:
        conn = make_conn()
        conn.fetchval.return_value = "admin"
        role = await allowlist_match(cast(Conn, conn), email="alice@example.com")
        assert role == "admin"
        # The first SQL probe must be the literal lookup.
        sql, *args = conn.fetchval.call_args_list[0].args
        assert isinstance(sql, str)
        assert "lower(email_or_pattern) = lower($1)" in sql
        assert args == ["alice@example.com"]
        conn.fetchval.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_literal_match_is_case_insensitive(self) -> None:
        conn = make_conn()

        async def fetchval(sql: str, *args: object) -> str | None:
            del args
            if "lower(email_or_pattern) = lower($1)" in sql:
                return "admin"
            return None

        conn.fetchval = AsyncMock(side_effect=fetchval)
        role = await allowlist_match(cast(Conn, conn), email="alice@example.com")
        assert role == "admin"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("email", ["bob@example.com", "b@example.com"])
    async def test_pattern_match_returns_role(self, email: str) -> None:
        # Literal probe misses (returns None), pattern probe wins.
        conn = make_conn()
        conn.fetchval.side_effect = [None, "writer"]
        role = await allowlist_match(cast(Conn, conn), email=email)
        assert role == "writer"
        # Second probe queries the LIKE-anchored pattern table.
        second_sql = conn.fetchval.call_args_list[1].args[0]
        assert isinstance(second_sql, str)
        assert "LIKE '*@%'" in second_sql
        assert conn.fetchval.call_args_list[1].args[1:] == ("example.com",)

    @pytest.mark.asyncio
    async def test_miss_returns_none(self) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value=None)
        role = await allowlist_match(cast(Conn, conn), email="evil@example.com")
        assert role is None

    @pytest.mark.asyncio
    async def test_email_without_at_returns_none(self) -> None:
        # A malformed email shouldn't crash the pattern lookup; the
        # function must short-circuit on a missing ``@`` rather than
        # passing an empty domain to the SQL.
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value=None)
        role = await allowlist_match(cast(Conn, conn), email="no-at-symbol")
        assert role is None
        conn.fetchval.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "email",
        ["campaign@service.invalid", "Campaign@Service.INVALID", "a@b@service.invalid"],
    )
    async def test_a_service_address_is_never_admitted_and_the_table_is_not_read(
        self,
        email: str,
    ) -> None:
        """A row naming the address, or ``*@service.invalid``, admits no one."""
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="admin")
        assert await allowlist_match(cast(Conn, conn), email=email) is None
        conn.fetchval.assert_not_called()

    @pytest.mark.asyncio
    async def test_another_domain_is_still_looked_up(self) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="writer")
        role = await allowlist_match(cast(Conn, conn), email="ada@example.com")
        assert role == "writer"


class TestEffectiveRole:
    """Pure :func:`effective_role` semantics.

    Returns the floor under :data:`ROLE_ORDER`.
    """

    def test_returns_min_when_user_stronger(self) -> None:
        assert effective_role("admin", "writer") == "writer"
        assert effective_role("admin", "viewer") == "viewer"
        assert effective_role("writer", "viewer") == "viewer"

    def test_returns_min_when_key_stronger(self) -> None:
        assert effective_role("writer", "admin") == "writer"
        assert effective_role("viewer", "admin") == "viewer"
        assert effective_role("viewer", "writer") == "viewer"

    def test_equal_roles_pass_through(self) -> None:
        for r in ("viewer", "writer", "admin"):
            assert effective_role(r, r) == r


# ---- create_api_key + set_api_key_role tests ------------------------------


@pytest.mark.usefixtures("cheap_scrypt")
class TestCreateApiKey:
    """Unit-level ceiling enforcement for :func:`create_api_key`."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enrolled", [False, True])
    async def test_defaults_to_user_role(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        enrolled: bool,
    ) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="writer")
        user_id, expected_key = uuid.uuid4(), uuid.uuid4()
        host_id = uuid.uuid4() if enrolled else None
        monkeypatch.setattr(auth, "uuid", SimpleNamespace(uuid4=lambda: expected_key))
        # A non-binding admin ceiling: the default still caps at the user role.
        key_id, secret, prefix, role = await create_api_key(
            cast(Conn, conn),
            user_id=user_id,
            name="laptop",
            ceiling="admin",
            host_id=host_id,
        )
        assert (key_id, role) == (expected_key, "writer")
        assert conn.fetchval.await_args is not None
        assert conn.fetchval.await_args.args[1:] == (user_id,)
        insert = conn.execute.await_args
        assert insert is not None
        stored_hash = insert.args[4]
        assert isinstance(stored_hash, str)
        assert verify_secret(secret, stored_hash)
        assert insert.args[1:] == (
            expected_key,
            user_id,
            "laptop",
            stored_hash,
            prefix,
            "writer",
            None,
            host_id,
        )

    @pytest.mark.asyncio
    async def test_accepts_role_at_or_below_ceiling(self) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="admin")
        _key_id, _secret, _prefix, role = await create_api_key(
            cast(Conn, conn),
            user_id=uuid.uuid4(),
            name="ro",
            role="viewer",
            ceiling="admin",
        )
        assert role == "viewer"

    @pytest.mark.asyncio
    async def test_rejects_role_above_ceiling(self) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="writer")
        with pytest.raises(RoleCeilingError, match=r"'admin'.*'writer'"):
            await create_api_key(
                cast(Conn, conn),
                user_id=uuid.uuid4(),
                name="bad",
                role="admin",
                ceiling="writer",
            )
        # And no INSERT fires when the ceiling check rejects.
        sqls = [_sql(c) for c in conn.execute.call_args_list]
        assert not any("INSERT INTO api_keys" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_lookup_error_when_user_missing(self) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value=None)
        with pytest.raises(LookupError):
            await create_api_key(
                cast(Conn, conn),
                user_id=uuid.uuid4(),
                name="x",
                ceiling="writer",
            )

    @pytest.mark.asyncio
    async def test_ceiling_caps_below_user_role(self) -> None:
        # The owning user is an admin, but the presented credential is
        # viewer-scoped: minting admin must fail on the ceiling, not the
        # user's standing role. This is the privilege-escalation guard.
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="admin")
        with pytest.raises(RoleCeilingError):
            await create_api_key(
                cast(Conn, conn),
                user_id=uuid.uuid4(),
                name="bad",
                role="admin",
                ceiling="viewer",
            )
        sqls = [_sql(c) for c in conn.execute.call_args_list]
        assert not any("INSERT INTO api_keys" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_ceiling_defaults_the_minted_role(self) -> None:
        # With no explicit role, the mint defaults to the effective ceiling
        # (the weaker of user role and ceiling), not the user's role.
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="admin")
        _key_id, _secret, _prefix, role = await create_api_key(
            cast(Conn, conn),
            user_id=uuid.uuid4(),
            name="scoped",
            ceiling="viewer",
        )
        assert role == "viewer"


def _minter(
    *,
    read: set[str],
    opening: set[str],
    pinned: str | None = None,
    key: bool = False,
) -> AuthIdentity:
    """Build the identity of a caller minting a key, session-authed unless ``key``."""
    return AuthIdentity(
        user_id=uuid.uuid4(),
        api_key_id=uuid.uuid4() if key else None,
        email="ada@example.com",
        role="admin",
        read_audiences=frozenset(read),
        open_audiences=frozenset(opening),
        pinned_audience=pinned,
    )


async def _mint(
    minter: AuthIdentity,
    *,
    open_into: str | None = None,
) -> list[MockCall]:
    """Mint a key as ``minter``; return the INSERT calls it made."""
    conn = make_conn()
    conn.fetchval = AsyncMock(return_value="admin")
    await create_api_key(
        cast(Conn, conn),
        user_id=minter.user_id,
        name="k",
        ceiling="admin",
        open_into=open_into,
        minter=minter,
    )
    return [c for c in conn.execute.call_args_list if "INSERT" in _sql(c)]


@pytest.mark.usefixtures("cheap_scrypt")
class TestCreateApiKeyAudiences:
    """A key's pin stays inside what its minter opens into."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", [False, True])
    async def test_the_insert_carries_the_requested_pin(self, *, key: bool) -> None:
        minter = _minter(read={"open", "staff"}, opening={"open", "staff"}, key=key)
        (insert,) = await _mint(minter, open_into="staff")
        assert insert.args[7] == "staff"

    @pytest.mark.asyncio
    async def test_a_browser_mint_with_no_request_leaves_the_key_unpinned(self) -> None:
        minter = _minter(read={"open", "staff"}, opening={"open", "staff"})
        (insert,) = await _mint(minter)
        assert insert.args[7] is None

    @pytest.mark.asyncio
    async def test_a_pin_outside_the_minters_open_set_is_refused(self) -> None:
        minter = _minter(read={"open"}, opening={"open"})
        with pytest.raises(AudienceCeilingError, match="staff"):
            await _mint(minter, open_into="staff")

    @pytest.mark.asyncio
    async def test_a_refused_mint_inserts_nothing(self) -> None:
        minter = _minter(read={"open"}, opening={"open"})
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="admin")
        with pytest.raises(AudienceCeilingError):
            await create_api_key(
                cast(Conn, conn),
                user_id=minter.user_id,
                name="k",
                ceiling="admin",
                open_into="staff",
                minter=minter,
            )
        assert not any("INSERT" in _sql(c) for c in conn.execute.call_args_list)

    @pytest.mark.asyncio
    async def test_a_key_minting_a_key_passes_its_own_pin_on(self) -> None:
        """A pinned key cannot shed its pin by minting a key with none."""
        minter = _minter(read={"open"}, opening={"open"}, pinned="open", key=True)
        (insert,) = await _mint(minter)
        assert insert.args[7] == "open"

    @pytest.mark.asyncio
    async def test_an_unpinned_key_mints_an_unpinned_key(self) -> None:
        minter = _minter(read={"open"}, opening={"open"}, key=True)
        (insert,) = await _mint(minter)
        assert insert.args[7] is None

    @pytest.mark.asyncio
    async def test_a_staff_pinned_key_keeps_its_pin_when_the_owner_lost_staff(
        self,
    ) -> None:
        minter = _minter(read={"open"}, opening=set(), pinned="staff", key=True)
        (insert,) = await _mint(minter)
        assert insert.args[7] == "staff"


class TestKeyWithinCaller:
    """A pinned key manages its own key and keys pinned inside its open set."""

    @classmethod
    async def _within(
        cls,
        caller: AuthIdentity,
        *,
        target: str | None,
        absent: bool = False,
        key_id: uuid.UUID | None = None,
    ) -> tuple[bool, int]:
        """Run the check against a target key's pin (``absent``: no such key)."""
        conn = make_conn()
        conn.fetchrow = AsyncMock(
            return_value=None if absent else {"open_into": target},
        )
        key_id = key_id or uuid.uuid4()
        within = await key_within_caller(
            cast(Conn, conn),
            identity=caller,
            key_id=key_id,
        )
        if conn.fetchrow.await_count:
            assert conn.fetchrow.await_args is not None
            assert conn.fetchrow.await_args.args[1:] == (key_id, caller.user_id)
        return within, conn.fetchrow.await_count

    @pytest.mark.asyncio
    async def test_a_session_and_an_unpinned_key_manage_any_key_unasked(self) -> None:
        for caller in (
            _minter(read={"open"}, opening={"open"}),
            _minter(read={"open", "staff"}, opening={"open", "staff"}, key=True),
        ):
            assert await self._within(caller, target=None) == (True, 0)

    @pytest.mark.asyncio
    async def test_a_pinned_key_manages_its_own_key(self) -> None:
        caller = _minter(read={"open"}, opening={"open"}, pinned="open", key=True)
        assert caller.api_key_id is not None
        within = await self._within(caller, target=None, key_id=caller.api_key_id)
        assert within == (True, 0)

    @pytest.mark.asyncio
    async def test_a_pinned_key_manages_only_a_key_pinned_inside_its_open_set(
        self,
    ) -> None:
        caller = _minter(
            read={"open", "staff"},
            opening={"staff"},
            pinned="staff",
            key=True,
        )
        assert (await self._within(caller, target=None))[0] is False
        assert (await self._within(caller, target="open"))[0] is False
        assert (await self._within(caller, target="staff"))[0] is True

    @pytest.mark.asyncio
    async def test_an_absent_key_passes_so_the_route_answers_404(self) -> None:
        caller = _minter(read={"open"}, opening={"open"}, pinned="open", key=True)
        assert (await self._within(caller, target=None, absent=True))[0] is True


class TestRevokeApiKey:
    """The UPDATE is scoped to the owner's live keys."""

    @pytest.mark.asyncio
    async def test_reports_whether_one_live_key_was_revoked(self) -> None:
        conn = make_conn()
        user_id = uuid.uuid4()
        key_id = uuid.uuid4()
        conn.execute = AsyncMock(return_value="UPDATE 1")
        assert await revoke_api_key(cast(Conn, conn), key_id=key_id, user_id=user_id)
        assert _sql(conn.execute.call_args) == (
            "UPDATE api_keys SET revoked_at = clock_timestamp() "
            "WHERE id = $1 AND user_id = $2 AND revoked_at IS NULL"
        )
        assert conn.execute.call_args.args[1:] == (key_id, user_id)
        conn.execute = AsyncMock(return_value="UPDATE 0")
        assert not await revoke_api_key(
            cast(Conn, conn),
            key_id=key_id,
            user_id=user_id,
        )


class TestRequireRole:
    """The dependency passes a role at or above the minimum and 403s below it."""

    @pytest.mark.asyncio
    async def test_a_weaker_role_is_403_and_an_equal_one_passes(self) -> None:
        writer = _minter(read={"open"}, opening={"open"})
        writer = AuthIdentity(
            user_id=writer.user_id,
            api_key_id=None,
            email=writer.email,
            role="writer",
        )
        assert await require_role("writer")(writer) is writer
        assert await require_role("viewer")(writer) is writer
        with pytest.raises(HTTPException) as caught:
            await require_role("admin")(writer)
        assert (caught.value.status_code, caught.value.detail) == (
            403,
            "role 'writer' insufficient; need 'admin'",
        )


class TestSetApiKeyRole:
    """Unit-level ceiling enforcement for :func:`set_api_key_role`."""

    @pytest.mark.asyncio
    async def test_updates_when_at_or_below_ceiling(self) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="writer")
        conn.execute = AsyncMock(return_value="UPDATE 1")
        key_id, user_id = uuid.uuid4(), uuid.uuid4()
        updated = await set_api_key_role(
            cast(Conn, conn),
            key_id=key_id,
            user_id=user_id,
            role="writer",
            ceiling="admin",
        )
        assert updated is True
        assert conn.fetchval.await_args is not None
        assert conn.fetchval.await_args.args[1:] == (user_id,)
        assert conn.execute.await_args is not None
        assert conn.execute.await_args.args[1:] == (key_id, user_id, "writer")

    @pytest.mark.asyncio
    async def test_rejects_above_ceiling(self) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="writer")
        with pytest.raises(RoleCeilingError):
            await set_api_key_role(
                cast(Conn, conn),
                key_id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                role="admin",
                ceiling="writer",
            )
        # The UPDATE must not have run.
        sqls = [_sql(c) for c in conn.execute.call_args_list]
        assert not any("UPDATE api_keys" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_returns_false_when_row_not_owned(self) -> None:
        conn = make_conn()
        conn.fetchval = AsyncMock(return_value="writer")
        conn.execute = AsyncMock(return_value="UPDATE 0")
        updated = await set_api_key_role(
            cast(Conn, conn),
            key_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            role="viewer",
            ceiling="writer",
        )
        assert updated is False

    @pytest.mark.asyncio
    async def test_ceiling_caps_retier_below_user_role(self) -> None:
        # Admin user, viewer-scoped presenting credential, owned live key:
        # promoting to admin must fail on the ceiling, not the user's role.
        conn = make_conn()
        conn.fetchval = AsyncMock(side_effect=["admin", 1])
        key_id, user_id = uuid.uuid4(), uuid.uuid4()
        with pytest.raises(RoleCeilingError):
            await set_api_key_role(
                cast(Conn, conn),
                key_id=key_id,
                user_id=user_id,
                role="admin",
                ceiling="viewer",
            )
        assert [call.args[1:] for call in conn.fetchval.await_args_list] == [
            (user_id,),
            (key_id, user_id),
        ]
        sqls = [_sql(c) for c in conn.execute.call_args_list]
        assert not any("UPDATE api_keys SET role" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_above_ceiling_on_an_absent_key_is_not_found_not_forbidden(
        self,
    ) -> None:
        # A 403 here would tell a prober the key exists.
        conn = make_conn()
        conn.fetchval = AsyncMock(side_effect=["writer", None])
        key_id, user_id = uuid.uuid4(), uuid.uuid4()
        updated = await set_api_key_role(
            cast(Conn, conn),
            key_id=key_id,
            user_id=user_id,
            role="admin",
            ceiling="admin",
        )
        assert updated is False
        assert [call.args[1:] for call in conn.fetchval.await_args_list] == [
            (user_id,),
            (key_id, user_id),
        ]
        sqls = [_sql(c) for c in conn.execute.call_args_list]
        assert not any("UPDATE api_keys SET role" in s for s in sqls)


class TestApiKeyListing:
    @pytest.mark.asyncio
    async def test_lists_only_the_users_keys_without_their_hash(self) -> None:
        conn = make_conn()
        user_id, key_id = uuid.uuid4(), uuid.uuid4()
        conn.fetch = AsyncMock(return_value=[{"id": key_id, "name": "laptop"}])
        assert await list_api_keys(cast(Conn, conn), user_id=user_id) == [
            {"id": key_id, "name": "laptop"},
        ]
        call = conn.fetch.call_args
        assert call is not None
        sql = _sql(call)
        assert "WHERE user_id = $1" in sql
        assert "secret_hash" not in sql
        assert call.args[1:] == (user_id,)


class TestAssertAccountActive:
    @pytest.mark.asyncio
    async def test_an_active_user_passes(self) -> None:
        engine = FakeEngine()
        engine.conn.fetchval = AsyncMock(return_value=1)
        await assert_account_active(cast(DatabaseEngine, engine), "ada@example.com")
        assert engine.conn.fetchval.call_args is not None
        assert engine.conn.fetchval.call_args.args[1:] == ("ada@example.com",)

    @pytest.mark.asyncio
    async def test_an_inactive_or_unknown_account_is_422(self) -> None:
        engine = FakeEngine()
        engine.conn.fetchval = AsyncMock(return_value=None)
        with pytest.raises(HTTPException) as caught:
            await assert_account_active(cast(DatabaseEngine, engine), "x@example.com")
        assert caught.value.status_code == 422
        assert "'x@example.com' is not an active user" in caught.value.detail


class TestSeedNoAuthUser:
    @pytest.mark.parametrize(
        ("inserted", "told"),
        [(uuid.uuid4(), True), (None, False)],
    )
    @pytest.mark.asyncio
    async def test_the_policy_hears_of_the_user_only_when_it_is_new(
        self,
        inserted: uuid.UUID | None,
        told: bool,
    ) -> None:
        conn = make_conn()
        conn.fetchval.return_value = inserted
        policy = _HeardUsers()
        await seed_no_auth_user(cast(Conn, conn), policy=policy)
        identity = await current_user(
            _request_with(FakeEngine(), None, config=Config(auth_disabled=True)),
        )
        assert [call.args[1:] for call in conn.fetchval.await_args_list] == [
            (identity.user_id, identity.email),
        ]
        sql = executed_sql(conn)
        assert (sql[0], sql[-1]) == ("BEGIN", "COMMIT")
        assert policy.heard == ([(conn, "no-auth@localhost", "admin")] if told else [])


class _HeardUsers:
    """An access policy that records each new user it is told of."""

    def __init__(self) -> None:
        self.heard: list[tuple[Conn, str, str]] = []

    async def on_user(self, conn: Conn, *, email: str, role: str) -> None:
        self.heard.append((conn, email, role))


class TestCredentialEdges:
    def test_a_bare_bearer_scheme_offers_a_blank_secret(self) -> None:
        request = _request_with(FakeEngine(), "Bearer")
        assert auth.extract_bearer(request) == ""

    @pytest.mark.asyncio
    async def test_a_session_cookie_naming_no_uuid_is_no_session(self) -> None:
        secret = "session-secret-x"  # noqa: S105 -- test fixture.
        response = _FakeResponse()
        set_session_cookie(
            response,
            user_id="not-a-uuid",
            generation=0,
            secret=secret,
            max_age_seconds=600,
        )
        request = _request_with(
            FakeEngine(),
            authorization=None,
            cookies={SESSION_COOKIE_NAME: response.cookies[SESSION_COOKIE_NAME]},
            config=_config_with_session_secret(secret),
        )
        assert auth._try_read_session(request) is None

    @pytest.mark.asyncio
    async def test_a_cache_hit_without_a_key_is_refused(self) -> None:
        store = Store(cast(DatabaseEngine, FakeEngine()))
        with pytest.raises(ValueError, match="key_id is not None"):
            await auth._bump_last_used(store, None)


class TestProcessKeys:
    """A key minted for an agent process is found again by the name holding its id."""

    @pytest.fixture
    def cheap_scrypt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("trackinizer.server.auth._SCRYPT_N", 2)

    async def _keys(
        self,
        store: Store,
        *names: tuple[str, uuid.UUID | None],
    ) -> list[uuid.UUID]:
        """Give one writer a key of each name, bound to each host; return their ids."""
        user_id = uuid.uuid4()
        async with store.engine.acquire() as conn:
            await conn.execute(
                "INSERT INTO users (id, email, name, role, status) "
                "VALUES ($1, 'ada@x.y', 'n', 'writer', 'active')",
                user_id,
            )
            return [
                (
                    await create_api_key(
                        conn,
                        user_id=user_id,
                        name=name,
                        ceiling="writer",
                        host_id=host_id,
                    )
                )[0]
                for name, host_id in names
            ]

    async def _hosts(self, store: Store, count: int) -> list[uuid.UUID]:
        async with store.engine.acquire() as conn:
            return [
                from_plain(
                    await conn.fetchval(
                        "INSERT INTO hosts (name, updated_by) VALUES ($1, 'x') "
                        "RETURNING id",
                        f"h{index}",
                    ),
                    uuid.UUID,
                )
                for index in range(count)
            ]

    async def _live(self, store: Store, keys: list[uuid.UUID]) -> list[bool]:
        async with store.engine.acquire() as conn:
            return [
                await conn.fetchval(
                    "SELECT revoked_at IS NULL FROM api_keys WHERE id = $1",
                    key,
                )
                is True
                for key in keys
            ]

    @pytest.mark.db_pglite
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.usefixtures("cheap_scrypt")
    async def test_the_live_process_keys_name_their_processes_and_no_other_key(
        self,
        store: Store,
    ) -> None:
        (host,) = await self._hosts(store, 1)
        live, revoked, before = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=4)
        keys = await self._keys(
            store,
            (process_key_name(live, session_id=_OWN_SESSION), host),
            (process_key_name(revoked, session_id=_OWN_SESSION), host),
            ("a device login", host),
            (process_key_name(uuid.UUID(int=3), session_id=_OWN_SESSION), None),
            # Named before keys named their session.
            (f"agent process {before}", host),
        )
        async with store.engine.acquire() as conn:
            _ = await revoke_process_key(conn, process_id=revoked)
            found = await live_process_keys(conn)
            # A person's own key named so is no process's: no stop of one revokes it.
            mine = await revoke_process_key(conn, process_id=uuid.UUID(int=3))

        assert sorted(found) == [live, before]
        assert mine == []
        assert await self._live(store, keys) == [True, False, True, True, True]

    @pytest.mark.db_pglite
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.usefixtures("cheap_scrypt")
    async def test_a_process_is_minted_for_by_a_key_bound_to_its_host_alone(
        self,
        store: Store,
    ) -> None:
        """A person's own key named for a process locks no process out."""
        (host,) = await self._hosts(store, 1)
        minted, before, named = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
        _ = await self._keys(
            store,
            (process_key_name(minted, session_id=_OWN_SESSION), host),
            (f"agent process {before}", host),
            (process_key_name(named, session_id=_OWN_SESSION), None),
        )
        async with store.engine.acquire() as conn:
            _ = await revoke_process_key(conn, process_id=minted)
            found = [
                await process_key_minted(conn, process_id=process)
                for process in (minted, before, named, uuid.UUID(int=4))
            ]

        assert found == [True, True, False, False]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("cheap_scrypt")
    async def test_foreground_key_uses_a_server_generated_prefix(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        engine = FakeEngine()
        engine.conn.fetchval.return_value = "writer"
        entropy = MagicMock(wraps=secrets.token_urlsafe)
        monkeypatch.setattr(secrets, "token_urlsafe", entropy)
        user = uuid.UUID(int=7)
        name = process_key_name(uuid.UUID(int=8), session_id=_OWN_SESSION)

        _, secret, prefix, role = await create_api_key(
            engine.conn,
            user_id=user,
            name=name,
            ceiling="writer",
            foreground=True,
        )

        assert secret.startswith("enr_run_")
        assert len(secret.removeprefix("enr_run_")) == 43
        assert prefix == secret[:TOKEN_PREFIX_LEN]
        assert role == "writer"
        entropy.assert_called_once_with(32)
        (write,) = engine.conn.execute.await_args_list
        assert write.args[0] == (
            "INSERT INTO api_keys "
            "(id, user_id, name, secret_hash, prefix, role, open_into, host_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)"
        )
        stored_hash = cast(str, write.args[4])
        assert verify_secret(secret, stored_hash)
        assert write.args[2:] == (user, name, stored_hash, prefix, role, None, None)

    def test_the_name_holds_the_process_and_its_session(self) -> None:
        process = uuid.UUID(int=7)
        assert (
            process_key_name(process, session_id=_OWN_SESSION)
            == f"agent process {process} for session {_OWN_SESSION}"
        )

    @pytest.mark.asyncio
    async def test_a_process_is_minted_for_when_a_host_bound_key_is_named_for_it(
        self,
    ) -> None:
        process = uuid.UUID(int=1)
        minted = vetted_sql(
            "SELECT 1 FROM api_keys AS credential "
            "WHERE starts_with(credential.name, $1) AND ",
            PROCESS_KEY_SQL,
            " AND credential.host_id IS NOT NULL",
        )
        engine = ExchangeEngine(
            *(
                Says(
                    method="fetchval",
                    sql=minted,
                    args=(f"agent process {process}",),
                    answer=answer,
                )
                for answer in (1, None)
            ),
        )

        found = [
            await process_key_minted(engine.conn, process_id=process) for _ in (1, 2)
        ]

        assert found == [True, False]
        assert engine.done

    @pytest.mark.asyncio
    async def test_the_live_process_keys_are_read_by_the_process_each_is_named_for(
        self,
    ) -> None:
        named, before, host = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
        engine = ExchangeEngine(
            Says(
                method="fetch",
                sql=vetted_sql(
                    "SELECT credential.name, credential.host_id "
                    "FROM api_keys AS credential "
                    "WHERE credential.revoked_at IS NULL AND ",
                    PROCESS_KEY_SQL,
                ),
                answer=[
                    {
                        "name": process_key_name(named, session_id=_OWN_SESSION),
                        "host_id": host,
                    },
                    {"name": f"agent process {before}", "host_id": host},
                ],
            ),
        )

        assert await live_process_keys(engine.conn) == [named, before]
        assert engine.done

    @pytest.mark.asyncio
    async def test_a_revoke_returns_each_key_it_revoked_for_the_cache_to_forget(
        self,
    ) -> None:
        process, host, key = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
        by_name = vetted_sql(
            "UPDATE api_keys AS credential SET revoked_at = clock_timestamp() "
            "WHERE starts_with(credential.name, $1) "
            "AND credential.revoked_at IS NULL AND ",
            PROCESS_KEY_SQL,
            " AND ($2::uuid IS NULL OR credential.host_id = $2::uuid) "
            "RETURNING credential.id",
        )
        engine = ExchangeEngine(
            Says(
                method="fetch",
                sql=by_name,
                args=(f"agent process {process}", host),
                answer=[{"id": key}],
            ),
            Says(
                method="fetch",
                sql=by_name,
                args=(f"agent process {process}", None),
                answer=[],
            ),
        )

        revoked = await revoke_process_key(
            engine.conn,
            process_id=process,
            host_id=host,
        )
        none = await revoke_process_key(engine.conn, process_id=process)

        assert (revoked, none) == ([key], [])
        assert engine.done

    @pytest.mark.asyncio
    async def test_a_hosts_revoke_returns_each_process_key_it_revoked(self) -> None:
        host, keys = uuid.UUID(int=2), [uuid.UUID(int=3), uuid.UUID(int=4)]
        engine = ExchangeEngine(
            Says(
                method="fetch",
                sql=vetted_sql(
                    "UPDATE api_keys AS credential SET revoked_at = clock_timestamp() "
                    "WHERE credential.host_id = $1 AND credential.revoked_at IS NULL AND ",
                    PROCESS_KEY_SQL,
                    " RETURNING credential.id",
                ),
                args=(host,),
                answer=[{"id": key} for key in keys],
            ),
        )

        assert await revoke_host_process_keys(engine.conn, host_id=host) == keys
        assert engine.done

    @pytest.mark.db_pglite
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.usefixtures("cheap_scrypt")
    async def test_a_process_key_is_revoked_by_its_name_and_no_other(
        self,
        store: Store,
    ) -> None:
        process, other = uuid.UUID(int=1), uuid.UUID(int=2)
        (host,) = await self._hosts(store, 1)
        keys = await self._keys(
            store,
            (process_key_name(process, session_id=_OWN_SESSION), host),
            (process_key_name(other, session_id=_OWN_SESSION), host),
            ("laptop", host),
        )

        async with store.engine.acquire() as conn:
            assert await revoke_process_key(conn, process_id=process) == keys[:1]
            assert await revoke_process_key(conn, process_id=process) == []

        assert await self._live(store, keys) == [False, True, True]

    @pytest.mark.db_pglite
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.usefixtures("cheap_scrypt")
    async def test_a_daemon_reaches_only_a_key_bound_to_its_own_host(
        self,
        store: Store,
    ) -> None:
        process = uuid.UUID(int=1)
        host, other = await self._hosts(store, 2)
        keys = await self._keys(
            store,
            (process_key_name(process, session_id=_OWN_SESSION), host),
        )

        async with store.engine.acquire() as conn:
            assert (
                await revoke_process_key(conn, process_id=process, host_id=other) == []
            )
        assert await self._live(store, keys) == [True]
        async with store.engine.acquire() as conn:
            assert (
                await revoke_process_key(conn, process_id=process, host_id=host) == keys
            )

        assert await self._live(store, keys) == [False]

    @pytest.mark.db_pglite
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.usefixtures("cheap_scrypt")
    async def test_a_host_out_of_service_loses_its_process_keys_alone(
        self,
        store: Store,
    ) -> None:
        host, other = await self._hosts(store, 2)
        keys = await self._keys(
            store,
            (process_key_name(uuid.UUID(int=1), session_id=_OWN_SESSION), host),
            (process_key_name(uuid.UUID(int=2), session_id=_OWN_SESSION), other),
            ("a device login", host),
            (process_key_name(uuid.UUID(int=3), session_id=_OWN_SESSION), None),
        )

        async with store.engine.acquire() as conn:
            assert await revoke_host_process_keys(conn, host_id=host) == keys[:1]

        assert await self._live(store, keys) == [False, True, True, True]

    @pytest.mark.db_pglite
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.usefixtures("cheap_scrypt")
    async def test_a_hosts_logins_are_revoked_and_its_process_keys_kept(
        self,
        store: Store,
    ) -> None:
        host, other = await self._hosts(store, 2)
        keys = await self._keys(
            store,
            ("a device login", host),
            ("client@h0", host),
            (process_key_name(uuid.UUID(int=1), session_id=_OWN_SESSION), host),
            ("a device login", other),
            ("laptop", None),
        )

        async with store.engine.acquire() as conn:
            revoked = await revoke_host_login_keys(conn, host_id=host)
            again = await revoke_host_login_keys(conn, host_id=host)

        assert (sorted(revoked), again) == (sorted(keys[:2]), [])
        assert await self._live(store, keys) == [False, False, True, True, True]


def _sql(call: MockCall) -> str:
    """Return a recorded SQL argument after narrowing the mock call boundary."""
    sql = call.args[0]
    assert isinstance(sql, str)
    return sql


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
