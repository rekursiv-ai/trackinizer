"""Immutable Artifact content, read as its row is, and its graph provenance."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Literal, cast

import hashlib
import json
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from treekle import from_plain

from trackinizer.lib.postgres import Conn
from trackinizer.server.access_policy import (
    AccessPolicy,
    Principal,
    inquiry_read_filter,
)
from trackinizer.server.notify import notify_after_commit, tx
from trackinizer.server.store.change_id_slot import set_client_change_id
from trackinizer.server.values import vetted_sql
from trackinizer.wire.bodies import SubmitArtifact


if TYPE_CHECKING:
    from collections.abc import Mapping

    from asyncpg import Record

    from trackinizer.server.store.core import Store


class ArtifactContentConflictError(Exception):
    """A publication key already names different Artifact content."""


class ArtifactCitationRef(BaseModel):
    """A graph row and optional signed edge selected for an Artifact citation."""

    model_config = ConfigDict(extra="forbid")

    record_id: uuid.UUID
    claim_id: uuid.UUID | None = None
    edge_kind: Literal["proves", "favors"] | None = None

    @model_validator(mode="after")
    def validate_edge(self) -> ArtifactCitationRef:
        """Require the two coordinates of an evidence edge together."""
        if (self.claim_id is None) != (self.edge_kind is None):
            raise ValueError("Evidence citations need a claim and edge kind.")
        return self


class ArtifactCitation(BaseModel):
    """A publication-time snapshot of one row and optional signed edge."""

    record_id: uuid.UUID
    kind: str
    seq: int
    title: str
    claim_id: uuid.UUID | None = None
    claim_kind: str | None = None
    claim_seq: int | None = None
    claim_title: str | None = None
    edge_kind: Literal["proves", "favors"] | None = None
    valence: float | None = Field(default=None, ge=-1, le=1)
    note: str | None = Field(default=None, max_length=4_000)


class ArtifactFindingDraft(BaseModel):
    """One conclusion with measured outcome and explicit uncertainty."""

    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1, max_length=2_000)
    outcome: ArtifactOutcomeDraft
    uncertainty: str = Field(min_length=1, max_length=2_000)
    citations: list[ArtifactCitationRef] = Field(min_length=1, max_length=16)

    @field_validator("claim", "uncertainty")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        """Reject prose that renders as an empty finding."""
        if not value.strip():
            raise ValueError("Finding text must not be blank.")
        return value


class ArtifactSectionDraft(BaseModel):
    """One bounded direction or result, with details closed by default."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(max_length=2_000)
    details: str = Field(max_length=8_000)
    findings: list[ArtifactFindingDraft] = Field(default_factory=list, max_length=12)

    @field_validator("title", "summary")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        """Reject invisible section headings and summaries."""
        if not value.strip():
            raise ValueError("Section text must not be blank.")
        return value


class ArtifactFinding(BaseModel):
    """A conclusion whose graph references are frozen at publication."""

    claim: str
    outcome: ArtifactOutcome
    uncertainty: str
    citations: list[ArtifactCitation]


class ArtifactSection(BaseModel):
    """A published section with nested details and evidenced findings."""

    title: str
    summary: str
    details: str
    findings: list[ArtifactFinding]


class ArtifactOutcome(BaseModel):
    """A measured result, denominator, and evaluation split."""

    model_config = ConfigDict(extra="forbid")

    result: str = Field(min_length=1, max_length=2_000)
    denominator: int = Field(ge=0, le=2**53 - 1)
    split: str = Field(min_length=1, max_length=500)

    @field_validator("result", "split")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        """Reject a result or split with no visible text."""
        if not value.strip():
            raise ValueError("Outcome text must not be blank.")
        return value


class ArtifactOutcomeDraft(ArtifactOutcome):
    """A new finding must name a positive evaluation denominator."""

    denominator: int = Field(ge=1, le=2**53 - 1)


