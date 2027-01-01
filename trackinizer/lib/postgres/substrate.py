"""Shared Postgres substrate implementations.

The ``DatabaseEngine`` Protocol defines a small surface -- async context manager
yielding a connection-pool ``acquire()`` + LISTEN/NOTIFY pub/sub. Two
concrete implementations satisfy it:

- ``PGliteEngine`` runs Postgres in-process via ``py-pglite`` (WASM).
  Default substrate; zero setup, single connection.
- ``PostgresEngine`` connects to an external Postgres via DSN with a
  proper asyncpg connection pool and native ``LISTEN/NOTIFY`` fan-out.

Both forward notifications through an in-process ``_LocalBus`` so
consumers can ``listen()`` uniformly (PGlite has no cross-connection
NOTIFY; PostgresEngine bridges the dedicated listener into the same bus).
"""

from __future__ import annotations

from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    ExitStack,
    asynccontextmanager,
    suppress,
)
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol, Self, cast

import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import uuid

from asyncpg import Connection, Record, pool
from asyncpg.pool import PoolConnectionProxy
from py_pglite import PGliteConfig, PGliteManager

import asyncpg

from trackinizer.lib.files import tempclaim
from trackinizer.lib.userdirs import cache_dir


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
    from subprocess import Popen


_CWD: Final[Path] = Path(__file__).resolve().parent
_LOGGER: Final = logging.getLogger(__name__)


class PoolAcquireTimeoutError(TimeoutError):
    """Raised when acquiring a Postgres pool connection exceeds ``acquire_timeout``."""


type Conn = PoolConnectionProxy[Record] | Connection[Record]


"""An ``asyncpg`` connection -- pool-borrowed proxy or standalone."""


class DatabaseEngine(Protocol):
    """Postgres-protocol substrate: connection-pool acquire + pub/sub bus.

    The only seam between PGlite (in-process) and real Postgres. Callers stay dialect-agnostic by depending only on this Protocol.
    """

    async def __aenter__(self) -> Self:
        """Start the substrate (spawn PGlite or open the asyncpg pool)."""
        ...

    async def __aexit__(self, *exc: object) -> None:
        """Tear down the substrate and release all resources."""
        ...

    def acquire(self) -> AbstractAsyncContextManager[Conn]:
        """Borrow a connection for the duration of an ``async with`` block.

        Not reentrant: nesting ``acquire`` within an active ``acquire`` from
        the same task is unsupported. The single-connection PGlite substrate
        raises ``RuntimeError`` rather than deadlocking on a held lock.

        Returns:
          ctx: Async context manager yielding a ``Conn`` that is returned
            to the pool (or closed) on exit.

        """
        ...

    async def notify(self, channel: str, payload: str) -> None:
        """Publish ``payload`` on ``channel`` to all live listeners.

        Args:
          channel: Channel name; matches a string passed to ``listen``.
          payload: Message body; opaque to the bus (usually a row id).

        """
        ...

    def listen(self, channel: str) -> AsyncGenerator[str, None]:
        """Subscribe to ``channel`` and yield each published payload.

        Args:
          channel: Channel name; matches a string passed to ``notify``.


        Returns:
          result: The AsyncGenerator[str, None].

        Yields:
          payload: One message body per ``notify`` call, in publish order.

        """
        ...


PGLITE_DATA_DIRNAME: Final = "pglite-data"
"""Directory name (relative to ``workdir``) where persistent PGlite stores its
backing data when ``persist=True``. Surviving restarts simply means this
directory keeps its contents between Node process lifetimes."""


def _lock_owner(lock: asyncio.Lock) -> asyncio.Task[object] | None:
    """Return the task that currently holds ``lock`` via a guard, if any."""
    owner = getattr(lock, _LOCK_OWNER_ATTR, None)
    if owner is not None and not isinstance(owner, asyncio.Task):
        raise ValueError(f"The lock's owner must be an asyncio.Task, not {owner!r}.")
    return owner


def _set_lock_owner(lock: asyncio.Lock, task: asyncio.Task[object] | None) -> None:
    """Record (or clear) the task holding ``lock`` for reentrancy detection."""
    setattr(lock, _LOCK_OWNER_ATTR, task)


class _ConnGuard:
    """Async context manager yielding a single persistent connection under a lock.

    Mimics the surface of ``Pool.acquire()`` for the PGlite case where
    a real pool's release-time reset would hang the WASM Postgres
    implementation.
    """

    def __init__(
        self,
        get_conn: Callable[[], Awaitable[asyncpg.Connection[asyncpg.Record]]],
        lock: asyncio.Lock,
    ) -> None:
        self._get_conn = get_conn
        self._lock = lock

    async def __aenter__(self) -> asyncpg.Connection[asyncpg.Record]:
        if self._lock.locked() and _lock_owner(self._lock) is asyncio.current_task():
            raise RuntimeError(
                "Reentrant acquire on the single PGlite connection would "
                "deadlock: the current task already holds the connection lock.",
            )
        await self._lock.acquire()
        _set_lock_owner(self._lock, asyncio.current_task())
        try:
            return await self._get_conn()
        except BaseException:
            _set_lock_owner(self._lock, None)
            self._lock.release()
            raise

    async def __aexit__(self, *exc: object) -> None:
        del exc
        _set_lock_owner(self._lock, None)
        self._lock.release()


