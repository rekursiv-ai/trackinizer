"""Routes for the session IR: append records, list parts, read a part.

A session is several FILES -- claude splits on compaction, codex forks -- so
every route names a ``part``: the append resolves one from the file's
basename, ``parts`` lists them, ``records`` pages through one, and ``history``
pages back through the lines or the tasks of all of them.

There is deliberately no ``search`` route. Matching records is a filter on the
AgentSession list (``trax agentsession tool_call re bar``), not a second query
surface with its own grammar.

The append requires ``writer``, and for a science chat the key that opened the part
it writes, or for a new part a key the chat takes a run from; the reads require
``viewer``. Each route also answers 403 ``session_audience`` to a caller
who neither opened the session nor reads it. A read takes an ``asker`` and a ``chat``:
the configured assistant reads for that user, on the user's rights and never its own,
into the chat it answers them in (see ``require_session_access``), and anyone else's
``asker`` and ``chat`` are ignored. Tenant scope is derived by joining to
``inquiries``, as every session route does. An append by a remote agent's process
key is shown, once stored, to the deployment's agent policy (``agent_policy_gate``).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, NotRequired, TypedDict
from uuid import UUID

import json

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from treekle import ReadError, from_plain, immutable

from trackinizer.server.api._deps import (
    get_assistant,
    get_chat_orgs,
    get_session_relay,
    get_staff,
    get_store,
)
from trackinizer.server.api._routes_shared import refusal
from trackinizer.server.api.agent_policy_gate import after_stored
from trackinizer.server.api.session_access import (
    require_session_access,
    require_session_write_access,
    resolve_asker,
)
from trackinizer.server.api.session_identity import require_session
from trackinizer.server.audience import member_names
from trackinizer.server.auth import AuthIdentity, require_role
from trackinizer.server.session_reaper import revive_if_reaped
from trackinizer.server.store.session_ir import PartFile, StalePartError
from trackinizer.server.visuals.session_usage import SessionUsage, session_usage
from trackinizer.types.session_records import (
    served_kind,
    served_payload,
    tool_attachments_omitted,
)
from trackinizer.wire.routes import DEFAULT_LIST_LIMIT, MAX_LIST_LIMIT
from trackinizer.wire.wire_session_ir import (
    CLIENT_OUTDATED,
    AppendRecordsRequest,
    AppendRecordsResponse,
    HistoryOf,
    PartBody,
    ReadHistoryResponse,
    ReadPartsResponse,
    ReadRecentTurnsResponse,
    ReadRecordsResponse,
    RecentTurnBody,
    RecordAt,
    RecordBody,
)
from trackinizer.wire.wire_session_relay import STALE_PART


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from treekle import PlainTree

    from trackinizer.types.session_records import SessionRecordRow


router = APIRouter()


@router.post("/api/sessions/{session_id}/records")
async def append_session_records_route(
    session_id: UUID,
    request: Request,
    body: AppendRecordsRequest,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
) -> AppendRecordsResponse:
    """Append one file's records, resolving its part server-side.

    The manifest and the records are stored in one transaction, the manifest
    first: it assigns the part number the records are keyed by, and it bounds
    every reader (``idx < records``). Once it commits, each record it wrote is
    pushed to the session's open viewers, as ``GET .../records`` returns it without
    ``tool_attachments``.

    A ``sagent`` journal is written only to the session's newest part or a new
    one: another process continued the session in a newer part, and an older one
    is refused with 409 ``stale_part``. So is a new part from an agent process
    once one started later for its session has opened the newest: stopped while it
    still restored the session, it would end the one started in its place.

    Args:
      session_id: AgentSession ID to append to.
      request: FastAPI request (carries auth and store).
      body: Records and manifest to append.
      identity: Authenticated writer or viewer who opened this session.

    Returns:
      result: AppendRecordsResponse with row counts.

    """
    store = get_store(request)
    session = await require_session(store, session_id)
    require_session_write_access(identity, session)
    await require_session_access(request, identity, session=session, mode="write")
    _refuse_outdated_records(body.records)
    # A run closed for silence that uploads again was alive all along; reopen
    # its session first, or the append is refused as a write to an ended one.
    if session.ended is not None:
        _ = await revive_if_reaped(store, session_id=session_id)
    manifest = body.manifest
    try:
        appended = await store.append_session_part(
            session_id,
            file=None
            if manifest is None
            else PartFile(
                name=body.name,
                metadata=immutable(from_plain(manifest.metadata, dict[str, object])),
                ir_id=manifest.ir_id,
                format=manifest.format,
                records=manifest.records,
            ),
            # The part each row names is the one its file resolves to.
            rows=[record.row(session_id, 0) for record in body.records],
            api_key_id=identity.api_key_id,
        )
    except StalePartError as error:
        raise refusal(409, code=STALE_PART, message=str(error)) from error
    # Stored first, then read back and pushed: a viewer is told only of what a read
    # returns, the part's bound included. Only when one watches: rebuilding every
    # record of an upload no one follows was most of an append's time.
    relay = get_session_relay(request)
    if appended.part is not None and appended.written and relay.watched(session_id):
        shown = set(appended.written)
        stored = await store.read_session_records(
            session_id,
            part=appended.part,
            after_idx=min(shown) - 1,
            limit=max(shown) - min(shown) + 1,
        )
        relay.publish_records(
            session_id,
            part=appended.part,
            records=await _served_records(
                request,
                session_id=session_id,
                rows=[row for row in stored if row.idx in shown],
                tool_attachments=False,
            ),
        )
    # After the store commits, so the policy is shown only records that are kept.
    if appended.part is not None:
        await after_stored(
            request,
            identity,
            session_id=session_id,
            part=appended.part,
            records=body.records,
        )
    await store.record_session_seen(session_id, at=datetime.now(UTC), polled=False)
    return AppendRecordsResponse(
        part=appended.part,
        written=len(appended.written),
        skipped=appended.skipped,
    )


@router.get("/api/sessions/{session_id}/parts")
async def read_session_parts_route(
    session_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    asker: str | None = None,
    chat: UUID | None = None,
) -> ReadPartsResponse:
    """List the files this session was captured from, in ``part`` order.

    Args:
      session_id: AgentSession ID to list parts from.
      request: FastAPI request (carries auth and store).
      identity: Authenticated reader.
      asker: The account the configured assistant reads for.
      chat: The conversation the configured assistant reads into.

    Returns:
      result: ReadPartsResponse with manifest info for each part.

    """
    store = get_store(request)
    await require_session_access(
        request,
        identity,
        session=await require_session(store, session_id),
        mode="read",
        asker=await resolve_asker(request, identity, email=asker, chat=chat),
    )
    manifests = await store.read_session_manifests(session_id)
    return ReadPartsResponse(
        parts=[
            PartBody(
                part=m.part,
                name=m.name,
                format=m.format,
                records=m.records,
                # Carried so a resume can rewrite the file byte-exactly; see
                # ``PartBody.metadata``.
                metadata=m.metadata,
                ir_id=m.ir_id,
            )
            for m in manifests
        ],
    )


@router.get("/api/sessions/{session_id}/usage")
async def read_session_usage_route(
    session_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    asker: str | None = None,
    chat: UUID | None = None,
) -> SessionUsage:
    """Say what the session's model calls used and cost, as sagent's status line does.

    Args:
      session_id: AgentSession ID to total.
      request: FastAPI request (carries auth and store).
      identity: Authenticated reader.
      asker: The account the configured assistant reads for.
      chat: The conversation the configured assistant reads into.

    Returns:
      usage: The tokens its calls sent and got, how full its window is, and the cost.

    """
    store = get_store(request)
    await require_session_access(
        request,
        identity,
        session=await require_session(store, session_id),
        mode="read",
        asker=await resolve_asker(request, identity, email=asker, chat=chat),
    )
    # The records are read here, beside the check, rather than in a helper: a helper
    # that returns a session's records is one more reader a later route could call
    # without the check.
    manifests = await store.read_session_manifests(session_id)
    rows: list[SessionRecordRow] = []
    for manifest in manifests:
        after_idx = -1
        while page := await store.read_session_records(
            session_id,
            part=manifest.part,
            after_idx=after_idx,
            limit=MAX_LIST_LIMIT,
            plaintext_only=True,
        ):
            rows.extend(page)
            if len(page) < MAX_LIST_LIMIT:
                break
            after_idx = page[-1].idx
    return session_usage(
        rows,
        formats={manifest.part: manifest.format for manifest in manifests},
        today=datetime.now(UTC).date(),
    )


@router.get("/api/sessions/{session_id}/records")
async def read_session_records_route(
    session_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    part: int = 0,
    after_idx: int = -1,
    limit: int = DEFAULT_LIST_LIMIT,
    plaintext_only: bool = False,
    tool_attachments: bool = True,
    asker: str | None = None,
    chat: UUID | None = None,
) -> ReadRecordsResponse:
    """Read one page of a part's records.

    ``after_idx`` is an EXCLUSIVE lower bound rather than an offset, so paging
    is stable while a capture is still appending: an offset would re-window
    every time the part grew.

    ``plaintext_only`` skips the ciphertext splice, which is what a viewer
    wants -- only a replay needs the encrypted half, and it is the largest
    thing on the row. A viewer leaves out ``tool_attachments`` too: it shows an
    image a tool read by its type and size alone.

    Args:
      session_id: AgentSession ID to read from.
      request: FastAPI request (carries auth and store).
      identity: Authenticated reader.
      part: Which file, as ``GET .../parts`` numbers it; ``-1`` holds turns
        backfilled from the retired event log.
      after_idx: Exclusive lower bound on idx (cursor-based paging).
      limit: Max rows per page.
      plaintext_only: Omit ciphertext.
      tool_attachments: Serve the bytes of what tools attached to their output;
        without them each attachment's ``data`` is ``{"omitted_bytes": N}``.
      asker: The account the configured assistant reads for.
      chat: The conversation the configured assistant reads into.

    Returns:
      result: ReadRecordsResponse with matching records.

    """
    if limit < 1 or limit > MAX_LIST_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"limit must be in [1, {MAX_LIST_LIMIT}]",
        )
    # ``part`` is not range-checked. The listing names the reserved ``-1``, and a
    # reader fetches every part it names, so refusing one blanks the transcript.
    # A number no file resolved to has no manifest and reads as empty.
    store = get_store(request)
    await require_session_access(
        request,
        identity,
        session=await require_session(store, session_id),
        mode="read",
        asker=await resolve_asker(request, identity, email=asker, chat=chat),
    )
    rows = await store.read_session_records(
        session_id,
        part=part,
        after_idx=after_idx,
        limit=limit,
        plaintext_only=plaintext_only,
    )
    return ReadRecordsResponse(
        part=part,
        records=await _served_records(
            request,
            session_id=session_id,
            rows=rows,
            tool_attachments=tool_attachments,
        ),
    )


@router.get("/api/sessions/{session_id}/download")
async def download_session_route(
    session_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    asker: str | None = None,
    chat: UUID | None = None,
) -> Response:
    """Answer every part's records as one JSON-lines file, for a person to keep.

    The first line names the session and its parts; each later line is one record
    as ``GET .../records`` serves it, with its ``part``. Bodies are read as a replay
    reads them, so an offloaded body comes back whole; the ciphertext is left out,
    since no person can use it.

    Args:
      session_id: AgentSession ID to download.
      request: FastAPI request (carries auth and store).
      identity: Authenticated reader.
      asker: The account the configured assistant reads for.
      chat: The conversation the configured assistant reads into.

    Returns:
      response: The file, as an attachment named for the session's number.

    """
    store = get_store(request)
    session = await require_session(store, session_id)
    await require_session_access(
        request,
        identity,
        session=session,
        mode="read",
        asker=await resolve_asker(request, identity, email=asker, chat=chat),
    )
    # Read here, beside the check, as the usage route reads: a helper returning a
    # session's records is one more reader a later route could call unchecked.
    manifests = await store.read_session_manifests(session_id)
    header = {
        "session_id": str(session_id),
        "seq": session.seq,
        "parts": [
            {"part": m.part, "name": m.name, "format": m.format, "records": m.records}
            for m in manifests
        ],
    }
    lines = [json.dumps(header)]
    for manifest in manifests:
        after_idx = -1
        while page := await store.read_session_records(
            session_id,
            part=manifest.part,
            after_idx=after_idx,
            limit=MAX_LIST_LIMIT,
            plaintext_only=False,
        ):
            lines.extend(
                json.dumps(
                    {
                        "part": manifest.part,
                        **record.model_dump(mode="json", exclude={"ciphertext"}),
                    },
                )
                for record in await _served_records(
                    request,
                    session_id=session_id,
                    rows=page,
                    tool_attachments=True,
                )
            )
            if len(page) < MAX_LIST_LIMIT:
                break
            after_idx = page[-1].idx
    return Response(
        content="".join(f"{line}\n" for line in lines),
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": (
                f'attachment; filename="AgentSession-{session.seq}.jsonl"'
            ),
        },
    )


@router.get("/api/sessions/{session_id}/turns")
async def read_recent_session_turns_route(
    session_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    limit: int = 20,
    asker: str | None = None,
    chat: UUID | None = None,
) -> ReadRecentTurnsResponse:
    """Read recent conversation turns without transferring intervening tools.

    Args:
      session_id: AgentSession ID to read from.
      request: FastAPI request carrying auth and store.
      identity: Authenticated reader.
      limit: Maximum user and assistant turns, from 1 through 100.
      asker: The account the configured assistant reads for.
      chat: The conversation the configured assistant reads into.

    Returns:
      result: The newest turns in display order across session parts.

    """
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=400, detail="limit must be in [1, 100]")
    store = get_store(request)
    await require_session_access(
        request,
        identity,
        session=await require_session(store, session_id),
        mode="read",
        asker=await resolve_asker(request, identity, email=asker, chat=chat),
    )
    turns = await store.read_recent_session_turns(session_id, limit=limit)
    return ReadRecentTurnsResponse(
        turns=[
            RecentTurnBody(
                part=turn.part,
                idx=turn.idx,
                kind=turn.kind,
                content=turn.content,
            )
            for turn in turns
        ],
    )


@router.get("/api/sessions/{session_id}/history")
async def read_session_history_route(
    session_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    *,
    of: HistoryOf,
    before_part: int | None = None,
    before_idx: int | None = None,
    limit: int = 30,
    asker: str | None = None,
    chat: UUID | None = None,
) -> ReadHistoryResponse:
    """Read one page of a session's lines or tasks, newest first across its parts.

    What a reader holding only a chat's newest records needs of its whole history:
    the people's lines and answers before them, or its tasks, each with what ended
    it. Served as ``plaintext_only``.

    Args:
      session_id: AgentSession ID to read from.
      request: FastAPI request (carries auth and store).
      identity: Authenticated reader.
      of: What the page holds (``HistoryOf``).
      before_part: The part of the record the page ends before, as the newer
        page's ``before`` names it; with ``before_idx``, or neither for the newest.
      before_idx: That record's position in its part.
      limit: How many lines or tasks the page holds, from 1 through 100.
      asker: The account the configured assistant reads for.
      chat: The conversation the configured assistant reads into.

    Returns:
      result: The page's records by part, and where the page before it ends.

    """
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=400, detail="limit must be in [1, 100]")
    if (before_part is None) != (before_idx is None):
        raise HTTPException(
            status_code=400,
            detail="before_part and before_idx are given together or not at all",
        )
    store = get_store(request)
    await require_session_access(
        request,
        identity,
        session=await require_session(store, session_id),
        mode="read",
        asker=await resolve_asker(request, identity, email=asker, chat=chat),
    )
    history = await store.read_session_history(
        session_id,
        of=of,
        before=None
        if before_part is None or before_idx is None
        else (before_part, before_idx),
        limit=limit,
    )
    served = await _served_records(
        request,
        session_id=session_id,
        rows=history.rows,
        tool_attachments=True,
    )
    # The rows come in part order, so each part's list is made in that order.
    parts: dict[int, list[RecordBody]] = {}
    for row, record in zip(history.rows, served, strict=True):
        parts.setdefault(row.part, []).append(record)
    return ReadHistoryResponse(
        parts=[
            ReadRecordsResponse(part=part, records=records)
            for part, records in parts.items()
        ],
        before=None
        if history.before is None
        else RecordAt(part=history.before[0], idx=history.before[1]),
    )


# One lookup for the page: of the people the rows' stamps name, those who read the
# session (:func:`~trackinizer.server.audience.member_names`).
async def _served_records(
    request: Request,
    *,
    session_id: UUID,
    rows: Sequence[SessionRecordRow],
    tool_attachments: bool,
) -> list[RecordBody]:
    """Return ``rows`` as a client reads them, each naming whose line it is."""
    stamped = [_senders(row.payload) for row in rows]
    asked = {email for senders in stamped for email in senders}
    names: dict[str, str] = {}
    if asked:
        assistant = get_assistant(request)
        async with get_store(request).engine.acquire() as conn:
            names = await member_names(
                conn,
                session_id=session_id,
                emails=asked,
                staff=get_staff(request),
                orgs=get_chat_orgs(request),
                assistant="" if assistant is None else assistant.email,
            )
    return [
        _served(row, tool_attachments=tool_attachments).model_copy(
            update={
                "names": {
                    email: names[email.lower()]
                    for email in senders
                    if email.lower() in names
                },
            },
        )
        for row, senders in zip(rows, stamped, strict=True)
    ]


# The stamps Chat reads a person's line by (``chat/kinds.ts``): its author, a runner's
# delivery, a refused line's and a command's sender, and an old chat's ``sender``. A
# client writes them, so one that does not read as a string names no one rather than
# failing the whole page.
def _senders(payload: Mapping[str, PlainTree]) -> set[str]:
    """Return what a record's stamps name as whose line it is."""
    try:
        sender = from_plain(payload.get("sender", ""), str)
        extra = from_plain(payload.get("extra", {}), _Extra)
    except ReadError:
        return set()
    stamps = (
        extra.get("$inbound") or _Stamp(),
        extra.get("$delivery") or _Stamp(),
        extra.get("$command") or _Stamp(),
    )
    found = {sender, extra.get("author"), *(stamp.get("source") for stamp in stamps)}
    return {each for each in found if each is not None} - {""}


