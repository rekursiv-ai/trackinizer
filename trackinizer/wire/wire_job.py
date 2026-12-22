"""Wire contract for direct GPU jobs: the routes a dev box calls on the server.

A person submits a job with a one-time SSH public key. The server records it, a
broker places it on a node, and a certificate authority signs the key for that one
job on that one node. The dev box then talks to the node over SSH: it uploads the
code as a git bundle and downloads the results. No code or result bytes pass
through the server; these bodies carry control fields only.

The node's gate answers the dev box over SSH with the JSON shapes at the end of
this module.

This package is part of the publishable client distribution, so it must not import
``server`` / ``trax`` / fastapi (see ``import_purity_test``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Final, Literal

import base64
import binascii
import hashlib

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    field_validator,
)


__all__ = [
    "BOX_CREDENTIAL_PREFIX",
    "GATE_RO_VERBS",
    "GATE_RW_VERBS",
    "JOBS_PATH",
    "JOB_CANCEL_PATH",
    "JOB_GRANTS_PATH",
    "JOB_GRANT_PATH",
    "JOB_GRANT_SERIAL_PATH",
    "JOB_PATH",
    "JOB_PREFIX",
    "JOB_SECRETS_PATH",
    "JOB_SECRET_PATH",
    "JOB_START_PATH",
    "JOB_USER_PATTERN",
    "JOB_USER_PREFIX",
    "MAX_ARGV_CHARS",
    "MAX_GPUS",
    "MAX_LABEL_CHARS",
    "MAX_MINUTES",
    "NODE_PATTERN",
    "SECRET_NAMES",
    "TERMINAL_STATES",
    "GateStatus",
    "Grant",
    "GrantStatus",
    "GrantTicket",
    "JobList",
    "JobState",
    "JobView",
    "ManifestEntry",
    "NodeAddress",
    "ReadGrantBody",
    "SecretNames",
    "SecretPut",
    "StartBody",
    "SubmitBody",
    "UploadReply",
    "ed25519_public_key",
    "job_user",
    "key_sha256",
]

JOB_PREFIX: Final = "/api/addons/jobs"
JOBS_PATH: Final = f"{JOB_PREFIX}/jobs"
JOB_PATH: Final = f"{JOB_PREFIX}/jobs/{{job_id}}"
JOB_GRANT_PATH: Final = f"{JOB_PREFIX}/jobs/{{job_id}}/grant"
JOB_GRANTS_PATH: Final = f"{JOB_PREFIX}/jobs/{{job_id}}/grants"
JOB_GRANT_SERIAL_PATH: Final = f"{JOB_PREFIX}/jobs/{{job_id}}/grants/{{serial}}"
JOB_START_PATH: Final = f"{JOB_PREFIX}/jobs/{{job_id}}/start"
JOB_CANCEL_PATH: Final = f"{JOB_PREFIX}/jobs/{{job_id}}/cancel"
JOB_SECRETS_PATH: Final = f"{JOB_PREFIX}/secrets"
JOB_SECRET_PATH: Final = f"{JOB_PREFIX}/secrets/{{name}}"

BOX_CREDENTIAL_PREFIX: Final = "trax_gpubox_"
"""Starts every campaign-box credential; only the job routes accept one."""

NODE_PATTERN: Final = r"^[a-z0-9][a-z0-9-]{0,62}$"
"""A node name, as Slurm and the principal spell it."""

JOB_USER_PREFIX: Final = "rai-ext-job-"
"""Starts the node account a job of a server with no tag runs as."""

JOB_USER_PATTERN: Final = r"^rai-ext-(?:[a-z][a-z0-9]{0,9}-)?job-[0-9]{1,12}$"
"""A node account a job runs as, with or without its server's tag."""

SECRET_NAMES: Final = frozenset({"HF_TOKEN", "WANDB_API_KEY"})
"""The per-person secrets a job's proxy may use."""

GATE_RW_VERBS: Final = (
    "bases",
    "upload",
    "status",
    "logs",
    "manifest",
    "download",
    "shell",
    "port",
)
"""What an upload certificate may ask the node's gate."""