class PGliteEngine:
    """In-process Postgres via ``py-pglite``; in-process ``asyncio.Queue`` bus.

    The engine always writes its own ``pglite_manager.js``. With ``persist=True``
    (the default) it opens ``dataDir`` at ``<workdir>/<PGLITE_DATA_DIRNAME>`` so the
    database survives process restarts; ``persist=False`` keeps it in memory
    (useful for tests). Either way the script corrects how PGlite answers a
    statement that fails mid extended protocol, and the Node manager exits once
    the Python process that started it is gone (see :func:`_write_manager_js`).

    Concurrency caveat: PGlite does not lock its ``dataDir``. Running two
    ``PGliteEngine`` instances against the same ``workdir`` concurrently
    will corrupt the database. Single-user dev tool; callers are
    responsible for ensuring at most one engine per ``workdir``.

    Migration caveat: schema changes are applied by ``Store.bootstrap()``
    using ``CREATE ... IF NOT EXISTS`` / ``ADD COLUMN IF NOT EXISTS`` so
    upgrades pick up new columns automatically. There is no down-migration
    story; a future schema change that drops or narrows a column would
    need explicit handling.
    """

    def __init__(
        self,
        *,
        workdir: Path,
        extensions: Sequence[str] = ("pgvector",),
        persist: bool = True,
        use_tcp: bool = False,
        own_workdir: bool = False,
        cache: Path | None = None,
    ) -> None:
        self._workdir = workdir
        # Node modules, database templates and boot slots, read for the engine's whole
        # life: a session's shared engine must not follow one test's cache directory.
        self._cache = cache_dir() / "rekursiv-ai" / "pglite" if cache is None else cache
        self._extensions = list(extensions)
        self._persist = persist
        # When set, the engine owns ``workdir`` as private scratch and removes the
        # whole directory on shutdown. Used by ephemeral servers given a unique
        # per-process workdir: cleanup must run inside the engine teardown (which
        # executes under uvicorn's SIGTERM-driven graceful shutdown), because
        # ``atexit`` does NOT fire when uvicorn exits on a signal. Defaults off so
        # every existing caller (which passes a workdir it manages itself, e.g. a
        # pytest ``tmp_path``) keeps its directory untouched.
        self._own_workdir = own_workdir
        # Transport for the PGlite listener. Default Unix domain socket: the
        # path is unique per engine, so there is no port to race (the old
        # EADDRINUSE collision is impossible). TCP is opt-in for callers that
        # need a network-reachable port -- a non-co-located client, a TCP
        # healthcheck, ad-hoc ``psql`` -- and inherits the ephemeral-port race
        # (mitigated by the boot retry in ``_start_with_retries``).
        self._use_tcp = use_tcp
        self._manager: PGliteManager | None = None
        self._sockets = ExitStack()
        self._conn: asyncpg.Connection[asyncpg.Record] | None = None
        self._lock = asyncio.Lock()
        self._bus = _LocalBus()

    async def __aenter__(self) -> Self:
        """Start PGlite and open one persistent asyncpg connection."""
        try:
            await self._start_with_retries()
        except BaseException:
            # ``__aexit__`` does not run when ``__aenter__`` raises (PEP 343).
            try:
                await self._shutdown()
            finally:
                await asyncio.to_thread(self._sockets.close)
            raise
        return self

    # The PGlite listener is a per-engine Unix socket (unique path), so there is no port
    # to race -- the old EADDRINUSE collision is gone. What remains is PGlite's WASM
    # Postgres occasionally trapping during the boot DDL under heavy concurrent load
    # (``RuntimeError: PGlite process died during startup``); each trap is independently
    # recoverable, so retry the whole start a few times. The same retry applies when
    # ``_live_conn`` rebuilds the substrate after a Node crash. A deterministic failure
    # (bad extension, unwritable workdir) re-raises on the last attempt.
    async def _start_with_retries(self) -> None:
        """Spawn Node + open the asyncpg connection, retrying transient boot faults."""
        workdir = self._workdir
        await asyncio.to_thread(workdir.mkdir, parents=True, exist_ok=True)
        # Warm the shared node_modules *before* taking a boot slot. The first
        # cold run does a one-time ``npm ci`` (up to ``_INSTALL_TIMEOUT_SECONDS``)
        # behind its own install lock; running it inside the slot would hold the
        # slot far past ``_BOOT_SLOT_STALE_SECONDS``, so a sibling would reclaim a
        # live holder and the semaphore would over-admit. Hoisting it out keeps
        # the slot wrapping only the bounded Node boot. Idempotent and
        # cross-process safe, so this is a fast no-op once the cache is warm.
        await asyncio.to_thread(ensure_shared_node_modules, self._cache)
        # A few attempts absorb a cluster of independent WASM traps without
        # masking a deterministic failure (which recurs on every attempt).
        for attempt in range(_BOOT_ATTEMPTS):
            # Hold a cold-start slot only across the boot itself: the heavy,
            # CPU-bound spawn+WASM-boot+first-connect is what starves siblings,
            # while the live engine afterwards is cheap. Re-claimed per attempt
            # and released in ``finally`` so a failed boot never leaks a slot.
            slot = await asyncio.to_thread(_acquire_boot_slot, self._cache)
            try:
                await self._start_once(workdir)
                return
            except (OSError, asyncpg.PostgresError, RuntimeError) as err:
                # py-pglite signals a dead Node boot as a RuntimeError carrying
                # the Node stderr; a connect failure is OSError/PostgresError.
                # Both are transient under load -- retry. The final attempt's
                # error is the cause of the one raised.
                await self._teardown_failed_start()
                if attempt == _BOOT_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"PGlite failed to start after {_BOOT_ATTEMPTS} attempts",
                    ) from err
            finally:
                await asyncio.to_thread(_release_boot_slot, slot)

    # Concurrency: ``pglite_manager.js`` is rewritten in place under ``workdir``; each
    # engine must own its own ``workdir`` (not guarded with a lock). In Unix-socket mode
    # (default) the listener path is unique per start attempt (a fresh claimed
    # directory), so two engines never contend. In TCP mode the port is picked free per
    # attempt and the boot retry covers a lost ephemeral-port race.
    #
    # Every ``PGliteConfig`` gets an explicit ``socket_path``, in TCP mode too: the
    # field's default factory makes a ``py-pglite-*`` directory in the temp dir that
    # nothing removes, one per start. The claim instead goes with ``_shutdown`` and
    # ``__aexit__``, and a killed process's claim is swept by the next one. Not under
    # ``workdir``: a pytest ``tmp_path`` there overruns the 103-byte ``sun_path`` on
    # macOS. Twelve hex digits keep its own default temp dir (~49 bytes) in bounds.
    async def _start_once(self, workdir: Path) -> None:
        """One PGlite start attempt; raises on startup or connect failure."""
        sockets = self._sockets.enter_context(
            tempclaim.claimed_directory(
                Path(tempfile.gettempdir()),
                prefix="pgl-",
                id_length=12,
            ),
        )
        socket_path = str(sockets / ".s.PGSQL.5432")
        if self._use_tcp:
            # TCP (opt-in): pick a free ephemeral port. Best-effort -- the kernel
            # may hand it to another process between our close and the Node's
            # rebind (TOCTOU), surfacing as EADDRINUSE; the boot retry re-picks.
            port = _pick_free_port()
            config = PGliteConfig(
                work_dir=workdir,
                use_tcp=True,
                tcp_port=port,
                socket_path=socket_path,
                extensions=self._extensions,
                log_level="ERROR",
                timeout=10,
            )
            listen: dict[str, str | int] = {"host": "127.0.0.1", "port": port}
        else:
            # Unix domain socket (default): the path is unique per instance, so
            # there is no port to race -- the EADDRINUSE collision class is gone
            # by construction.
            config = PGliteConfig(
                work_dir=workdir,
                socket_path=socket_path,
                extensions=self._extensions,
                log_level="ERROR",
                timeout=10,
            )
            listen = {"path": socket_path}
        data_dir = workdir / PGLITE_DATA_DIRNAME if self._persist else None
        new = data_dir is None or not data_dir.exists()
        seed = _template(self._cache, self._extensions) if new else None
        if seed is not None:
            await asyncio.to_thread(seed.parent.mkdir, parents=True, exist_ok=True)
        # Written *before* py-pglite checks for a script, so ``_setup_work_dir``
        # leaves ours alone. Never py-pglite's own: it lacks the protocol fix, and
        # it outlives a killed parent.
        _write_manager_js(
            workdir,
            listen=listen,
            data_dir=data_dir,
            seed=seed,
            extensions=self._extensions,
        )
        # Symlink the shared node_modules so py-pglite skips its per-workdir
        # ``npm install`` (a ~20 MB install per fresh tmp dir otherwise).
        await asyncio.to_thread(_link_shared_node_modules, workdir, self._cache)
        self._manager = PGliteManager(config)
        start = asyncio.create_task(
            asyncio.to_thread(
                _start_node,
                self._manager,
                config=config,
                workdir=workdir,
                cache=self._cache,
            ),
        )
        try:
            await asyncio.shield(start)
            self._conn = await self._open_conn()
        except asyncio.CancelledError:
            with suppress(OSError, RuntimeError):
                await start
            await self._shutdown()
            raise

    async def _teardown_failed_start(self) -> None:
        """Best-effort cleanup of partial state between retry attempts."""
        await self._shutdown()

    # PGlite's Node does not acknowledge asyncpg's graceful close handshake, so waiting
    # for ``close()`` burns the full timeout on every engine exit. Terminating the
    # client socket is the correct boundary here: the Node process is stopped
    # immediately afterwards and owns durable flushes.
    async def _shutdown(self) -> None:
        """Terminate the connection, stop the Node subprocess, release its socket."""
        if self._conn is not None:
            self._conn.terminate()
            self._conn = None
        try:
            if self._manager is not None:
                proc = self._manager.process
                try:
                    await asyncio.to_thread(_stop_node, self._manager)
                finally:
                    if proc is not None and proc.stdout is not None:
                        proc.stdout.close()
                    self._manager = None
        finally:
            await asyncio.to_thread(self._sockets.close)

    async def __aexit__(self, *exc: object) -> None:
        """Close the connection, stop Node, and discard an owned scratch workdir."""
        del exc
        try:
            await self._shutdown()
        finally:
            await asyncio.to_thread(self._sockets.close)
        if self._own_workdir:
            # Engine-owned ephemeral scratch: remove the whole directory now,
            # inside the graceful (SIGTERM) shutdown, since ``atexit`` would not
            # run on a signal exit. Best effort -- a leaked dir is swept on the
            # next ephemeral boot by the server's stale-dir prune.
            await asyncio.to_thread(shutil.rmtree, self._workdir, ignore_errors=True)

    def acquire(self) -> _ConnGuard:
        """Yield the single connection under a lock; mimics ``Pool.acquire()``.

        The lock is non-reentrant: a nested ``acquire`` from the same task
        would deadlock, so the guard raises instead.

        Returns:
          guard: Async context manager yielding the single connection.

        """
        if self._manager is None:
            raise ValueError("engine not entered")
        return _ConnGuard(self._live_conn, self._lock)

    # ``pglite-socket`` 0.2's ``server.start()`` resolves before the WASM Postgres is
    # actually accepting wire traffic, so the first connect after a fresh boot can land
    # in that window and be dropped mid-handshake (``ConnectionDoesNotExistError`` /
    # ``ConnectionRefusedError``). The server IS up -- only the readiness signal is
    # eager -- so a short bounded connect-retry against the already-running Node closes
    # the gap. This is distinct from the cold-start ``_start_with_retries`` loop, which
    # re-spawns Node; here the process is healthy and only the connection needs a beat.
    async def _open_conn(
        self,
        *,
        attempts: int = 12,
        backoff_seconds: float = 0.25,
    ) -> asyncpg.Connection[asyncpg.Record]:
        """Open one configured asyncpg connection to the running PGlite."""
        if self._manager is None:
            raise ValueError("engine not entered")
        last_error: BaseException | None = None
        for attempt in range(attempts):
            try:
                conn = await asyncpg.connect(
                    dsn=self._manager.get_asyncpg_uri(),
                    ssl=False,
                    server_settings={},
                    statement_cache_size=0,
                    timeout=10,
                )
            except (asyncpg.PostgresError, OSError) as err:
                last_error = err
                await asyncio.sleep(backoff_seconds * (attempt + 1))
                continue
            await _init_connection(conn)
            return conn
        if last_error is None:
            raise ValueError(f"attempts must be at least 1, not {attempts}.")
        raise last_error

    # The asyncpg socket and the PGlite Node child fail independently: Node can crash
    # while ``_conn.is_closed()`` still reports False (the kernel hasn't surfaced the
    # RST yet), or both can die together. If the manager is dead we rebuild the whole
    # substrate before reopening the connection -- otherwise ``_open_conn``'s
    # ``get_asyncpg_uri()`` raises ``RuntimeError`` and every caller gets a 500 until
    # the process restarts.
    async def _live_conn(self) -> asyncpg.Connection[asyncpg.Record]:
        """Return the persistent connection; restart Node + reconnect on death."""
        if self._manager is None or not self._manager.is_running():
            await self._shutdown()
            await self._start_with_retries()
            if self._conn is None:
                raise ValueError("PGlite restarted without opening a connection.")
            return self._conn
        if self._conn is None or self._conn.is_closed():
            self._conn = await self._open_conn()
        return self._conn

    async def notify(self, channel: str, payload: str) -> None:
        """Publish via the in-process bus (PGlite has no cross-conn NOTIFY).

        Args:
          channel: Channel.
          payload: Payload.

        """
        self._bus.publish(channel, payload)

    def listen(self, channel: str) -> AsyncGenerator[str, None]:
        """Yield messages published to ``channel``.

        Args:
          channel: Channel.

        Returns:
          result: The AsyncGenerator[str, None].

        """
        return self._bus.subscribe(channel)