class _Stamp(TypedDict):
    source: NotRequired[str | None]


_Extra = TypedDict(
    "_Extra",
    {
        "author": NotRequired[str | None],
        "$inbound": NotRequired[_Stamp | None],
        "$delivery": NotRequired[_Stamp | None],
        "$command": NotRequired[_Stamp | None],
    },
)


# A legacy tool-call row holds a retired record class's payload, and clients read
# only the current ``ToolMessage`` shape, so each payload is converted on the way
# out, to a reader and to a viewer alike. The stored row is not rewritten.
def _served(row: SessionRecordRow, *, tool_attachments: bool) -> RecordBody:
    """Return ``row`` as a client reads it, a legacy payload in the current shape."""
    payload = served_payload(row.kind, row.payload)
    return RecordBody.of(
        replace(
            row,
            kind=served_kind(row.kind),
            payload=payload if tool_attachments else tool_attachments_omitted(payload),
        ),
    )


# A client older than short class tags names each class by its import path, which no
# reader of the stored record accepts. Its encoder tags the record itself that way, so
# the top-level tag alone tells it apart: a dotted tag deeper down may be provider JSON.
# 426 rather than 400 or 422: a client takes those as one record it can never store and
# sends a stand-in in its place, while any other refusal keeps its run capturing to a
# local file and shows the person this message.
def _refuse_outdated_records(records: Sequence[RecordBody]) -> None:
    """Refuse a batch any of whose records names its class by an import path."""
    if any(
        "." in tag
        for record in records
        if isinstance(tag := record.payload.get("py/object"), str)
    ):
        raise HTTPException(
            status_code=426,
            detail={
                "code": CLIENT_OUTDATED,
                "message": (
                    "Update this client and trax (uv tool upgrade --all): it writes "
                    "session records in a retired format"
                ),
            },
        )
