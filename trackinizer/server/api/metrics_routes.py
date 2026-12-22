"""Experiment-metric routes: ``log`` / ``read`` / mask ``query`` / ``write`` / ``rank``.

The server side of experiment-metric capture (the wandb ``log()`` analogue).
A run streams batches of step-grained points into ``experiment_metrics``;
``GET .../metrics`` reads them back, paginated. The mask query, masked write,
and cross-experiment rank are the ``trax metric`` grammar's surface. The two
mutating routes require the ``writer`` role; the reads require ``viewer``.
Every route reaches only the experiments the caller may read, as the
deployment's access policy says: any other is missing. The two mutating routes also
ask the policy whether the caller may write the experiment.

Thin by construction: ``Store.log_metrics`` / ``read_metrics`` /
``write_metrics_masked`` own the Experiment check (raising ``NotFoundError`` /
``ConflictError``, which the app maps to 404 / 409), and ``query_metrics``
owns mask validation (409). The mask query and rank select by id, so an id
that is not an Experiment matches no cells. These handlers only ask the policy
about a write, reject the other operation's controls, validate pagination, and
serialize.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from trackinizer.server.api._deps import get_store
from trackinizer.server.api._regex_guard import regex_failures_as_400
from trackinizer.server.api.query import parse_filter
from trackinizer.server.api.session_access import checked_row_writes, require_readable
from trackinizer.server.api.session_identity import request_principal
from trackinizer.server.auth import AuthIdentity, require_role
from trackinizer.wire.column_shapes import lowers_into_sql
from trackinizer.wire.routes import DEFAULT_LIST_LIMIT, MAX_LIST_LIMIT
from trackinizer.wire.wire_metrics import (
    EXPERIMENT_METRICS_PATH,
    LogMetricsRequest,
    LogMetricsResponse,
    ReadMetricsResponse,
)
from trackinizer.wire.wire_metrics_query import (
    EXPERIMENT_METRIC_QUERY_PATH,
    EXPERIMENT_METRIC_WRITE_PATH,
    METRIC_RANK_PATH,
    MetricQueryRequest,
    MetricQueryResponse,
    MetricRankRequest,
    MetricRankResponse,
    MetricRankRow,
    MetricWriteResponse,
    RankFilter,
)


if TYPE_CHECKING:
    from trackinizer.wire.filters import Filter


router = APIRouter()


@router.post(
    EXPERIMENT_METRICS_PATH,
    description=(
        "Batch-append metric points to an experiment.\n\n"
        "Idempotent on ``(experiment_id, key, step)``: a retried batch reports\n"
        "``logged=0``. ``Store.log_metrics`` rejects a non-Experiment id (409) or a\n"
        "missing one (404).\n\n"
        "Args:\n"
        "  experiment_id: Target Experiment inquiry id.\n"
        "  body: Request body with points array.\n"
        "  request: FastAPI Request context (used to get the store).\n\n"
        "Returns:\n"
        "  result: LogMetricsResponse with logged and skipped counts."
    ),
)
async def log_metrics_route(
    experiment_id: UUID,
    body: LogMetricsRequest,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("writer"))],
) -> LogMetricsResponse:
    """Batch-append metric points to an experiment.

    Idempotent on ``(experiment_id, key, step)``: a retried batch reports
    ``logged=0``. ``Store.log_metrics`` rejects a non-Experiment id (409) or a
    missing one (404).

    Args:
      experiment_id: Target Experiment inquiry id.
      body: Request body with points array.
      request: FastAPI Request context (used to get the store).
      identity: Authenticated caller, writer-role-gated.

    Returns:
      result: LogMetricsResponse with logged and skipped counts.

    """
    await require_readable(request, identity, [experiment_id])
    store = get_store(request)
    principal = await request_principal(request, identity)
    async with checked_row_writes(request, identity, [experiment_id]):
        logged, skipped = await store.log_metrics(
            experiment_id,
            body.points,
            principal=principal,
        )
    return LogMetricsResponse(logged=logged, skipped=skipped)


@router.get(
    EXPERIMENT_METRICS_PATH,
    description=(
        "Read one page of an experiment's metric points in ``(key, step)`` order.\n\n"
        "Paginated so a caller never pulls a whole large run at once; ``key``\n"
        "narrows to one metric. ``Store.read_metrics`` rejects a non-Experiment id\n"
        "(409) or a missing one (404), so an empty page means a run with no points.\n\n"
        "Args:\n"
        "  experiment_id: Target Experiment inquiry id.\n"
        "  request: FastAPI Request context (used to get the store).\n"
        "  limit: Max points per page; must be in [1, MAX_LIST_LIMIT].\n"
        "  offset: Number of points to skip from the start; must be >= 0.\n"
        "  key: Optional metric name to filter by.\n\n"
        "Returns:\n"
        "  result: ReadMetricsResponse with points array.\n\n"
        "Raises:\n"
        "  HTTPException: 400 if limit or offset invalid."
    ),
)
async def read_metrics_route(
    experiment_id: UUID,
    request: Request,
    *,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
    key: str | None = None,
) -> ReadMetricsResponse:
    """Read one page of an experiment's metric points in ``(key, step)`` order.

    Paginated so a caller never pulls a whole large run at once; ``key``
    narrows to one metric. ``Store.read_metrics`` rejects a non-Experiment id
    (409) or a missing one (404), so an empty page means a run with no points.

    Args:
      experiment_id: Target Experiment inquiry id.
      request: FastAPI Request context (used to get the store).
      identity: Authenticated caller, viewer-role-gated.
      limit: Max points per page; must be in [1, MAX_LIST_LIMIT].
      offset: Number of points to skip from the start; must be >= 0.
      key: Optional metric name to filter by.

    Returns:
      result: ReadMetricsResponse with points array.

    Raises:
      HTTPException: 400 if limit or offset invalid.

    """
    if limit < 1 or limit > MAX_LIST_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=f"limit must be in [1, {MAX_LIST_LIMIT}]",
        )
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset must be >= 0")
    store = get_store(request)
    points = await store.read_metrics(
        experiment_id,
        key=key,
        limit=limit,
        offset=offset,
        principal=await request_principal(request, identity),
    )
    return ReadMetricsResponse(points=points)


@router.post(
    EXPERIMENT_METRIC_QUERY_PATH,
    description=(
        "Read one experiment's masked metric cells (the mask-query surface).\n\n"
        "Args:\n"
        "  experiment_id: Experiment id.\n"
        "  body: Request body with masks, sort, and limit.\n"
        "  request: FastAPI Request context (used to get the store).\n\n"
        "Returns:\n"
        "  result: The MetricQueryResponse.\n\n"
        "Raises:\n"
        "  HTTPException: 400 if the body carries a write value."
    ),
)
async def query_metrics_route(
    experiment_id: UUID,
    body: MetricQueryRequest,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
) -> MetricQueryResponse:
    """Read one experiment's masked metric cells (the mask-query surface).

    Args:
      experiment_id: Experiment id.
      body: Request body with masks, sort, and limit.
      request: FastAPI Request context (used to get the store).
      identity: Authenticated caller, viewer-role-gated.

    Returns:
      result: The MetricQueryResponse.

    Raises:
      HTTPException: 400 if the body carries a write value.

    """
    _reject_write(body)
    store = get_store(request)
    rows = await store.query_metrics(
        [experiment_id],
        masks=body.masks,
        sort=body.sort,
        limit=body.limit,
        offset=body.offset or 0,
        principal=await request_principal(request, identity),
    )
    return MetricQueryResponse(points=[point for _eid, point in rows])


@router.post(
    EXPERIMENT_METRIC_WRITE_PATH,
    description=(
        "Assign ``body.write`` to every cell the mask selects (bulk upsert).\n\n"
        "Args:\n"
        "  experiment_id: Target Experiment inquiry id.\n"
        "  body: Request body with masks and write value.\n"
        "  request: FastAPI Request context (used to get the store).\n\n"
        "Returns:\n"
        "  result: MetricWriteResponse with count of cells written.\n\n"
        "Raises:\n"
        "  HTTPException: 400 if write value is missing."
    ),
)
async def write_metrics_route(
    experiment_id: UUID,
    body: MetricQueryRequest,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("writer"))],
) -> MetricWriteResponse:
    """Assign ``body.write`` to every cell the mask selects (bulk upsert).

    Args:
      experiment_id: Target Experiment inquiry id.
      body: Request body with masks and write value.
      request: FastAPI Request context (used to get the store).
      identity: Authenticated caller, writer-role-gated.

    Returns:
      result: MetricWriteResponse with count of cells written.

    Raises:
      HTTPException: 400 if write value is missing.

    """
    if body.write is None:
        raise HTTPException(status_code=400, detail="write requires a 'to' value")
    await require_readable(request, identity, [experiment_id])
    store = get_store(request)
    principal = await request_principal(request, identity)
    async with checked_row_writes(request, identity, [experiment_id]):
        written = await store.write_metrics_masked(
            experiment_id,
            masks=body.masks,
            value=body.write,
            principal=principal,
        )
    return MetricWriteResponse(written=written)


@router.post(
    METRIC_RANK_PATH,
    description=(
        "Cross-experiment masked read/rank over the given experiments.\n\n"
        "Each of ``filters`` is checked as the list route checks a ``filter``\n"
        "param, on the Experiment's columns, so a bad clause is the same 400.\n\n"
        "Args:\n"
        "  body: Request body with experiment_ids or filters, and query (masks, sort, limit, offset).\n"
        "  request: FastAPI Request context (used to get the store).\n\n"
        "Returns:\n"
        "  result: MetricRankResponse with rows array (experiment_id, point pairs).\n\n"
        "Raises:\n"
        "  HTTPException: 400 if the query carries a write value."
    ),
)
async def rank_metrics_route(
    body: MetricRankRequest,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_role("viewer"))],
) -> MetricRankResponse:
    """Cross-experiment masked read/rank over the given experiments.

    Each of ``filters`` is checked as the list route checks a ``filter``
    param, on the Experiment's columns, so a bad clause is the same 400.

    Args:
      body: Request body with experiment_ids or filters, and query (masks, sort, limit, offset).
      request: FastAPI Request context (used to get the store).
      identity: Authenticated caller, viewer-role-gated.

    Returns:
      result: MetricRankResponse with rows array (experiment_id, point pairs).

    Raises:
      HTTPException: 400 if the query carries a write value.

    """
    _reject_write(body.query)
    store = get_store(request)
    principal = await request_principal(request, identity)
    with regex_failures_as_400():
        rows = await store.query_metrics(
            body.experiment_ids
            if body.experiment_ids is not None
            else tuple(_rank_filter(clause) for clause in body.filters or ()),
            masks=body.query.masks,
            sort=body.query.sort,
            limit=body.query.limit,
            offset=body.query.offset or 0,
            principal=principal,
        )
    return MetricRankResponse(
        rows=[MetricRankRow(experiment_id=eid, point=point) for eid, point in rows],
    )


# The store refuses a filter with no SQL form too, as a 409 for its direct callers; a
# rank request naming one is malformed, the 400 ``parse_filter`` gives its refusals.
def _rank_filter(clause: RankFilter) -> Filter:
    """Check one rank clause as the list checks a ``filter`` param, raising 400."""
    filt = parse_filter(clause.model_dump(exclude_none=True), "Experiment")
    if not lowers_into_sql(filt.field, filt.op):
        raise HTTPException(
            status_code=400,
            detail=(
                f"filter {filt.field} {filt.op} has no SQL form; "
                "a metric query cannot select runs by it"
            ),
        )
    return filt


# The read routes share the write route's body model, so without this a ``write``
# sent to a read path would be dropped and the caller would believe it had written.
def _reject_write(query: MetricQueryRequest) -> None:
    """Reject a write value sent to a read route."""
    if query.write is not None:
        raise HTTPException(
            status_code=400,
            detail="a metric read takes no 'to' value; POST it to the write route",
        )