class PostgresEngine:
    """External Postgres via DSN; native ``LISTEN/NOTIFY``."""

    def __init__(
        self,
        dsn: str,
        *,
        listen_channel: str,
        max_size: int = 8,
        acquire_timeout: float | None = None,
        server_settings: Mapping[str, str] | None = None,
    ) -> None:
        if acquire_timeout is not None and (
            not math.isfinite(acquire_timeout) or acquire_timeout <= 0
        ):
            raise ValueError(
                f"acquire_timeout must be a positive finite number, got {acquire_timeout!r}",
            )
        self._dsn = dsn
        self._listen_channel = listen_channel
        self._max_size = max_size
        self._acquire_timeout = acquire_timeout
        self._pool_server_settings: dict[str, str] = {
            **_SERVER_SETTINGS,
            **(server_settings or {}),
        }
        self._listener: asyncpg.Connection[asyncpg.Record] | None = None
        self._pool: asyncpg.Pool[asyncpg.Record] | None = None
        self._bus = _LocalBus()

    @property
    def listen_channel(self) -> str:
        """Return the native Postgres channel bridged into the local bus."""
        return self._listen_channel

    async def __aenter__(self) -> Self:
        """Open the pool and a dedicated listener connection.

        ``__aexit__`` does not run when ``__aenter__`` raises (PEP 343), so
        partially-acquired resources must be released here on failure to avoid
        leaking the pool and listener connection.
        """
        pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=1,
            max_size=self._max_size,
            init=_init_connection,
            server_settings=self._pool_server_settings,
        )
        listener: asyncpg.Connection[asyncpg.Record] | None = None
        try:
            listener = await asyncpg.connect(
                dsn=self._dsn,
                server_settings=_SERVER_SETTINGS,
            )
            await _init_connection(listener)
            await listener.add_listener(self._listen_channel, self._on_notify)
        except BaseException:
            if listener is not None:
                await listener.close()
            await pool.close()
            raise
        self._pool = pool
        self._listener = listener
        return self

    def _on_notify(
        self,
        c: asyncpg.Connection[asyncpg.Record]
        | pool.PoolConnectionProxy[asyncpg.Record],
        p: int,
        ch: str,
        payload: object,
    ) -> None:
        """Forward a native NOTIFY payload onto the in-process bus."""
        del c, p
        self._bus.publish(ch, str(payload))

    async def __aexit__(self, *exc: object) -> None:
        """Close listener and pool."""
        del exc
        if self._listener is not None:
            await self._listener.close()
            self._listener = None
        if self._pool is None:
            raise ValueError("engine not entered")
        await self._pool.close()

    def acquire(
        self,
    ) -> AbstractAsyncContextManager[PoolConnectionProxy[asyncpg.Record]]:
        """Acquire a connection from the pool.

        Returns:
          result: Async context manager yielding a pooled connection proxy.

        Raises:
          ValueError: Engine has not been entered.
          PoolAcquireTimeoutError: Acquiring a connection exceeded ``acquire_timeout``.

        """
        if self._pool is None:
            raise ValueError("engine not entered")
        return self._acquire_conn(self._pool)

    @asynccontextmanager
    async def _acquire_conn(
        self,
        pool_ref: asyncpg.Pool[asyncpg.Record],
    ) -> AsyncGenerator[PoolConnectionProxy[asyncpg.Record]]:
        async with AsyncExitStack() as stack:
            started = time.monotonic()
            ctx = (
                pool_ref.acquire()
                if self._acquire_timeout is None
                else pool_ref.acquire(timeout=self._acquire_timeout)
            )
            try:
                conn = await stack.enter_async_context(ctx)
            except TimeoutError as exc:
                if self._acquire_timeout is None:
                    raise
                _LOGGER.warning(
                    "postgres pool acquire timed out after %.2fs (max_size=%d)",
                    self._acquire_timeout,
                    self._max_size,
                )
                raise PoolAcquireTimeoutError(
                    f"postgres pool acquire timed out after {self._acquire_timeout:.2f}s",
                ) from exc
            waited = time.monotonic() - started
            if waited >= 0.5:
                _LOGGER.warning(
                    "postgres pool acquire waited %.2fs (max_size=%d)",
                    waited,
                    self._max_size,
                )
            yield conn

    async def notify(self, channel: str, payload: str) -> None:
        """Send a NOTIFY via ``pg_notify`` (parameterised; ``NOTIFY`` syntax cannot).

        Args:
          channel: Channel.
          payload: Payload.

        """
        async with self.acquire() as conn:
            await conn.execute("SELECT pg_notify($1, $2)", channel, payload)

    def listen(self, channel: str) -> AsyncGenerator[str, None]:
        """Yield messages forwarded from the dedicated listener connection.

        Args:
          channel: Channel.

        Returns:
          result: The AsyncGenerator[str, None].

        """
        return self._bus.subscribe(channel)


