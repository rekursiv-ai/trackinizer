"""Behavior tests for the thin connect-or-spawn daemon client."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, cast, override
from unittest.mock import Mock

import contextlib
import functools
import inspect
import io
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from trackinizer.lib.posix import systemd
from trackinizer.lib.posix.sockets import socket_address
from trackinizer.lib.posix.systemd import Scoping
from trackinizer.trax.daemon import client
from trackinizer.trax.daemon.client import (
    DaemonRequestLostError,
    _request,
    delegate,
    should_delegate,
)
from trackinizer.trax.daemon.protocol import (
    PROTOCOL_VERSION,
    Request,
    Response,
    read_frame,
    write_frame,
)


if TYPE_CHECKING:
    from collections.abc import Generator, Sequence


class _Terminal(io.StringIO):
    """A stdout that reports itself a terminal."""

    @override
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def no_systemd(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the spawn's scope probe here, not through the clock and sockets tests fake."""
    monkeypatch.setattr(systemd, "Scoping", functools.partial(Scoping, run=_no_systemd))


def _no_systemd(argv: Sequence[str]) -> tuple[int, str]:
    del argv
    return 127, ""


@pytest.fixture(autouse=True)
def no_ambient_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scrub an exported ``TRACKINIZER_TOKEN``.

    A test that sets ``TRACKINIZER_URL`` would pair with it, and the pair turns
    delegation off.
    """
    monkeypatch.delenv("TRACKINIZER_TOKEN", raising=False)
    monkeypatch.delenv("TRACKINIZER_TOKEN_FILE", raising=False)


@contextlib.contextmanager
def serving(path: Path, *, version: str = "v1") -> Generator[list[Request]]:
    """Run a one-shot echo daemon on ``path``, recording requests it sees."""
    seen: list[Request] = []
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    address = socket_address(path)
    listener.bind(str(address))
    listener.listen(8)

    def serve() -> None:
        while True:
            try:
                conn, _ = cast(tuple[socket.socket, object], listener.accept())
            except OSError:
                return
            with conn:
                try:
                    request = Request.from_json(read_frame(conn))
                except (ConnectionError, ValueError):
                    continue
                seen.append(request)
                reply = Response(
                    stdout=f"served {' '.join(request.argv)}",
                    stderr="",
                    exit_code=0,
                )
                if request.source_version != version:
                    reply = Response(stdout="", stderr="stale", exit_code=75)
                write_frame(conn, reply.to_json())

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield seen
    finally:
        listener.close()
        address.unlink(missing_ok=True)


class TestShouldDelegate:
    """Some verbs must never leave this process."""

    def test_delegates_an_ordinary_list(self) -> None:
        assert should_delegate(["issue", "status", "is", "active"])

    def test_refuses_trax_run(self) -> None:
        """``trax run`` replaces the process with its endpoint; a daemon cannot."""
        assert not should_delegate(["run", "claude"])

    def test_refuses_export_which_outgrows_a_frame(self) -> None:
        """Keep ``export`` here: the whole graph outgrew the daemon's 64 MB frame."""
        assert not should_delegate(["export"])
        assert not should_delegate(["--profile", "admin", "export"])

    def test_delegates_a_row_whose_value_is_the_word_export(self) -> None:
        assert should_delegate(["issue", "title", "to", "export", "now"])

    def test_refuses_a_stdin_sentinel(self) -> None:
        """``field to -`` reads this process's stdin, which the daemon lacks."""
        assert not should_delegate(["issue", "7", "description", "to", "-"])

    def test_refuses_the_serve_flag(self) -> None:
        assert not should_delegate(["--__serve"])

    def test_delegates_global_flags_with_no_verb(self) -> None:
        """No verb is none of the local-only ones; the CLI answers it with help."""
        assert should_delegate(["--profile", "admin"])

    def test_delegates_a_row_whose_value_is_the_word_run(self) -> None:
        """``run`` is the PTY verb only in verb position, never as a value.

        Scanning every token instead of the verb makes any row mentioning
        "run" -- an experiment title, a label -- silently forfeit the daemon.
        """
        assert should_delegate(["issue", "title", "to", "run"])

    def test_delegates_a_row_whose_value_is_a_bare_dash(self) -> None:
        """A ``-`` after ``to`` is the stdin sentinel; elsewhere it is a value."""
        assert should_delegate(["issue", "label", "add", "-"])

    def test_still_refuses_the_stdin_sentinel_after_to(self) -> None:
        assert not should_delegate(["issue", "7", "title", "to", "-"])

    def test_refuses_run_in_verb_position_after_global_flags(self) -> None:
        """Global flags precede the verb, so the scan cannot just read argv[0]."""
        assert not should_delegate(["--profile", "origin", "run", "claude"])
        assert not should_delegate(["--profile", "origin", "--host", "run", "export"])
        assert not should_delegate(["--host=origin", "export"])
        assert not should_delegate(["--host=origin", "--verbose", "export"])
        assert not should_delegate(["agentsession", "run", "codex"])

    def test_refuses_the_resume_tail(self) -> None:
        """``agentsession 42 run codex`` spawns a PTY too, under another verb.

        The verb here is ``agentsession``, so a guard reading only the verb
        delegates it -- and the daemon then spawns the CLI on ITS terminal.
        Measured: the child ran on the daemon's tty while the user's shell
        blocked on the socket forever, with a live CLI waiting for input on a
        terminal nobody was attached to.
        """
        assert not should_delegate(["agentsession", "42", "run", "codex"])

    def test_refuses_the_resume_tail_after_global_flags(self) -> None:
        assert not should_delegate(
            ["--profile", "localhost", "agentsession", "1", "run", "codex", "--lossy"],
        )

    def test_delegates_a_row_whose_title_ends_in_run(self) -> None:
        """``run`` spawns a PTY only where a target CLI follows it.

        A value is not a tail: refusing every argv containing the word would
        make an ordinary edit forfeit the daemon.
        """
        assert should_delegate(["issue", "7", "title", "to", "run"])
        assert should_delegate(["agentsession", "title", "re", "run"])

    @pytest.mark.parametrize(
        "argv",
        [
            ["issue", "title", "to", "run", "--help"],
            ["-", "to"],
            ["issue", "-", "title", "to", "plain"],
            ["--profile=run", "issue"],
            ["--host=run", "issue"],
        ],
    )
    def test_delegates_flag_values_and_nonterminal_run_tails(
        self,
        argv: list[str],
    ) -> None:
        assert should_delegate(argv)

    def test_refuses_a_stdin_sentinel_immediately_after_the_verb(self) -> None:
        assert not should_delegate(["to", "-"])


