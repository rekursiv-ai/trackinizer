"""Sign in to a server from a terminal: show a code, a person approves it in a browser.

``login`` asks the server for a device code, prints where to enter it, and polls until
the person approves; it then prints the account that approved. The key it gets is
saved as a profile named for the server, and made the current profile only when trax
had none. ``trax profile NAME login URL`` runs it; a daemon runs it with the host it
is about to connect, whose one-use enrollment token the same approval returns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import re
import time

from trackinizer.client.client import Client, server_url
from trackinizer.client.errors import ClientError
from trackinizer.lib.posix import hostname
from trackinizer.trax.profile import (
    Profile,
    has_usable_profile,
    read_profile,
    save_profile,
    server_profile,
    switch_profile,
    validate_profile_name,
)
from trackinizer.trax.render import echo
from trackinizer.wire.wire_device import (
    DEVICE_CODE_PATH,
    DEVICE_POLL_PATH,
    DEVICE_POLL_SEC,
    DeviceCode,
    DeviceCodeRequest,
    DeviceToken,
    IssuedKey,
)


if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import BaseModel


__all__ = ["LoginResult", "login"]


@dataclass(frozen=True, kw_only=True, slots=True)
class LoginResult:
    """What a finished login leaves behind."""

    profile: str
    """The profile the key was saved under."""

    role: str
    """The key's role: a writer, or less when the approver holds less."""

    host_token: str = field(default="", repr=False)
    """The one-use ``enr_`` token for the requested host; empty when none was."""


def login(
    url: str,
    *,
    profile: str = "",
    host: str | None = None,
    client: str = "trax",
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> LoginResult:
    """Log in to ``url`` by a code a person approves, and save the key as a profile.

    The profile is named for the server (``trackinizer.example`` for
    ``https://trackinizer.example``) unless ``profile`` names it. It becomes the current
    profile only when trax has none: no pinned profile and no ``default`` one. Once the
    key is saved it prints the account that approved, whose key it is and as whom this
    computer now acts, before any caller acts with it.

    Args:
      url: The server's URL.
      profile: The profile name to save under; empty names it for the server.
      host: A host to enroll as the approver's own, confirmed by the approval.
      client: The program asking, shown on the approval page and in the key's name:
        ``trax`` for ``trax profile NAME login URL``, whose key trax holds; another
        program, such as a daemon, passes its own name.
      sleep: Waits between polls; a test replaces it.
      clock: Monotonic seconds, for the code's lifetime; a test replaces it.

    Returns:
      result: The profile's name, the key's role, and the host's enrollment token
        when ``host`` was named.

    Raises:
      ClientError: The URL or name is unusable, or plain ``http`` to a server that is
        not on this computer, the server is unreachable or answers
        something unexpected, the person denies the login, or the code expires first.

    """
    # ``server_url`` refuses plain http beyond this computer: the key, and the link
    # this prints, would be readable on the way, and a hop could swap the link.
    base = server_url(url, "login URL")
    name = profile or server_profile(base)
    validate_profile_name(name)
    request = _validated(
        DeviceCodeRequest,
        {
            "client": client,
            "hostname": _hostname(),
            "host": host,
        },
        where="login request",
    )
    with Client(base) as http:
        code = _validated(
            DeviceCode,
            http.post(DEVICE_CODE_PATH, body=request.model_dump()),
            where=DEVICE_CODE_PATH,
        )
        echo(f"To log in to {base}, open {code.verification_uri_complete}")
        echo(f"and approve the code {code.user_code}. Waiting...")
        issued = _await_key(http, code, sleep=sleep, clock=clock)
    if host is not None and not issued.host_token:
        raise ClientError(f"the server enrolled no token for host {host!r}")
    # Asked before the save: a profile named ``default`` would answer yes by itself.
    unpinned = not has_usable_profile()
    save_profile(
        name,
        Profile(url=base, author=_saved_author(name), api_key=issued.api_key),
    )
    if unpinned:
        switch_profile(name)
    # Whoever approves the code first gets the key, and the host it names: say whose.
    echo(f"approved by {issued.email}: this computer now acts as {issued.email}")
    return LoginResult(
        profile=name,
        role=issued.role,
        host_token=issued.host_token,
    )


def _saved_author(name: str) -> str:
    """Return the audit actor the profile ``name`` already holds, or empty."""
    try:
        return read_profile(name).author
    except ClientError:
        return ""


def _await_key(
    http: Client,
    code: DeviceCode,
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> IssuedKey:
    """Poll until the person approves; raise when they deny or the code runs out."""
    deadline = clock() + code.expires_in
    interval = float(code.interval)
    while clock() < deadline:
        sleep(interval)
        token = _validated(
            DeviceToken,
            http.post(DEVICE_POLL_PATH, body={"device_code": code.device_code}),
            where=DEVICE_POLL_PATH,
        )
        if token.status == "slow_down":
            interval += DEVICE_POLL_SEC
        elif token.status == "denied":
            raise ClientError("the login was denied in the browser", code="denied")
        elif token.status == "expired_token":
            raise ClientError("the code expired before it was approved; log in again")
        elif token.issued is not None:
            return token.issued
    raise ClientError("the code was not approved in time; log in again")


# A secret may sit in the payload, so a malformed one is reported without its input.
def _validated[M: BaseModel](model: type[M], payload: object, *, where: str) -> M:
    """Validate ``payload`` into ``model``, or raise a ``ClientError`` naming ``where``."""
    try:
        return model.model_validate(payload)
    except ValueError:
        raise ClientError(f"{where} returned a malformed payload") from None


def _hostname() -> str:
    """Return this computer's short host name, cut to what the server accepts."""
    short = hostname.stable_hostname().split(".")[0]
    return re.sub(r"[^A-Za-z0-9._-]", "-", short).lstrip("._-")[:63]