_SERVER_SETTINGS: Final = {"jit": "off"}
"""Settings every ``PostgresEngine`` connection opens with.

Postgres JIT-compiles any query whose plan estimate passes ``jit_above_cost``. A
correlated read filter (trackinizer's chat filing test) estimates ~1e8 for a 0.4 ms
query, and the compile took ~5 s on every issue read in production (2026-11-15).
"""

_LOCK_OWNER_ATTR: Final = "_loop_conn_guard_owner"

_BOOT_ATTEMPTS: Final = 5
"""Starts tried before an engine's boot fails: enough for a cluster of WASM traps."""


@dataclass(kw_only=True, slots=True)
class _NodeOutput:
    changed: threading.Event = field(default_factory=threading.Event)
    ready: bool = False
    tail: str = ""


# A crashed/killed installer cannot remove its ``.lock`` directory; treat one
# older than this (comfortably past the install timeout) as abandoned and
# reclaim it so a single ``kill -9`` never wedges every future engine start.
_INSTALL_TIMEOUT_SECONDS: Final = 300.0
_INSTALL_LOCK_STALE_SECONDS: Final = 900.0
# The stale threshold must exceed the install timeout: a lock's mtime is set
# once at acquisition and never heartbeated, so a live installer is only safe
# from reclaim while its whole install fits inside the stale window. Raise (not
# ``assert``, which ``-O`` strips) so a future edit that inverts them fails loud.
if _INSTALL_LOCK_STALE_SECONDS <= _INSTALL_TIMEOUT_SECONDS:
    raise RuntimeError(
        "PGlite install lock stale window must exceed the install timeout",
    )


