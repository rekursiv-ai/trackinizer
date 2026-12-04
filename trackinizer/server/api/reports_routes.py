"""Authenticated publication and exact-version reads of shared Artifacts."""

from __future__ import annotations

from typing import Annotated

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse

from trackinizer.server.api._deps import get_store
from trackinizer.server.api.locks import require_writable
from trackinizer.server.api.session_identity import request_principal
from trackinizer.server.artifact_capture import (
    with_capture_script,
    with_scrollbar_style,
)
from trackinizer.server.auth import AuthIdentity, require_role
from trackinizer.server.visuals.reports import (
    ArtifactContentConflictError,
    ArtifactContentRevision,
    PublishArtifactContent,
    publish_artifact_content,
    read_artifact_content,
)
from trackinizer.wire.artifact_html import CONTENT_SECURITY_POLICY


router = APIRouter()


@router.post(
    "/api/artifacts/content",
    response_model=ArtifactContentRevision,
    status_code=201,
)
async def publish_artifact_content_route(
    body: PublishArtifactContent,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("writer"))],
    key: Annotated[uuid.UUID, Header(alias="Idempotency-Key")],
) -> ArtifactContentRevision:
    """Publish a bounded revision and its Issue-produced Artifact atomically.

    Args:
      body: HTML or structured Artifact content and graph citations.
      request: Request carrying the graph Store.
      identity: Authenticated writer or agent credential.
      key: Retry-safe publication key.

    Returns:
      revision: Immutable Artifact content shared with signed-in teammates.

    """
    # The publication adds a ``produced_by`` edge into the Issue and a ``supersedes``
    # edge into the previous Artifact, so a lock on either refuses it.
    linked = [body.issue_id]
    if body.previous_artifact_id is not None:
        linked.append(body.previous_artifact_id)
    await require_writable(request, identity, linked)
    principal = await request_principal(request, identity)
    try:
        return await publish_artifact_content(
            get_store(request),
            user_id=identity.user_id,
            author=identity.email,
            api_key_id=identity.api_key_id,
            body=body,
            key=key,
            principal=principal,
        )
    except ArtifactContentConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get(
    "/api/artifacts/{artifact_id}/content",
    response_model=ArtifactContentRevision,
)
async def read_artifact_content_route(
    artifact_id: uuid.UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
) -> ArtifactContentRevision:
    """Read the content held by one Artifact the caller reads.

    An Artifact the caller may not read answers 404, as a missing one does.

    Args:
      artifact_id: Canonical Artifact identity for the publication.
      request: Request carrying the graph Store.
      identity: Authenticated teammate.

    Returns:
      artifact: Exact revision and its frozen citations.

    """
    artifact = await read_artifact_content(
        get_store(request),
        artifact_id,
        principal=await request_principal(request, identity),
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact content not found.")
    return artifact


@router.get(
    "/api/artifacts/{artifact_id}/html",
    response_class=HTMLResponse,
    responses={404: {"description": "No HTML Artifact with this id."}},
)
async def read_artifact_html_route(
    artifact_id: uuid.UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
) -> HTMLResponse:
    """Serve one HTML Artifact revision as a page: the link an agent shares.

    v2 embeds this same URL in its Artifact frame. The ``sandbox`` directive
    gives the page an opaque origin even when opened directly, so its scripts
    cannot read Trackinizer cookies or storage, nor call the API.

    An Artifact the caller may not read answers 404, as a missing one does.

    Args:
      artifact_id: Canonical Artifact identity for the revision.
      request: Request carrying the graph Store.
      identity: Authenticated teammate.

    Returns:
      page: The stored HTML, with the app's scrollbar and the script that answers
        the canvas's request for a picture, under the sandbox Content Security
        Policy.

    """
    artifact = await read_artifact_content(
        get_store(request),
        artifact_id,
        principal=await request_principal(request, identity),
    )
    if artifact is None or artifact.html is None:
        raise HTTPException(status_code=404, detail="HTML Artifact not found.")
    # ``private``: no shared cache may keep team content. ``no-transform``:
    # without it Cloudflare rewrites email-shaped text such as
    # ``user:%s@github.com`` into "[email protected]" and injects decoder and
    # bot-detection scripts this policy blocks, so viewers see and copy broken
    # text. Compression survives: caddy compresses before Cloudflare.
    return HTMLResponse(
        with_capture_script(with_scrollbar_style(artifact.html)),
        headers={
            "Content-Security-Policy": CONTENT_SECURITY_POLICY,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "private, no-transform",
        },
    )