class PublishArtifactContent(BaseModel):
    """A bounded publication request, separate from canvas mutations."""

    model_config = ConfigDict(extra="forbid")

    previous_artifact_id: uuid.UUID | None = None
    issue_id: uuid.UUID
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=4_000)
    format: Literal["html", "structured"]
    html: str | None = None
    sections: list[ArtifactSectionDraft] = Field(default_factory=list, max_length=24)
    citations: list[ArtifactCitationRef] = Field(default_factory=list, max_length=64)

    @field_validator("title", "summary")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        """Reject invisible Artifact headings and summaries."""
        if not value.strip():
            raise ValueError("Artifact text must not be blank.")
        return value

    @model_validator(mode="after")
    def validate_format(self) -> PublishArtifactContent:
        """Keep HTML and structured sections as distinct Artifact formats.

        Returns:
          request: The validated publication request.

        """
        html = self.html or ""
        if self.format == "html" and (not html or self.sections):
            raise ValueError("HTML Artifacts need HTML and no structured sections.")
        if self.format == "structured" and (self.html is not None or not self.sections):
            raise ValueError("Structured Artifacts need sections and no HTML.")
        citation_count = len(self.citations) + sum(
            len(finding.citations)
            for section in self.sections
            for finding in section.findings
        )
        if citation_count > 128:
            raise ValueError("Artifact has more than 128 citations.")
        # Only HTML can reach the cap: the field and citation limits keep the largest
        # structured request at 6.5 MB of JSON, even with every character escaped.
        if (
            self.format == "html"
            and self.html is not None
            and len(self.html.encode("utf-8")) > 30_000_000
        ):
            raise ValueError("Artifact file exceeds 30 MB.")
        return self


class ArtifactContentRevision(BaseModel):
    """Immutable Artifact content shared with authenticated teammates."""

    revision: int = Field(ge=1)
    artifact_id: uuid.UUID
    issue_id: uuid.UUID
    title: str
    summary: str
    author: str
    created_at: datetime
    scope: Literal["team"] = "team"
    format: Literal["html", "structured"]
    html: str | None
    sections: list[ArtifactSection]
    citations: list[ArtifactCitation]