# The vendored ``pglite-package.json`` + ``pglite-package-lock.json`` pin the exact
# dependency tree py-pglite's Node script ``require``s. We install from the lockfile
# with ``npm ci`` so every machine and run resolves byte-identical versions -- core
# infra (web app, trackinizer server) must boot deterministically, not whatever the
# registry served the day the cache first warmed. All extensions (pgvector, pg_trgm,
# ...) ship as subpaths of the base pglite package, so this one tree serves every
# ``extensions`` combination. Bumping a version = edit both files.
#
# Keying on file *content* (not a hand-maintained version string) means any edit to
# either vendored file automatically mints a new cache directory, so a dependency bump
# can never be served a stale tree from an old key.
def pglite_version() -> str:
    """Content-address the cache by the vendored lockfile + package manifest."""
    digest = hashlib.sha256()
    digest.update((_CWD / "pglite-package.json").read_bytes())
    digest.update((_CWD / "pglite-package-lock.json").read_bytes())
    return digest.hexdigest()[:16]


# py-pglite runs ``npm install`` into *every* ``work_dir`` whose ``node_modules`` is
# missing. With a fresh ``tmp_path`` per test that is a full ~20 MB install per test,
# and N concurrent installs under ``pytest -n`` thrash disk and the npm registry hard
# enough to blow the per-test timeout.
#
# Installing once into a content-addressed cache and symlinking each
# ``work_dir/node_modules`` at it (see :meth:`PGliteEngine._start_once`) collapses that
# to a single install shared across all engines and processes.
#
# Cross-process safe: a sibling ``.lock`` directory (atomic ``mkdir``) and a ``.ready``
# marker serialise the install so concurrent pytest workers don't race a half-written
# tree. The marker is only written after ``npm ci`` succeeds, so a crashed install never
# looks complete; a lock left behind by a killed installer is reclaimed once it ages
# past ``_INSTALL_LOCK_STALE_SECONDS``.
#
# Superseded keys are intentionally not pruned here. Existing Node children can still
# resolve modules through an older tree, and this cache has no reader leases that would
# make automatic deletion safe.
def ensure_shared_node_modules(cache: Path) -> Path:
    """Install the PGlite npm deps once into ``cache``; return that dir.

    Args:
      cache: PGlite cache root, shared by every process that installs into it.

    Returns:
      node_modules: The installed tree.

    """
    root = cache / "node-modules" / pglite_version()
    node_modules = root / "node_modules"
    ready = root / ".ready"
    if ready.exists():
        return node_modules
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".lock"
    while not _try_acquire_install_lock(lock):
        if ready.exists():
            return node_modules
        _real_sleep(0.2)
    try:
        if not ready.exists():
            _run_npm_ci(root)
            ready.touch()
    finally:
        with suppress(FileNotFoundError):
            lock.rmdir()
    return node_modules


# ``mkdir`` is the atomic primitive. If it loses the race, a lock older than
# ``_INSTALL_LOCK_STALE_SECONDS`` is assumed orphaned by a killed installer and removed
# so the next attempt can claim it. The age check tolerates the held-lock case: a live
# installer refreshes nothing, but its window is bounded by the install timeout, far
# below the stale threshold.
def _try_acquire_install_lock(lock: Path) -> bool:
    """Atomically claim the install lock, reclaiming a stale one if abandoned."""
    try:
        lock.mkdir()
        return True
    except FileExistsError:
        with suppress(FileNotFoundError):
            age = time.time() - lock.stat().st_mtime
            if age > _INSTALL_LOCK_STALE_SECONDS:
                lock.rmdir()
        return False


# ``npm ci`` installs strictly from the lockfile and refuses to proceed if the manifest
# and lockfile disagree, so the resolved tree is reproducible rather than whatever ``npm
# install`` would resolve caret ranges to today.
def _run_npm_ci(root: Path) -> None:
    """Copy the vendored manifest + lockfile into ``root`` and ``npm ci``."""
    (root / "package.json").write_bytes((_CWD / "pglite-package.json").read_bytes())
    (root / "package-lock.json").write_bytes(
        (_CWD / "pglite-package-lock.json").read_bytes(),
    )
    subprocess.run(
        ["npm", "ci", "--no-audit", "--no-fund"],  # noqa: S607 -- The command is the fixed npm CLI required to provision the local PGlite package.
        cwd=root,
        capture_output=True,
        check=True,
        timeout=_INSTALL_TIMEOUT_SECONDS,
    )


# A pre-existing ``node_modules`` (e.g. a persisted ``work_dir`` from a prior run) is
# left untouched. Otherwise we symlink the shared tree, which both satisfies py-pglite's
# ``node_modules.exists()`` install-skip check and lets its ``find_pglite_modules``
# parent-walk resolve ``NODE_PATH``.
def _link_shared_node_modules(work_dir: Path, cache: Path) -> None:
    """Point ``work_dir/node_modules`` at the shared install if it isn't present."""
    target = work_dir / "node_modules"
    if target.exists() or target.is_symlink():
        return
    shared = ensure_shared_node_modules(cache)
    # NODE_PATH still resolves the shared install if symlinks are unavailable.
    with suppress(OSError):
        target.symlink_to(
            shared,
            target_is_directory=True,  # pragma: no mutate -- only Windows reads it.
        )


def _real_sleep(seconds: float) -> None:
    """Block the calling thread; isolated so tests can patch the install wait."""
    time.sleep(seconds)  # house-ignore[sleep] -- The real clock tests replace.