GATE_RO_VERBS: Final = ("status", "logs", "manifest", "download")
"""What a read certificate may ask the node's gate."""

MAX_ARGV_CHARS: Final = 4_096
"""Longest job command line, all arguments together."""

MAX_LABEL_CHARS: Final = 80
"""Longest job label."""

MAX_GPUS: Final = 8
"""The most GPUs one job may ask for: one whole node, since a job cannot span nodes."""

MAX_MINUTES: Final = 48 * 60
"""The longest wall-clock limit one job may ask for: two days."""

type JobState = Literal[
    "requested",
    "placed",
    "granted",
    "starting",
    "queued",
    "running",
    "completed",
    "failed",
    "cancelled",
    "timeout",
    "expired",
]

TERMINAL_STATES: Final[frozenset[str]] = frozenset(
    {"completed", "failed", "cancelled", "timeout", "expired"},
)
"""States a job never leaves."""

_ED25519: Final = "ssh-ed25519"


def ed25519_public_key(value: str) -> str:
    """Return ``ssh-ed25519 <base64>`` with any comment dropped.

    Args:
      value: An OpenSSH public key line.

    Returns:
      key: The key type and blob only.

    Raises:
      ValueError: It is not one ed25519 public key.

    """
    parts = value.split()
    if len(parts) < 2 or parts[0] != _ED25519:
        raise ValueError("the public key must be one ssh-ed25519 key")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except binascii.Error as err:
        raise ValueError("the public key is not base64") from err
    prefix = len(_ED25519).to_bytes(4) + _ED25519.encode()
    if len(blob) != 51 or not blob.startswith(prefix):
        raise ValueError("the public key must be one ssh-ed25519 key")
    return f"{_ED25519} {parts[1]}"


def key_sha256(public_key: str) -> str:
    """Return the hex sha256 of an ed25519 public key's blob.

    Args:
      public_key: An OpenSSH public key line.

    Returns:
      digest: 64 lowercase hex digits.

    """
    blob = ed25519_public_key(public_key).split()[1]
    return hashlib.sha256(base64.b64decode(blob)).hexdigest()


def job_user(job_id: int, *, tag: str = "") -> str:
    """Return the node account job ``job_id`` of the server tagged ``tag`` runs as.

    Each server numbers its jobs from 1, so on a node that serves two the tag keeps them
    apart: ``rai-ext-<tag>-job-<job_id>``, and ``rai-ext-job-<job_id>`` with no tag.

    Args:
      job_id: The job, as its server numbers it.
      tag: What sets the server's names apart on a node; empty for the first server.

    Returns:
      user: The account's name.

    """
    return f"rai-ext-{tag}-job-{job_id}" if tag else f"{JOB_USER_PREFIX}{job_id}"


type PublicKey = Annotated[str, AfterValidator(ed25519_public_key)]
type CommitSha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
type Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
type NodeName = Annotated[str, StringConstraints(pattern=NODE_PATTERN)]


def _no_campaign(campaign: str) -> bool:
    """Return whether a submit names no campaign."""
    return not campaign


class SubmitBody(BaseModel):
    """What a dev box asks for: a job on one node, and a key to reach it."""

    model_config = ConfigDict(extra="forbid")

    public_key: PublicKey
    """The one-time key the certificate will be signed for."""

    gpus: int = Field(ge=1, le=MAX_GPUS)
    minutes: int = Field(ge=1, le=MAX_MINUTES)
    """Wall-clock limit; the job is stopped when it runs out."""

    label: str = Field(
        default="",
        max_length=MAX_LABEL_CHARS,
        pattern=r"^[A-Za-z0-9._ -]*$",
    )
    argv: list[Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]] = Field(
        min_length=1,
    )
    """The command, run without a shell in the checked-out tree."""

    commit: CommitSha
    """The snapshot commit the dev box will upload."""

    node: NodeName | None = None
    """Require this node; ``None`` lets the broker choose."""

    campaign: str = Field(
        default="",
        pattern=r"^(?:Issue#[1-9][0-9]*)?$",
        exclude_if=_no_campaign,
    )
    """The campaign's brief, ``Issue#7``, which must be the caller's own: the job is
    charged under ``campaign/Issue#7``; empty for no campaign's, and then left off
    the wire, as a server older than the field refuses it."""

    @field_validator("argv")
    @classmethod
    def _short(cls, value: list[str]) -> list[str]:
        if sum(len(each) + 1 for each in value) > MAX_ARGV_CHARS:
            raise ValueError("the command is too long")
        return value