async def publish_artifact_content(
    store: Store,
    *,
    user_id: uuid.UUID,
    author: str,
    api_key_id: uuid.UUID | None,
    body: PublishArtifactContent,
    key: uuid.UUID,
    principal: Principal | None = None,
) -> ArtifactContentRevision:
    """Append one Artifact revision and its graph row in one transaction.

    The source Issue and every cited row must be ones ``principal`` may read; any
    other is refused as missing, so the frozen content copies nothing hidden. The
    Artifact is filed from ``chat``, else from the chat its Issue or its previous
    revision was filed from, and is then read as that chat is.

    Args:
      store: Shared graph store and database engine.
      user_id: Authenticated publisher.
      author: Server-attested account email.
      api_key_id: Credential used by an agent, if any.
      body: Bounded Artifact content and graph references.
      key: Retry-safe publication key.
      principal: Request reader; None preserves trusted reads.
      chat: The session that began the science chat the assistant publishes from;
        None for none.

    Returns:
      revision: Published or identically replayed immutable revision.

    """
    request_hash = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    # This key names content publication, not the Artifact's created event.
    # Otherwise a prior graph submit with the same key can supply its Artifact.
    set_client_change_id(None)
    async with notify_after_commit(), store.engine.acquire() as conn, tx(conn):
        if not await conn.fetchval(
            "SELECT 1 FROM users WHERE id = $1 AND status = 'active' FOR UPDATE",
            user_id,
        ):
            raise ValueError("Publisher account is not active.")
        replay = await conn.fetchrow(
            "SELECT revisions.report_id, revisions.revision, revisions.artifact_id, "
            "revisions.content, revisions.created_at, revisions.request_hash, "
            "revisions.author_email AS author, reports.issue_id "
            "FROM visual_report_revisions AS revisions "
            "JOIN visual_reports AS reports ON reports.id = revisions.report_id "
            "WHERE revisions.author_id = $1 AND revisions.publish_key = $2",
            user_id,
            key,
        )
        if replay is not None:
            if replay["request_hash"] != request_hash:
                raise ArtifactContentConflictError("Publication key already used.")
            return _revision_from_row(cast("Mapping[str, object]", replay))
        params: list[object] = [body.issue_id]
        predicate = inquiry_read_filter(
            "inquiries.id",
            policy=store.access_policy,
            principal=principal,
            params=params,
        )
        issue = await conn.fetchval(
            vetted_sql(
                "SELECT kind FROM inquiries WHERE id = $1",
                "" if predicate == "TRUE" else f" AND ({predicate})",
                " FOR SHARE",
            ),
            *params,
        )
        if issue != "Issue":
            raise ValueError("Artifact source must be an existing Issue.")
        if body.previous_artifact_id is None:
            report_id = uuid.uuid4()
            await conn.execute(
                "INSERT INTO visual_reports (id, issue_id, created_by) "
                "VALUES ($1, $2, $3)",
                report_id,
                body.issue_id,
                user_id,
            )
        else:
            report = await conn.fetchrow(
                "SELECT reports.id, reports.issue_id FROM visual_reports AS reports "
                "JOIN visual_report_revisions AS revisions "
                "ON revisions.report_id = reports.id "
                "WHERE revisions.artifact_id = $1 FOR UPDATE OF reports",
                body.previous_artifact_id,
            )
            if report is None or report["issue_id"] != body.issue_id:
                raise ValueError("Previous Artifact does not belong to this Issue.")
            report_id = uuid.UUID(str(report["id"]))
        content, content_bytes = await _snapshot_content(
            conn,
            body,
            policy=store.access_policy,
            principal=principal,
        )
        # A purge deletes the Artifact's row but keeps its revision, so the sum
        # counts only revisions whose Artifact still exists.
        used_bytes = from_plain(
            await conn.fetchval(
                "SELECT coalesce(sum(revisions.content_bytes), 0)::bigint "
                "FROM visual_report_revisions AS revisions "
                "WHERE revisions.author_id = $1 AND EXISTS "
                "(SELECT 1 FROM inquiries WHERE inquiries.id = revisions.artifact_id)",
                user_id,
            ),
            int,
        )
        if used_bytes + content_bytes > 500_000_000:
            raise ValueError("Publisher Artifact storage exceeds 500 MB.")
        revision = from_plain(
            await conn.fetchval(
                "SELECT coalesce(max(revision), 0) + 1 "
                "FROM visual_report_revisions WHERE report_id = $1",
                report_id,
            ),
            int,
        )
        revision_row = SubmitArtifact(
            title=f"{body.title} (revision {revision})",
            description=body.summary,
            status="complete",
            account=author,
        )
        artifact_id = await store.submit_artifact(
            revision_row,
            api_key_id=api_key_id,
            actor=author,
            conn=conn,
            principal=principal,
        )
        cause = await conn.fetchval(
            "SELECT id FROM change_log WHERE subject_id = $1 AND kind = 'created'",
            artifact_id,
        )
        if cause is None:
            raise RuntimeError("Artifact creation audit is missing.")
        await store.insert_edge_and_audit(
            conn,
            subject_id=artifact_id,
            subject_kind="Artifact",
            to_id=body.issue_id,
            edge_kind="produced_by",
            api_key_id=api_key_id,
            actor=author,
            caused_by=uuid.UUID(str(cause)),
        )
        if body.previous_artifact_id is not None:
            # Revisions stay immutable, so this edge is what leads a reader of an
            # old link to the latest one ("Superseded by" in v2).
            await store.insert_edge_and_audit(
                conn,
                subject_id=artifact_id,
                subject_kind="Artifact",
                to_id=body.previous_artifact_id,
                edge_kind="supersedes",
                api_key_id=api_key_id,
                actor=author,
                caused_by=uuid.UUID(str(cause)),
            )
        row = await conn.fetchrow(
            "INSERT INTO visual_report_revisions "
            "(report_id, revision, artifact_id, author_id, author_email, content, "
            "content_bytes, publish_key, request_hash) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) "
            "RETURNING report_id, revision, artifact_id, content, created_at",
            report_id,
            revision,
            artifact_id,
            user_id,
            author,
            content,
            content_bytes,
            key,
            request_hash,
        )
        if row is None:
            raise RuntimeError("Artifact revision insert returned no row.")
        return _revision_from_row(
            {**dict(row), "author": author, "issue_id": body.issue_id},
        )