# -- Cold-start concurrency gate ------------------------------------------------
#
# Each PGlite engine is a single-threaded WASM Node child. Its ~2.5s cold start
# (spawn Node, boot WASM Postgres, accept the first asyncpg connection) is
# CPU-bound, and ``pytest -n`` boots many engines at once -- one per xdist
# worker, plus several per worker for the multi-engine suites. With nothing
# bounding that fan-out the Node children starve each other off the CPU during
# the readiness window, so a boot's asyncpg connect races a not-yet-listening
# (``ConnectionRefusedError``) or already-overwhelmed (``ConnectionDoesNotExistError``,
# "did not start in time") socket. The install lock below serialises ``npm ci``
# only and is a no-op once the cache is warm, so it does NOT cover this.
#
# A cross-process counting semaphore caps simultaneous cold starts so each Node
# gets enough CPU to finish booting before the next begins. It is built from the
# same atomic-``mkdir`` slot + stale-reclaim primitive as the install lock (no
# new dependency, survives ``kill -9``): a booter claims any free ``slot-<i>``
# dir, holds it across the boot, and removes it on completion.

_BOOT_SLOT_STALE_SECONDS: Final = 60.0
"""A boot slot held longer than this is treated as orphaned by a killed booter
and reclaimed. Must comfortably exceed a worst-case cold start (Node spawn +
WASM boot + first connect, ~10s under load) so a live boot is never evicted,
while still freeing a crashed booter's slot promptly."""


