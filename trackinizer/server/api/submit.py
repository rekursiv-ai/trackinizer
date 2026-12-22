"""Inquiry create routes: one per kind plus a batch endpoint.

A single create route handles every inquiry kind, with the kind carried
as the lowercase URL token. The batch route fans the same per-kind
dispatch over many items in one all-or-nothing transaction.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError

from trackinizer.server.api._deps import get_store
from trackinizer.server.api.locks import referenced_ids, require_writable
from trackinizer.server.api.session_access import granted_audience, require_attributable
from trackinizer.server.api.session_identity import request_principal
from trackinizer.server.auth import AuthIdentity, assert_account_active, require_role
from trackinizer.wire.bodies import (
    SubmitAccessGroup,
    SubmitAgentSession,
    SubmitArtifact,
    SubmitBase,
    SubmitBatch,
    SubmitBelief,
    SubmitCodeChange,
    SubmitExperiment,
    SubmitIssue,
    SubmitItem,
    SubmitPaper,
    SubmitWebResult,
    SubmitWebSearch,
)
from trackinizer.wire.json_types import MutableJSON


if TYPE_CHECKING:
    from uuid import UUID

    from trackinizer.server.access_policy import Principal
    from trackinizer.server.store.core import Store


router = APIRouter()

# Each body class keyed by its PascalCase kind discriminator, read off the
# ``kind`` field's default: the ``kind`` literal is the one declaration of it.
_BODY_BY_KIND: dict[str, type[SubmitBase]] = {
    cast(str, body.model_fields["kind"].default): body
    for body in (
        SubmitIssue,
        SubmitArtifact,
        SubmitExperiment,
        SubmitPaper,
        SubmitBelief,
        SubmitCodeChange,
        SubmitWebResult,
        SubmitWebSearch,
        SubmitAgentSession,
        SubmitAccessGroup,
    )
}

# Lowercase URL kind token -> the PascalCase discriminator it names.
_KIND_BY_TOKEN: dict[str, str] = {kind.lower(): kind for kind in _BODY_BY_KIND}

# Lowercase URL kind token (the {kind} path segment) -> submit body. The
# token is just ``kind.lower()`` -- one canonical spelling per kind.
SUBMIT_BODY: dict[str, type[SubmitBase]] = {
    kind.lower(): body for kind, body in _BODY_BY_KIND.items()
}


# Register before /api/inquiries/{kind} so the static "batch" segment
# wins; Starlette matches routes in registration order.
@router.post("/api/inquiries/batch")
async def submit_batch_route(
    req: SubmitBatch,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("writer"))],
) -> MutableJSON:
    """Submit many inquiries in one all-or-nothing transaction.

    Every item commits together or none does: a single failure rolls the
    whole batch back, so no partial state is left behind. On success the
    response is ``{"ids": [...]}`` with the server-minted ids in input
    order. A failure propagates as the same HTTP error a single submit of
    that item would raise (e.g. 409 on a conflict, 422 on bad input). One
    item carrying ``modified`` from a non-admin 403s the batch. A batch naming a
    science ``chat`` is filed from it, which only the assistant does: every item
    is then read as the chat is.

    Args:
      req: SubmitBatch payload with items and edges to create atomically.
      request: FastAPI request object; used to fetch the store.
      identity: Authenticated writer; enforced by Depends(require_role("writer")).

    Returns:
      body: JSON object with "ids" key mapping to list of minted server IDs.

    """
    _require_admin_to_set_modified(identity, *req.items)
    await require_writable(request, identity, referenced_ids(req))
    store = get_store(request)
    session_audience = _opening_audience(identity, *req.items)
    # Resolve each item's account, then validate the DISTINCT set before the
    # all-or-nothing transaction: a single inactive account fails the whole
    # batch (matching the single-submit contract) without writing a partial
    # row, while a batch sharing one account costs one probe, not N.
    items: list[SubmitItem] = [
        item.model_copy(update={"account": _resolve_account(item, identity)})
        for item in req.items
    ]
    for account in {str(item.account) for item in items}:
        require_attributable(identity, account)
        await assert_account_active(store.engine, account)
    # Gate every edge endpoint that names an EXISTING row by UUID on.
    ids = await store.submit_batch(
        items,
        edges=req.edges,
        api_key_id=identity.api_key_id,
        # The batch actor when the caller supplied one, else the authenticated
        # principal as before. ``Store.submit_batch`` still lets an individual
        # item override it. Without this a CLI ``--as`` reached edits but not
        # creates, which recorded the wrong author on every batch-created row.
        actor=req.actor or identity.email,
        session_audience=session_audience,
        principal=await request_principal(request, identity),
        producer_session=identity.process.session_id if identity.process else None,
    )
    body: MutableJSON = {"ids": [str(row_id) for row_id in ids]}
    return body


@router.post("/api/inquiries/{kind}", status_code=201)
async def submit_route(
    kind: str,
    payload: MutableJSON,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("writer"))],
) -> MutableJSON:
    """Create one inquiry of the URL-token ``kind``; ``201`` on success.

    The body is validated against the matching ``SubmitX`` model. The
    ``kind`` discriminator is injected from the URL token, so callers
    never restate it and a mismatching body ``kind`` can't smuggle in a
    different model. ``modified`` from a non-admin is a 403.

    Args:
      kind: Lowercase URL token (e.g. "issue", "experiment") selecting the submit model.
      payload: JSON body to validate and submit; discriminator kind is auto-injected.
      request: FastAPI request object; used to fetch the store.
      identity: Authenticated writer; enforced by Depends(require_role("writer")).

    Returns:
      result: JSON with server-minted fields (id, created) merged into the input.

    """
    body_cls = SUBMIT_BODY.get(kind)
    if body_cls is None:
        raise HTTPException(status_code=404, detail=f"unknown inquiry kind {kind!r}")
    discriminator = _KIND_BY_TOKEN[kind]
    try:
        req = body_cls.model_validate({**payload, "kind": discriminator})
    except ValidationError as err:
        # ``include_context=False`` drops the per-error ``ctx`` (which carries
        # the raw ``ValueError`` for a custom field validator) so the detail is
        # JSON-serializable; without it any field-validator ``ValueError`` --
        # ``title``/``account``/``subscribers`` -- would 500 on response
        # encoding instead of returning the intended 422.
        raise HTTPException(
            status_code=422,
            detail=err.errors(include_context=False),
        ) from err
    _require_admin_to_set_modified(identity, req)
    await require_writable(request, identity, referenced_ids(req))
    return {
        "id": str(
            await _submit_one(
                get_store(request),
                req,
                identity,
                principal=await request_principal(request, identity),
            ),
        ),
    }


# Refused, never dropped: a silently dropped time would store a row the importer
# believes carries its historical dates.
def _require_admin_to_set_modified(identity: AuthIdentity, *bodies: SubmitBase) -> None:
    """Refuse ``modified`` from any caller but an admin, with 403."""
    if identity.role != "admin" and any(body.modified is not None for body in bodies):
        raise HTTPException(status_code=403, detail="Only an admin may set modified.")


# The default is the authenticated ``identity.email`` -- never the spoofable ``actor``
# override -- so an unspecified account always attributes the row to the real submitter.
def _resolve_account(req: SubmitBase, identity: AuthIdentity) -> str:
    """Pick the attributed account: the body override, else the creator."""
    return req.account or identity.email


async def _submit_one(
    store: Store,
    req: SubmitBase,
    identity: AuthIdentity,
    *,
    principal: Principal,
) -> UUID:
    session_audience = _opening_audience(identity, req)
    account = _resolve_account(req, identity)
    require_attributable(identity, account)
    await assert_account_active(store.engine, account)
    return await store.submit(
        req.model_copy(update={"account": account}),
        api_key_id=identity.api_key_id,
        actor=req.actor or identity.email,
        session_audience=session_audience,
        principal=principal,
    )


# Resolved only when a session is being opened: the pin says where a session goes, and a
# key whose pin its owner lost still files an Issue or an Artifact.
def _opening_audience(identity: AuthIdentity, *bodies: SubmitBase) -> str | None:
    """Return the audience the sessions among ``bodies`` open into, else ``None``."""
    if any(isinstance(body, SubmitAgentSession) for body in bodies):
        return granted_audience(identity)
    return None