async def read_artifact_content(
    store: Store,
    artifact_id: uuid.UUID,
    *,
    principal: Principal | None = None,
) -> ArtifactContentRevision | None:
    """Read the immutable content stored by one Artifact, if ``principal`` reads it.

    Args:
      store: Shared graph store and database engine.
      artifact_id: Canonical Artifact identity for this revision.
      principal: Request reader; None preserves trusted reads.

    Returns:
      revision: The requested content, or None when absent or its Artifact is one
        ``principal`` may not read.

    """
    async with store.engine.acquire() as conn:
        return await read_artifact_content_on_conn(
            conn,
            artifact_id,
            policy=store.access_policy,
            principal=principal,
        )


async def read_artifact_content_on_conn(
    conn: Conn,
    artifact_id: uuid.UUID,
    *,
    policy: AccessPolicy | None = None,
    principal: Principal | None = None,
) -> ArtifactContentRevision | None:
    """Resolve one published Artifact on the caller's transaction connection.

    Args:
      conn: Connection holding the caller's canvas transaction.
      artifact_id: Canonical Artifact identity for this revision.
      policy: Deployment policy; None preserves trusted reads.
      principal: Request reader; None preserves trusted reads.

    Returns:
      revision: The requested content, or None when absent or its Artifact is one
        ``principal`` may not read.

    """
    params: list[object] = [artifact_id]
    predicate = inquiry_read_filter(
        "revisions.artifact_id",
        policy=policy,
        principal=principal,
        params=params,
    )
    row = await conn.fetchrow(
        vetted_sql(
            "SELECT revisions.report_id, revisions.revision, revisions.artifact_id, "
            "revisions.content, revisions.created_at, "
            "revisions.author_email AS author, "
            "reports.issue_id FROM visual_report_revisions AS revisions "
            "JOIN visual_reports AS reports ON reports.id = revisions.report_id "
            "WHERE revisions.artifact_id = $1",
            "" if predicate == "TRUE" else f" AND ({predicate})",
        ),
        *params,
    )
    if row is None:
        return None
    return _revision_from_row(cast("Mapping[str, object]", row))


async def _snapshot_content(
    conn: Conn,
    body: PublishArtifactContent,
    *,
    policy: AccessPolicy,
    principal: Principal | None,
) -> tuple[dict[str, object], int]:
    """Resolve row titles and signed edges before freezing Artifact content."""
    snapshot = _Snapshot(conn=conn, policy=policy, principal=principal)
    citations = [await snapshot.citation(ref) for ref in body.citations]
    sections = [await snapshot.section(draft) for draft in body.sections]
    content: dict[str, object] = {
        "title": body.title,
        "summary": body.summary,
        "format": body.format,
        "html": body.html,
        "sections": [section.model_dump(mode="json") for section in sections],
        "citations": [citation.model_dump(mode="json") for citation in citations],
    }
    # No size cap here: the draft's field limits bound structured JSON near 20 MB.
    return content, len(json.dumps(content, ensure_ascii=False).encode())