class JobView(BaseModel):
    """One job as its owner sees it."""

    id: int
    state: JobState
    node: str | None
    requested_node: str | None = None
    gpus: int
    minutes: int
    label: str
    argv: list[str]
    commit: str
    bundle_sha256: str | None
    created_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    gpu_seconds: int | None = None
    """GPUs times seconds charged so far; every second Slurm counted once the job
    ended; ``None`` before the first charge, or when the server does not say."""

    usd: float | None
    """What those seconds cost the person."""

    usd_per_gpu_minute: float | None = None
    """What one GPU minute costs, fixed when the job was submitted, before any
    markup; ``None`` when the server does not say."""

    reason: str
    """One plain sentence when the job failed, was refused or was stopped; empty
    otherwise."""

    upload_serial: int | None
    """The serial of the upload certificate, once the job is placed."""

    campaign: str = ""
    """The campaign's brief it is charged to, ``Issue#7``; empty for none."""

    @computed_field
    @property
    def gpu_minutes(self) -> int | None:
        """``gpu_seconds`` rounded up to the minute; ``None`` when that is.

        Exact for the whole intervals charged while a job runs and for jobs billed in
        minutes before ``gpu_seconds``; a sealed job's last part minute rounds up.
        Sent for clients through trackinizer 0.1.13, which require it and only show
        it; drop it once they are gone.
        """
        return None if self.gpu_seconds is None else -(-self.gpu_seconds // 60)


class JobList(BaseModel):
    """The caller's jobs, newest first."""

    jobs: list[JobView]


class NodeAddress(BaseModel):
    """Where and as whom a dev box reaches the node."""

    name: NodeName
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65_535)
    user: Annotated[str, StringConstraints(pattern=JOB_USER_PATTERN)]
    host_key: str = Field(pattern=r"^ssh-ed25519 [A-Za-z0-9+/=]+$")
    """The node's host key; the client pins it under the node's name."""


class Grant(BaseModel):
    """A signed one-time certificate for one job on one node."""

    job_id: int
    serial: int
    role: Literal["rw", "ro"]
    node: NodeAddress
    certificate: str = Field(pattern=r"^ssh-ed25519-cert-v01@openssh\.com \S+")
    valid_before: datetime
    max_bundle_bytes: int


class GrantStatus(BaseModel):
    """Whether a grant is signed yet."""

    state: Literal["pending", "ready", "refused"]
    grant: Grant | None = None
    reason: str = ""


class ReadGrantBody(BaseModel):
    """Ask for a read certificate for logs or results."""

    model_config = ConfigDict(extra="forbid")

    public_key: PublicKey


class GrantTicket(BaseModel):
    """The serial to poll for a requested certificate."""

    serial: int


class StartBody(BaseModel):
    """Tell the server the code is on the node, so it may queue the job."""

    model_config = ConfigDict(extra="forbid")

    commit: CommitSha
    bundle_sha256: Sha256Hex
    bundle_bytes: int = Field(ge=1)


class SecretPut(BaseModel):
    """A per-person secret's new value."""

    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1, max_length=4_096)


class SecretNames(BaseModel):
    """The secret names a person has set; values are never returned."""

    names: list[str]


class UploadReply(BaseModel):
    """The gate's answer to ``upload``."""

    commit: CommitSha
    bundle_sha256: Sha256Hex
    bytes: int
    files: int


class ManifestEntry(BaseModel):
    """One result file; ``sha256`` is null until the job is sealed."""

    path: str
    size: int = Field(ge=0)
    sha256: Sha256Hex | None


class GateStatus(BaseModel):
    """The gate's answer to ``status``."""

    job: int
    state: str
    exit_code: int | None