class TestTokenNeverCrossesTheSocket:
    """``TRACKINIZER_TOKEN`` is a key: in-process with a URL, never forwarded.

    ``_resolve_target`` reads it only beside ``TRACKINIZER_URL``, so that pair
    is the one case that cannot use the daemon.
    """

    @pytest.fixture(autouse=True)
    def token_in_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TRACKINIZER_TOKEN", "tok-SENTINEL-93f1c7")

    def test_runs_in_process_when_the_token_comes_with_a_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("TRACKINIZER_URL", "https://trackinizer.example")

        assert not should_delegate(["issue", "status", "is", "active"])

    def test_runs_in_process_when_a_key_file_comes_with_a_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("TRACKINIZER_TOKEN")
        monkeypatch.setenv(
            "TRACKINIZER_TOKEN_FILE",
            "/run/credentials/chat.service/key",
        )
        monkeypatch.setenv("TRACKINIZER_URL", "https://trackinizer.example")

        assert not should_delegate(["issue", "status", "is", "active"])

    def test_delegates_a_token_without_a_url(self) -> None:
        """A lone token is never read, so it must not cost the daemon.

        Ops shells export the token with no URL; refusing on it alone made every
        call there skip the daemon for nothing.
        """
        assert should_delegate(["issue", "status", "is", "active"])

    def test_delegates_a_url_without_a_token(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("TRACKINIZER_TOKEN")
        monkeypatch.setenv("TRACKINIZER_URL", "https://trackinizer.example")

        assert should_delegate(["issue"])

    @pytest.mark.parametrize(
        ("token", "url"),
        [
            pytest.param("", "https://trackinizer.example", id="empty-token"),
            pytest.param("tok-SENTINEL-93f1c7", "", id="empty-url"),
        ],
    )
    def test_an_empty_value_is_unset(
        self,
        monkeypatch: pytest.MonkeyPatch,
        token: str,
        url: str,
    ) -> None:
        """``_resolve_target`` treats an empty value as absent, so must delegation.

        The other variable is set in each case: with both absent the daemon is
        allowed anyway, and the test would prove nothing.
        """
        monkeypatch.setenv("TRACKINIZER_TOKEN", token)
        monkeypatch.setenv("TRACKINIZER_URL", url)

        assert should_delegate(["issue"])

    def test_forwards_no_token_value(self, tmp_path: Path) -> None:
        sock = tmp_path / "traxd.sock"
        with serving(sock) as seen:
            delegate(["issue"], socket_override=sock, source_version="v1")

        assert "TRACKINIZER_TOKEN" not in seen[0].env
        assert b"tok-SENTINEL-93f1c7" not in seen[0].to_json()


class TestHostCommands:
    """Every ``host`` form says it moved out of trax, in-process."""

    @pytest.mark.parametrize(
        "argv",
        [
            ["host"],
            ["host", "gpu-box"],
            ["host", "gpu-box", "role", "to", "dev"],
            ["host", "gpu-box", "connect"],
            ["host", "gpu-box", "CONNECT"],
            ["--profile", "origin", "host", "gpu-box", "connect"],
            ["--port=9", "host", "connect", "--sandbox"],
            ["HOST", "gpu-box", "label", "add", "gpu"],
        ],
    )
    def test_refuses_every_host_form(self, argv: list[str]) -> None:
        assert not should_delegate(argv)

    @pytest.mark.parametrize(
        "argv",
        [
            ["issue", "7", "title", "to", "host"],
            ["issue", "7", "label", "add", "host"],
            ["issue", "host", "connect"],
        ],
    )
    def test_delegates_a_value_that_is_the_word_host(self, argv: list[str]) -> None:
        assert should_delegate(argv)


class TestProfileLogin:
    """``profile NAME login URL`` waits for a person, so it runs in-process."""

    @pytest.mark.parametrize(
        "argv",
        [
            ["profile", "work", "login", "https://trackinizer.example"],
            ["PROFILE", "work", "LOGIN", "https://trackinizer.example"],
            ["--port=9", "profile", "work", "login", "https://trackinizer.example"],
        ],
    )
    def test_refuses_the_login(self, argv: list[str]) -> None:
        assert not should_delegate(argv)

    @pytest.mark.parametrize(
        "argv",
        [
            ["profile"],
            ["profile", "work"],
            ["profile", "work", "url", "to", "login"],
            ["issue", "7", "title", "to", "login"],
            ["issue", "work", "login"],
        ],
    )
    def test_delegates_the_other_profile_commands_and_values(
        self,
        argv: list[str],
    ) -> None:
        assert should_delegate(argv)


class TestJobCommands:
    """Every ``job`` form says it moved out of trax, in-process."""

    @pytest.mark.parametrize(
        "argv",
        [
            ["job", "status"],
            ["job", "submit", "--", "python", "x.py"],
            ["JOB", "secrets"],
            ["--profile", "origin", "job", "results", "7"],
            ["--port=9", "job", "logs", "7", "-f"],
        ],
    )
    def test_refuses_every_job_verb(self, argv: list[str]) -> None:
        assert not should_delegate(argv)

    @pytest.mark.parametrize(
        "argv",
        [
            ["issue", "title", "to", "job"],
            ["issue", "7", "label", "add", "job"],
            ["issue", "7", "owner", "to", "job"],
            ["issue", "job", "status"],
        ],
    )
    def test_delegates_a_value_that_is_the_word_job(self, argv: list[str]) -> None:
        assert should_delegate(argv)


class TestDelegate:
    def test_returns_the_daemon_response(self, tmp_path: Path) -> None:
        sock = tmp_path / "traxd.sock"
        with serving(sock) as seen:
            response = delegate(["issue"], socket_override=sock, source_version="v1")

        assert response is not None
        assert response.stdout == "served issue"
        assert response.exit_code == 0
        assert seen[0].argv == ("issue",)

    def test_sends_terminal_geometry(self, tmp_path: Path) -> None:
        """The daemon's stdout is a socket, so it cannot detect the terminal.

        Without the client's ``isatty``/``columns``, ``render`` would size
        every table as if piped and print unbounded-width rows.
        """
        sock = tmp_path / "traxd.sock"
        with serving(sock) as seen:
            delegate(["issue"], socket_override=sock, source_version="v1")

        assert seen[0].isatty in (True, False)
        assert seen[0].columns >= 0

    def test_a_piped_stdout_sends_no_width(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        sock = tmp_path / "traxd.sock"
        with serving(sock) as seen:
            delegate(["issue"], socket_override=sock, source_version="v1")

        assert seen[0].isatty is False
        assert seen[0].columns == 0

    def test_a_closed_stdout_is_not_a_terminal(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        closed = io.StringIO()
        closed.close()
        monkeypatch.setattr(sys, "stdout", closed)

        request = _request(["issue"], "v1")

        assert request.isatty is False
        assert request.columns == 0

    def test_a_stdout_without_isatty_is_not_a_terminal(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "stdout", object())

        assert _request(["issue"], "v1").isatty is False

    def test_a_terminal_sends_its_width(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fallbacks: list[tuple[int, int]] = []

        def terminal_size(fallback: tuple[int, int]) -> os.terminal_size:
            fallbacks.append(fallback)
            return os.terminal_size((77, 9))

        monkeypatch.setattr(sys, "stdout", _Terminal())
        monkeypatch.setattr(shutil, "get_terminal_size", terminal_size)
        sock = tmp_path / "traxd.sock"
        with serving(sock) as seen:
            delegate(["issue"], socket_override=sock, source_version="v1")

        assert seen[0].isatty is True
        assert seen[0].columns == 77
        assert fallbacks == [(120, 24)]

    def test_sends_ambient_environment(self, tmp_path: Path) -> None:
        """The daemon must not resolve identity from its OWN environment."""
        sock = tmp_path / "traxd.sock"
        with serving(sock) as seen:
            delegate(["issue"], socket_override=sock, source_version="v1")

        assert set(seen[0].env) <= {
            "USER",
            "USERNAME",
            "TRACKINIZER_PROFILE",
            "TRACKINIZER_URL",
        }

    def test_sends_cwd_for_relative_path_values(self, tmp_path: Path) -> None:
        """``field to @rel/path`` resolves against the CALLER's directory."""
        sock = tmp_path / "traxd.sock"
        with serving(sock) as seen:
            delegate(["issue"], socket_override=sock, source_version="v1")

        assert Path(seen[0].cwd).is_absolute()

    def test_returns_none_when_no_daemon_listens(self, tmp_path: Path) -> None:
        """A missing daemon is not an error: the caller falls back in-process."""
        assert (
            delegate(
                ["issue"],
                socket_override=tmp_path / "absent.sock",
                source_version="v1",
                spawn=False,
            )
            is None
        )

    def test_falls_back_when_a_long_socket_alias_cannot_be_secured(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Optional delegation must not replace a working in-process CLI."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(tempfile, "tempdir", "runtime")
        alias_root = Path(tempfile.gettempdir()) / f"t-{os.getuid():x}"
        alias_root.mkdir(parents=True)
        alias_root.chmod(0o750)

        assert (
            delegate(
                ["issue"],
                socket_override=Path("long-logical-segment-" * 8) / "traxd.sock",
                source_version="v1",
                spawn=False,
            )
            is None
        )

    def test_returns_none_on_a_stale_socket_file(self, tmp_path: Path) -> None:
        """A socket file left by a killed daemon must not hang the CLI."""
        sock = tmp_path / "traxd.sock"
        sock.write_bytes(b"")
        assert (
            delegate(["issue"], socket_override=sock, source_version="v1", spawn=False)
            is None
        )

    def test_raises_when_a_delivered_request_loses_its_response(
        self,
        tmp_path: Path,
    ) -> None:
        """A request that reached the daemon must never fall back in-process.

        The daemon runs the verb BEFORE it replies, so a connection lost
        after the request was written may have already applied a write. The
        in-process fallback would then re-run it under a fresh idempotency
        key and duplicate the effect -- a second edit, a second edge, a
        second cost delta. Losing the response is a failure to report, not a
        licence to retry.
        """
        sock = tmp_path / "traxd.sock"
        received: list[Request] = []
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        address = socket_address(sock)
        listener.bind(str(address))
        listener.listen(1)

        def serve_then_die() -> None:
            conn, _ = cast(tuple[socket.socket, object], listener.accept())
            with conn:
                received.append(Request.from_json(read_frame(conn)))
                # Reply never sent: the daemon "crashed" after running the verb.

        thread = threading.Thread(target=serve_then_die, daemon=True)
        thread.start()
        try:
            with pytest.raises(DaemonRequestLostError):
                delegate(
                    ["issue", "7", "status", "to", "complete"],
                    socket_override=sock,
                    source_version="v1",
                    spawn=False,
                )
        finally:
            thread.join(timeout=5)
            listener.close()
            address.unlink(missing_ok=True)

        assert received, "the daemon received the request before the connection died"

    def test_falls_back_when_the_request_could_not_be_written(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A write that failed delivered nothing, so running locally is safe."""
        sock = tmp_path / "traxd.sock"
        monkeypatch.setattr(client, "write_frame", _broken_pipe)
        with serving(sock) as seen:
            response = delegate(
                ["issue"],
                socket_override=sock,
                source_version="v1",
                spawn=False,
            )

        assert response is None
        assert seen == []

    def test_falls_back_when_a_spawned_daemon_never_accepts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        spawned: list[object] = []
        monkeypatch.setattr(
            subprocess,
            "Popen",
            functools.partial(_spawn_nothing, spawned),
        )
        monkeypatch.setattr(client, "_SPAWN_TIMEOUT_SEC", 0.05)

        response = delegate(
            ["issue"],
            socket_override=tmp_path / "never.sock",
            source_version="v1",
        )

        assert response is None
        assert len(spawned) == 1

    def test_falls_back_when_the_connection_never_opened(self, tmp_path: Path) -> None:
        """Nothing was delivered, so re-running locally cannot duplicate work."""
        assert (
            delegate(
                ["issue", "7", "status", "to", "complete"],
                socket_override=tmp_path / "absent.sock",
                source_version="v1",
                spawn=False,
            )
            is None
        )

    def test_returns_none_when_the_daemon_reports_stale_code(
        self,
        tmp_path: Path,
    ) -> None:
        """A daemon running older source must not serve this request.

        The worktree is edited constantly; a daemon that keeps answering with
        last hour's code produces wrong output that looks correct.
        """
        sock = tmp_path / "traxd.sock"
        with serving(sock, version="v1"):
            assert (
                delegate(
                    ["issue"],
                    socket_override=sock,
                    source_version="v2",
                    spawn=False,
                )
                is None
            )

    def test_carries_the_protocol_version(self, tmp_path: Path) -> None:
        sock = tmp_path / "traxd.sock"
        with serving(sock) as seen:
            delegate(["issue"], socket_override=sock, source_version="v1")

        assert seen[0].protocol_version == PROTOCOL_VERSION

    def test_returns_none_when_a_freshly_spawned_daemon_reports_stale(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """The stale sentinel is never a result, even from a daemon just spawned.

        Returning it printed its empty body and exited 75: ``trax`` went silent
        on every invocation whose spawned daemon loaded different source.
        """
        sock = tmp_path / "traxd.sock"
        with contextlib.ExitStack() as stack:
            monkeypatch.setattr(
                subprocess,
                "Popen",
                functools.partial(_serve_on_spawn, stack, sock),
            )
            assert (
                delegate(["issue"], socket_override=sock, source_version="v2") is None
            )

    @pytest.mark.parametrize("scoped", [True, False], ids=["systemd", "no-systemd"])
    def test_spawns_the_daemon_with_the_callers_fingerprint(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        scoped: bool,
    ) -> None:
        """The daemon serves the fingerprint taken before it imported anything.

        Fingerprinting in the daemon, after it imported the CLI, would vouch
        for an edit that landed during those imports, and it would serve the
        code from before the edit under a matching version. Where systemd runs,
        it gets a scope of its own: closing a terminal stops the terminal's.
        """
        spawned: list[dict[str, object]] = []
        monkeypatch.setattr(
            subprocess,
            "Popen",
            functools.partial(_refuse_spawn, spawned),
        )

        def systemd_run(argv: Sequence[str]) -> tuple[int, str]:
            del argv
            return (0 if scoped else 127), ""

        monkeypatch.setattr(
            systemd,
            "Scoping",
            functools.partial(Scoping, run=systemd_run),
        )

        delegate(["issue"], socket_override=tmp_path / "s.sock", source_version="v1")

        assert spawned[0]["argv"] == [
            *(["systemd-run", "--user", "--scope", "--quiet", "--"] if scoped else []),
            sys.executable,
            "-m",
            "trackinizer.trax",
            "--__serve",
            "v1",
        ]
        assert spawned[0]["stdin"] == subprocess.DEVNULL
        assert spawned[0]["stdout"] == subprocess.DEVNULL
        assert spawned[0]["stderr"] == subprocess.DEVNULL
        assert spawned[0]["start_new_session"] is True

    def test_spawned_daemon_imports_the_clients_source(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A same-named package in the caller's cwd must not shadow the client's.

        ``python -m`` puts its working directory first on ``sys.path``, so a
        daemon spawned from inside another checkout imported THAT checkout,
        answered every request stale, and shut down -- on every invocation.
        """
        shadow = tmp_path
        for part in delegate.__module__.split("."):
            shadow /= part
            shadow.mkdir()
            (shadow / "__init__.py").touch()
        monkeypatch.chdir(tmp_path)
        # An inherited PYTHONSAFEPATH=1 would make the probe skip cwd and import
        # whatever checkout the venv installed, so the test would neither see the
        # shadow nor pass in a worktree.
        monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
        spawned: list[dict[str, object]] = []
        with monkeypatch.context() as patch:
            patch.setattr(
                subprocess,
                "Popen",
                functools.partial(_refuse_spawn, spawned),
            )
            delegate(
                ["issue"],
                socket_override=tmp_path / "s.sock",
                source_version="v1",
            )

        # ``-c`` resolves imports exactly as the daemon's ``-m`` does: cwd first.
        probe = subprocess.run(  # noqa: S603 -- fixed interpreter and argv.
            [
                sys.executable,
                "-c",
                f"import {delegate.__module__} as m; print(m.__file__)",
            ],
            cwd=cast(Path | None, spawned[0].get("cwd")),
            capture_output=True,
            text=True,
            check=True,
        )
        assert (
            Path(probe.stdout.strip()).resolve()
            == Path(inspect.getfile(client)).resolve()
        )


class TestSpawnReadiness:
    def test_spawn_failure_is_not_reported_as_ready(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=OSError))

        assert client._spawn(tmp_path / "traxd.sock", source_version="v1") is False

    def test_the_default_socket_returns_the_freshly_spawned_daemons_response(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "traxd.sock"
        reply = Response(stdout="created issue 7", stderr="", exit_code=0)
        payload = reply.to_json()
        connect = Mock()
        send = Mock()
        refused = Mock(connect=Mock(side_effect=ConnectionRefusedError))
        ready = Mock()
        answering = Mock(
            connect=connect,
            sendall=send,
            recv=Mock(side_effect=[len(payload).to_bytes(4, "big"), payload]),
        )
        monkeypatch.setattr(client, "socket_path", Mock(return_value=path))
        monkeypatch.setattr(
            socket,
            "socket",
            Mock(side_effect=[refused, ready, answering]),
        )
        monkeypatch.setattr(subprocess, "Popen", Mock())

        assert delegate(["issue"], source_version="v1") == reply

        connect.assert_called_once_with(str(path))
        send.assert_called_once()

    def test_waits_for_a_successful_connection_and_secures_the_parent(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "daemon" / "private" / "traxd.sock"
        connect = Mock(side_effect=[ConnectionRefusedError, None])
        close = Mock()
        probe = Mock(connect=connect, close=close)
        pause = Mock()
        monkeypatch.setattr(subprocess, "Popen", Mock())
        monkeypatch.setattr(socket, "socket", Mock(return_value=probe))
        monkeypatch.setattr(time, "monotonic", Mock(return_value=0.0))
        monkeypatch.setattr(time, "sleep", pause)

        assert client._spawn(path, source_version="v1") is True

        assert path.parent.is_dir()
        assert path.parent.stat().st_mode & 0o077 == 0
        connect.assert_called_with(str(path))
        assert connect.call_count == 2
        assert close.call_count == 2
        pause.assert_called_once_with(0.01)

    def test_stops_waiting_when_the_deadline_passes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        path = tmp_path / "traxd.sock"
        connect = Mock(side_effect=ConnectionRefusedError)
        close = Mock()
        probe = Mock(connect=connect, close=close)
        monkeypatch.setattr(subprocess, "Popen", Mock())
        monkeypatch.setattr(socket, "socket", Mock(return_value=probe))
        monkeypatch.setattr(
            time,
            "monotonic",
            # The deadline itself is past it.
            Mock(side_effect=[0.0, 0.0, client._SPAWN_TIMEOUT_SEC]),
        )
        monkeypatch.setattr(time, "sleep", Mock())

        assert client._spawn(path, source_version="v1") is False

        connect.assert_called_once_with(str(path))
        close.assert_called_once_with()


def _broken_pipe(conn: socket.socket, payload: bytes) -> None:
    """Fail a write as a peer that hung up would."""
    del conn, payload
    raise BrokenPipeError("peer hung up")


def _spawn_nothing(spawned: list[object], *args: object, **kwargs: object) -> None:
    """Record a spawn that succeeds but starts no daemon."""
    del kwargs
    spawned.append(args[0])


def _refuse_spawn(
    spawned: list[dict[str, object]],
    *args: object,
    **kwargs: object,
) -> None:
    """Record a spawn's argv and keyword arguments, then fail it as the OS would."""
    spawned.append({"argv": args[0], **kwargs})
    raise OSError("spawn refused by test")


def _serve_on_spawn(
    stack: contextlib.ExitStack[bool | None],
    path: Path,
    *args: object,
    **kwargs: object,
) -> None:
    """Stand in for the daemon spawn: start the fake daemon on ``path``."""
    del args, kwargs
    stack.enter_context(serving(path))


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