@dataclass(frozen=True, slots=True, kw_only=True)
class _Snapshot:
    """Freezes one revision's citations, each read once, as ``principal`` reads."""

    conn: Conn
    policy: AccessPolicy
    principal: Principal | None
    cache: dict[tuple[uuid.UUID, uuid.UUID | None, str | None], ArtifactCitation] = (
        field(default_factory=dict)
    )

    async def section(self, draft: ArtifactSectionDraft) -> ArtifactSection:
        """Freeze each finding and citation in one structured section.

        Args:
          draft: The section as the publisher sent it.

        Returns:
          section: The section with every citation frozen.

        """
        return ArtifactSection(
            title=draft.title,
            summary=draft.summary,
            details=draft.details,
            findings=[await self._finding(item) for item in draft.findings],
        )

    async def citation(self, ref: ArtifactCitationRef) -> ArtifactCitation:
        """Read each source-edge pair once per Artifact revision.

        Args:
          ref: The cited row and optional signed edge.

        Returns:
          citation: The frozen row and edge.

        Raises:
          ValueError: The row, or the claim or edge, is missing or hidden.

        """
        key = (ref.record_id, ref.claim_id, ref.edge_kind)
        if key not in self.cache:
            self.cache[key] = await self._citation(ref)
        return self.cache[key]

    async def _finding(self, draft: ArtifactFindingDraft) -> ArtifactFinding:
        """Freeze a finding and its cited graph evidence."""
        return ArtifactFinding(
            claim=draft.claim,
            outcome=draft.outcome,
            uncertainty=draft.uncertainty,
            citations=[await self.citation(ref) for ref in draft.citations],
        )

    async def _row(self, record_id: uuid.UUID) -> Record | None:
        """Read one row's kind, seq and title, when ``principal`` may read it."""
        params: list[object] = [record_id]
        predicate = inquiry_read_filter(
            "inquiries.id",
            policy=self.policy,
            principal=self.principal,
            params=params,
        )
        return await self.conn.fetchrow(
            vetted_sql(
                "SELECT kind, seq, title FROM inquiries WHERE id = $1",
                "" if predicate == "TRUE" else f" AND ({predicate})",
            ),
            *params,
        )

    async def _citation(self, ref: ArtifactCitationRef) -> ArtifactCitation:
        """Copy a live row and optional signed edge into immutable Artifact JSON."""
        record = await self._row(ref.record_id)
        if record is None:
            raise ValueError("Cited record does not exist.")
        citation = ArtifactCitation(
            record_id=ref.record_id,
            kind=from_plain(record["kind"], str),
            seq=from_plain(record["seq"], int),
            title=from_plain(record["title"], str)[:2_000],
        )
        if ref.claim_id is None:
            return citation
        return await _signed_citation(
            self.conn,
            citation,
            ref=ref,
            claim=await self._row(ref.claim_id),
        )


async def _signed_citation(
    conn: Conn,
    citation: ArtifactCitation,
    *,
    ref: ArtifactCitationRef,
    claim: Record | None,
) -> ArtifactCitation:
    """Add a cited claim and its signed edge to ``citation``."""
    edge = await conn.fetchrow(
        "SELECT valence, note FROM edges WHERE from_id = $1 "
        "AND to_id = $2 AND edge_kind = $3",
        ref.record_id,
        ref.claim_id,
        ref.edge_kind,
    )
    if claim is None or edge is None or edge["valence"] is None:
        raise ValueError("Cited signed evidence edge does not exist.")
    note = cast(str | None, edge["note"])
    if note is not None and len(note) > 4_000:
        raise ValueError("Cited edge note exceeds 4,000 characters.")
    return ArtifactCitation(
        record_id=citation.record_id,
        kind=citation.kind,
        seq=citation.seq,
        title=citation.title,
        claim_id=ref.claim_id,
        claim_kind=from_plain(claim["kind"], str),
        claim_seq=from_plain(claim["seq"], int),
        claim_title=from_plain(claim["title"], str)[:2_000],
        edge_kind=ref.edge_kind,
        valence=from_plain(edge["valence"], float),
        note=note,
    )


def _revision_from_row(row: Mapping[str, object]) -> ArtifactContentRevision:
    """Validate stored JSON and return its exact publication metadata."""
    content = cast("Mapping[str, object]", row["content"])
    return ArtifactContentRevision.model_validate(
        {
            **content,
            "revision": row["revision"],
            "artifact_id": row["artifact_id"],
            "issue_id": row["issue_id"],
            "author": row["author"],
            "created_at": row["created_at"],
        },
    )