# Scaled off the host CPU count but held low: starvation appears well before the cores
# are saturated (each Node is single-threaded and the boot is a burst of contention), so
# a small ceiling keeps boots fast without re-introducing the race. Always at least 2 so
# a single multi-engine test still overlaps. Tests pin it by patching this function.
def _max_concurrent_boots() -> int:
    """Cap on simultaneous PGlite cold starts across all processes."""
    cpus = os.cpu_count()
    if cpus is None:
        return 2
    return max(2, min(8, cpus // 8))


# Shares the XDG cache base with the node-modules install, but scopes slots by host. The
# cache may be network-mounted across nodes, while the CPU contention this semaphore
# controls is host-local.
def _boot_slots_root(cache: Path) -> Path:
    """Directory holding the cold-start semaphore's slot dirs."""
    host_key = hashlib.sha256(socket.gethostname().encode()).hexdigest()[:16]
    return cache / "boot-slots" / host_key


@dataclass(frozen=True, kw_only=True, slots=True)
class _BootSlot:
    """A claimed cold-start slot plus the unique token proving ownership.

    The token disambiguates the reclaim race: a stale slot is reclaimed and
    re-``mkdir``'d under the *same* name by another booter, so a path alone
    cannot tell whether the slot we are releasing is still ours. The token
    (written into ``<slot>/owner`` at claim) does -- release only removes the
    slot when the on-disk token still matches.
    """

    path: Path

    token: str

    @property
    def name(self) -> str:
        """The slot directory name (``slot-<i>``)."""
        return self.path.name


def _boot_owner_path(slot: _BootSlot) -> Path:
    """Return this slot claim's token-scoped owner path."""
    return slot.path / f"owner-{slot.token}"


# Polls the fixed pool of ``slot-<i>`` dirs, claiming the first via atomic ``mkdir``
# (the same primitive as the install lock) and stamping a unique owner token inside it.
# A slot whose mtime is older than ``_BOOT_SLOT_STALE_SECONDS`` is reclaimed (whole dir
# removed) -- a booter killed mid-start cannot remove its own dir, so without this a
# single ``kill -9`` would permanently shrink the semaphore. Because reclaim mints a
# fresh dir under the same name, ownership is tracked by the token, not the path, so a
# slow original booter's later release cannot delete a sibling's live slot.
def _acquire_boot_slot(cache: Path) -> _BootSlot:
    """Block until a cold-start slot is free; return the claimed slot + token."""
    root = _boot_slots_root(cache)
    root.mkdir(parents=True, exist_ok=True)
    limit = _max_concurrent_boots()
    while True:
        for i in range(limit):
            slot = root / f"slot-{i}"
            try:
                slot.mkdir()
            except FileExistsError:
                with suppress(FileNotFoundError):
                    age = time.time() - slot.stat().st_mtime
                    if age > _BOOT_SLOT_STALE_SECONDS:
                        shutil.rmtree(slot, ignore_errors=True)
                continue
            token = uuid.uuid4().hex
            claimed = _BootSlot(path=slot, token=token)
            _boot_owner_path(claimed).touch()
            return claimed
        _real_sleep(0.1)


def _release_boot_slot(slot: _BootSlot) -> None:
    """Release a slot iff we still own it; tolerate a reclaimed/re-owned slot."""
    with suppress(FileNotFoundError):
        _boot_owner_path(slot).unlink()
    with suppress(OSError):
        slot.path.rmdir()


_EXTENSION_JS: Final = {"pgvector": ("vector", "@electric-sql/pglite-pgvector")}
"""Mapping ``pglite-extension-name -> (JS-symbol, npm-module)``.

The single source of truth for how the vendored Node env loads each PGlite
extension. As of ``pglite`` 0.5 pgvector ships as the standalone
``@electric-sql/pglite-pgvector`` package (it left the core ``pglite``
``/vector`` subpath). py-pglite 0.5.3's own table still names that old subpath;
it goes unread because :func:`_write_manager_js` always supplies the script.
"""


# Best-effort: the socket is closed before PGlite's Node rebinds the port, so a
# concurrent booter can steal it in the gap (a TOCTOU window). Used only when
# ``PGliteEngine(use_tcp=True)``; the boot retry in ``_start_with_retries`` re-picks on
# the resulting EADDRINUSE.
def _pick_free_port() -> int:
    """Return an ephemeral TCP port the OS just assigned us (TCP mode only)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return cast(int, s.getsockname()[1])


def _manager_js_extension_parts(extensions: Sequence[str]) -> tuple[str, str]:
    """Return ``(require_lines, extensions_object)`` JS fragments for a manager."""
    ext_requires: list[str] = []
    ext_configs: list[str] = []
    for name in extensions:
        if name not in _EXTENSION_JS:
            raise ValueError(
                f"unknown pglite extension {name!r}; add it to _EXTENSION_JS",
            )
        symbol, module = _EXTENSION_JS[name]
        ext_requires.append(f"const {{ {symbol} }} = require('{module}');")
        ext_configs.append(f"{name}: {symbol}")
    ext_requires_str = "\n".join(ext_requires)
    ext_configs_str = ", ".join(ext_configs) or ""
    extensions_obj = f"{{ {ext_configs_str} }}" if ext_configs_str else "{}"
    return ext_requires_str, extensions_obj


# Matches py-pglite's templates -- a ``PGLiteSocketServer`` on the listener py-pglite
# expects (``path`` for its unique Unix socket, or ``host``/``port``), stale-socket
# cleanup, SIGINT/SIGTERM handlers -- with three additions: ``dataDir`` when the
# database persists (absolute, under ``workdir``, so it survives Node cwd changes),
# the ReadyForQuery correction, and the orphan check, both below. Not idempotent:
# the caller unlinks any stale file first.
#
# The correction: PGlite answers the extended-protocol message that raises an error
# with the ErrorResponse *and* a ReadyForQuery, then answers the Sync with a second
# one (measured on pglite 0.5.3 and 0.5.8 through ``execProtocolRaw``). Postgres
# sends ReadyForQuery only for Sync and simple Query. asyncpg treats the extra one
# as a protocol violation: arriving while idle it closes the connection ("protocol
# is in an unexpected state"); arriving after its next query it misframes that
# reply. Replies to Parse, Bind, Describe, Execute, Close and Flush therefore drop
# ReadyForQuery. ``pglite-socket`` passes one message per call, so the first byte
# is that message's type (a startup packet's is a length byte, and passes through).
#
# The orphan check: py-pglite starts Node under ``setsid``, so a Python parent that
# dies without ``PGliteEngine._shutdown`` (SIGKILL from pytest-timeout, an OOM kill, a
# crashed xdist worker) signals nothing to it. Node then serves an unreachable socket
# under init indefinitely, at ~330 MB each. Stdin EOF is no substitute: py-pglite
# passes Python's own stdin through, which may be ``/dev/null`` (EOF at once) or
# outlive Python. Reparenting changes ``process.ppid`` on macOS and Linux, so polling
# it catches every such death and runs the SIGTERM shutdown. The baseline is Node's
# first ``process.ppid``, read before the slow ``require``s, not ``os.getpid()`` baked
# in by Python: a ``node`` wrapper that spawns the real binary as its child would
# mismatch a baked pid on the first tick and stop every healthy manager.
# A ``seed`` is loaded into the new database when it exists, else written as a dump of
# it (see :func:`_template`); a database already made takes none.
def _write_manager_js(
    workdir: Path,
    *,
    listen: Mapping[str, str | int],
    data_dir: Path | None,
    seed: Path | None,
    extensions: Sequence[str],
) -> None:
    """Write the ``pglite_manager.js`` that serves PGlite on ``listen``."""
    (workdir / "package.json").write_text('{"type":"commonjs"}\n')
    ext_requires_str, extensions_obj = _manager_js_extension_parts(extensions)
    data_dir_js = f"dataDir: {json.dumps(str(data_dir))}," if data_dir else ""
    script = f"""\
const PARENT_PID = process.ppid;
const {{ PGlite }} = require('@electric-sql/pglite');
const {{ PGLiteSocketServer }} = require('@electric-sql/pglite-socket');
const {{ existsSync, readFileSync, renameSync, unlinkSync, writeFileSync }} = require('fs');
const {{ unlink }} = require('fs/promises');
{ext_requires_str}

const LISTEN = {json.dumps(dict(listen))};
const SEED = {json.dumps(None if seed is None else str(seed))};

// Dumped before the server starts, so no client has written to it. Renamed into
// place whole: a racing boot loses only its own copy. A dump that fails costs this
// boot nothing.
async function opened(options) {{
    if (SEED === null) return new PGlite(options);
    if (existsSync(SEED)) {{
        return new PGlite({{ ...options, loadDataDir: new Blob([readFileSync(SEED)]) }});
    }}
    const db = await PGlite.create(options);
    const part = `${{SEED}}.${{process.pid}}.part`;
    try {{
        const dump = await db.dumpDataDir('none');
        writeFileSync(part, Buffer.from(await dump.arrayBuffer()));
        renameSync(part, SEED);
    }} catch (err) {{
        try {{ unlinkSync(part); }} catch (missing) {{}}
    }}
    return db;
}}
const NO_READY_FOR_QUERY = new Set([...'PBDECH'].map((c) => c.charCodeAt(0)));
const READY_FOR_QUERY = 'Z'.charCodeAt(0);

function answerReadyForQueryOnlyOnSync(db) {{
    const stream = db.execProtocolRawStream.bind(db);
    db.execProtocolRawStream = async (message, options) => {{
        if (!NO_READY_FOR_QUERY.has(message[0])) return stream(message, options);
        const replies = [];
        await stream(message, {{
            ...options,
            onRawData: (data) => replies.push(Buffer.from(data)),
        }});
        const reply = Buffer.concat(replies);
        const kept = [];
        for (let at = 0; at < reply.length; ) {{
            const end = at + 1 + reply.readInt32BE(at + 1);
            if (reply[at] !== READY_FOR_QUERY) kept.push(reply.subarray(at, end));
            at = end;
        }}
        if (kept.length > 0) options.onRawData(new Uint8Array(Buffer.concat(kept)));
    }};
    return db;
}}

async function startServer() {{
    try {{
        const db = answerReadyForQueryOnlyOnSync(await opened({{
            {data_dir_js}
            extensions: {extensions_obj}
        }}));
        if (LISTEN.path && existsSync(LISTEN.path)) {{
            try {{ await unlink(LISTEN.path); }} catch (err) {{}}
        }}
        const server = new PGLiteSocketServer({{ db, ...LISTEN }});
        await server.start();
        const where = LISTEN.path
            ? `socket ${{LISTEN.path}}`
            : `TCP ${{LISTEN.host}}:${{LISTEN.port}}`;
        console.log(`Server started on ${{where}}`);

        const shutdown = async () => {{
            try {{ await server.stop(); }} catch (err) {{}}
            try {{ await db.close(); }} catch (err) {{}}
            process.exit(0);
        }};
        process.on('SIGINT', shutdown);
        process.on('SIGTERM', shutdown);
        const orphanCheck = setInterval(() => {{
            if (process.ppid === PARENT_PID) return;
            clearInterval(orphanCheck);
            shutdown();
        }}, 1000);
        orphanCheck.unref();
    }} catch (err) {{
        console.error('Failed to start PGlite server:', err);
        process.exit(1);
    }}
}}

startServer();
"""
    (workdir / "pglite_manager.js").write_text(script)


class _LocalBus:
    """In-process fan-out from a single publisher to N subscriber queues.

    Each subscriber queue is bounded; a stuck consumer cannot grow it
    without limit. On overflow we drop the oldest queued payload rather
    than the newest -- notification streams favour freshness over history.

    Not thread-safe: every ``publish``/``subscribe`` call must run on the one
    event loop that owns the engine. The ``asyncio.Queue`` objects are bound
    to that loop, so cross-thread access is unsupported.
    """

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[str]]] = {}

    def publish(self, channel: str, payload: str) -> None:
        """Push ``payload`` onto every subscriber queue; drop oldest on overflow.

        Args:
          channel: Channel name to publish to.
          payload: Message body to broadcast.

        """
        for q in self._subscribers.get(channel, ()):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # A full queue holds at least one payload: the oldest goes.
                q.get_nowait()
                q.put_nowait(payload)

    async def subscribe(
        self,
        channel: str,
        *,
        queue_maxsize: int = 1024,
    ) -> AsyncGenerator[str, None]:
        """Subscribe to ``channel`` and yield messages until the consumer exits.

        Args:
          channel: Channel name to subscribe to.
          queue_maxsize: Bound on this subscriber's queue; oldest payloads drop
            past this depth.

        Yields:
          message: One published payload per iteration.

        """
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=queue_maxsize)
        self._subscribers.setdefault(channel, set()).add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subscribers[channel].discard(q)


# Without the NUMERIC codec, asyncpg returns ``decimal.Decimal`` for ``NUMERIC`` columns
# -- mixing ``Decimal`` with the ``float`` typed cost fields on
# ``Change``/``Trackinoid`` would break downstream arithmetic. Cost precision is sub-
# cent and the agreed type is ``float`` (per project decision); the codec maps end-to-
# end.
#
# The NUMERIC decoder is ``float``, so values with more than ~15 significant digits lose
# precision. This is acceptable only because the schema uses ``NUMERIC`` for sub-cent
# cost fields that fit a double; do not reuse this codec for high-precision columns.
#
# Vectors pass through as ``::vector`` text casts (no codec needed).
async def _init_connection(conn: _Codecs) -> None:
    """Per-connection setup: JSONB and NUMERIC codecs."""
    await conn.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )
    await conn.set_type_codec(
        "numeric",
        encoder=str,
        decoder=float,
        schema="pg_catalog",
    )


def _start_node(
    manager: PGliteManager,
    *,
    config: PGliteConfig,
    workdir: Path,
    cache: Path,
) -> None:
    """Start our Node child and await its readiness event, not a polling interval."""
    env = os.environ.copy()
    env["NODE_PATH"] = str(ensure_shared_node_modules(cache))
    node_options = config.node_options or ""
    if node_options:
        env["NODE_OPTIONS"] = node_options
    proc = subprocess.Popen(
        ["node", "pglite_manager.js"],  # noqa: S607 -- Node is the required PGlite runtime.
        cwd=workdir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    manager.process = proc
    output = _drain_node_stdout(cast(_ReadableStdout, proc.stdout))
    if not output.changed.wait(timeout=config.timeout):
        raise RuntimeError(f"PGlite startup timeout. Output: {output.tail}")
    if not output.ready or proc.poll() is not None:
        raise RuntimeError(f"PGlite process died during startup. Output: {output.tail}")


def _stop_node(manager: PGliteManager) -> None:
    """Terminate and reap only the child process group this manager owns."""
    proc = manager.process
    if proc is None:
        return
    try:
        _signal_node(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _signal_node(proc, signal.SIGKILL)
            proc.wait(timeout=2)
    finally:
        manager.process = None


def _signal_node(proc: Popen[str], sig: signal.Signals) -> None:
    """Signal the owned session, including children of a Node wrapper."""
    with suppress(ProcessLookupError):
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, sig)
        elif sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()


def _drain_node_stdout(stdout: _ReadableStdout) -> _NodeOutput:
    """Keep draining after readiness so Node cannot block on a full stdout pipe."""
    output = _NodeOutput()
    threading.Thread(
        target=partial(_consume_node_stdout, stdout, output=output),
        daemon=True,
    ).start()
    return output


def _consume_node_stdout(stdout: _ReadableStdout, *, output: _NodeOutput) -> None:
    """Signal readiness or EOF while retaining bounded startup diagnostics."""
    try:
        for line in iter(stdout.readline, ""):
            output.tail = (output.tail + line)[-4000:]
            if line.startswith("Server started on "):
                output.ready = True
                output.changed.set()
    except (OSError, ValueError) as err:
        output.tail = (output.tail + str(err))[-4000:]
    finally:
        output.changed.set()


class _Codecs(Protocol):
    """The part of an asyncpg connection ``_init_connection`` sets up."""

    async def set_type_codec(
        self,
        typename: str,
        *,
        schema: str = ...,
        encoder: Callable[..., object],
        decoder: Callable[..., object],
        format: str = ...,
    ) -> None: ...


class _ReadableStdout(Protocol):
    def readline(self) -> str: ...


# PGlite initializes a new database on its first boot: ~1.3 s of the 1.6 s a cold
# engine takes, against 0.35 s to load one already made. The first boot on a host
# dumps its database before anything connects, and every later new one (in memory, or
# a data directory not yet made) loads that dump. Keyed as the node modules are, so a
# PGlite bump makes a new one, and by extension set, which the boot loads.
def _template(cache: Path, extensions: Sequence[str]) -> Path:
    """Return where ``cache`` keeps the database PGlite makes for ``extensions``."""
    slot = "-".join(sorted(extensions)) or "bare"
    return cache / "templates" / f"{pglite_version()}-{slot}.tar"
