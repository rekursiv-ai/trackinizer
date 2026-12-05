"""Experiment-metric routes, end to end over PGlite.

Each test replays a request a reviewer sent to the live app, so the assertion
is the HTTP status a client sees -- the store's error mapping, the app's
exception handlers, and the response serializer all in the path.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Final, cast
from unittest.mock import AsyncMock

import json
import uuid

from fastapi import FastAPI, HTTPException
from starlette.requests import Request
from treekle import from_plain, json_loads

import pytest

from trackinizer.conftest import RecordingPolicy, executed_sql, make_store
from trackinizer.server.access_policy import AccessDeniedError, Principal, Resource
from trackinizer.server.api import metrics_routes
from trackinizer.server.api.conftest import make_test_identity
from trackinizer.server.notify import tx
from trackinizer.wire.bodies import SubmitExperiment, SubmitIssue
from trackinizer.wire.routes import MAX_LIST_LIMIT
from trackinizer.wire.wire_metrics import (
    LogMetricsRequest,
    MetricPoint,
    experiment_metrics_path,
)
from trackinizer.wire.wire_metrics_query import (
    METRIC_RANK_PATH,
    MetricMaskClause,
    MetricQueryRequest,
    MetricRankRequest,
    RankFilter,
    experiment_metric_query_path,
    experiment_metric_write_path,
)


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import httpx2

    from trackinizer.conftest import FakeEngine
    from trackinizer.lib.postgres import DatabaseEngine
    from trackinizer.server.store.core import Store


_BIGINT_OVERFLOW = str(2**63)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_masked_write_cannot_store_a_key_reads_reject(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """A tab key the read would refuse is refused at the write instead."""
    client, store = pglite_route_client
    eid = await _experiment(store, [])
    written = await client.post(
        experiment_metric_write_path(eid),
        json={"masks": _cell("\t", "0"), "write": 1.0},
    )
    assert written.status_code == 409
    assert (await client.get(experiment_metrics_path(eid))).status_code == 200


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_nul_key_is_a_client_error_on_every_path(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """Postgres ``text`` cannot hold NUL; no path may hand it one."""
    client, store = pglite_route_client
    eid = await _experiment(store, [])
    logged = await client.post(
        experiment_metrics_path(eid),
        json={"points": [{"key": "lo\u0000ss", "step": 0, "value": 1.0}]},
    )
    written = await client.post(
        experiment_metric_write_path(eid),
        json={"masks": _cell("lo\u0000ss", "0"), "write": 1.0},
    )
    queried = await client.post(
        experiment_metric_query_path(eid),
        json={"masks": [{"axis": "key", "op": "is", "value": "lo\u0000ss"}]},
    )
    assert (logged.status_code, written.status_code, queried.status_code) == (
        422,
        409,
        409,
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_step_operand_outside_bigint_is_a_client_error(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """An operand the ``bigint`` cast would overflow never reaches SQL."""
    client, store = pglite_route_client
    eid = await _experiment(store, [MetricPoint(key="loss", step=0, value=0.5)])
    step_mask = {"axis": "step", "op": "gt", "value": _BIGINT_OVERFLOW}
    queried = await client.post(
        experiment_metric_query_path(eid),
        json={"masks": [step_mask]},
    )
    written = await client.post(
        experiment_metric_write_path(eid),
        json={"masks": _cell("loss", _BIGINT_OVERFLOW), "write": 1.0},
    )
    negative = await client.post(
        experiment_metric_write_path(eid),
        json={"masks": [{"axis": "step", "op": "is", "value": "-1"}], "write": 1.0},
    )
    assert (queried.status_code, written.status_code, negative.status_code) == (
        409,
        409,
        409,
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_nan_operand_is_refused_not_ordered_above_every_number(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """Postgres sorts NaN above every float, so ``value lt NaN`` matched all."""
    client, store = pglite_route_client
    eid = await _experiment(
        store,
        [
            MetricPoint(key="loss", step=0, value=0.2),
            MetricPoint(key="loss", step=1, value=0.3),
        ],
    )
    written = await client.post(
        experiment_metric_write_path(eid),
        json={
            "masks": [
                {"axis": "step", "op": "ge", "value": "0"},
                {"axis": "value", "op": "lt", "value": "NaN"},
            ],
            "write": 9.0,
        },
    )
    assert written.status_code == 409
    assert [p.value for p in await store.read_metrics(eid)] == [0.2, 0.3]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_each_route_refuses_the_other_operations_controls(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """A write takes no ``sort``/``limit``; a read or rank takes no ``write``."""
    client, store = pglite_route_client
    eid = await _experiment(
        store,
        [MetricPoint(key="loss", step=step, value=0.5) for step in range(3)],
    )
    every_step = [{"axis": "step", "op": "ge", "value": "0"}]
    written = await client.post(
        experiment_metric_write_path(eid),
        json={"masks": every_step, "write": 9.0, "limit": 1},
    )
    queried = await client.post(
        experiment_metric_query_path(eid),
        json={"masks": every_step, "write": 9.0},
    )
    ranked = await client.post(
        METRIC_RANK_PATH,
        json={"experiment_ids": [str(eid)], "query": {"write": 9.0}},
    )
    assert (written.status_code, queried.status_code, ranked.status_code) == (
        422,
        400,
        400,
    )
    assert [p.value for p in await store.read_metrics(eid)] == [0.5, 0.5, 0.5]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_query_takes_one_reduction_with_no_operand(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """``[max, min]`` and ``[min, max]`` returned different cells; both refuse."""
    client, store = pglite_route_client
    eid = await _experiment(
        store,
        [
            MetricPoint(key="loss", step=1, value=10.0),
            MetricPoint(key="loss", step=2, value=20.0),
        ],
    )
    path = experiment_metric_query_path(eid)
    statuses = [
        (await client.post(path, json={"masks": masks})).status_code
        for masks in (
            [_reduce("max"), _reduce("min")],
            [_reduce("min"), _reduce("max")],
            [{"axis": "step", "op": "max", "value": "1"}],
        )
    ]
    assert statuses == [409, 409, 409]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_rank_returns_every_cell_up_to_the_cap_and_refuses_more(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """An omitted ``limit`` is the cap, not a silent page of 50."""
    client, store = pglite_route_client
    eid = await _experiment(
        store,
        [MetricPoint(key="loss", step=step, value=0.5) for step in range(60)],
    )
    ranked = await client.post(
        METRIC_RANK_PATH,
        json={"experiment_ids": [str(eid)], "query": {"sort": "desc"}},
    )
    over_limit = await client.post(
        METRIC_RANK_PATH,
        json={"experiment_ids": [str(eid)], "query": {"limit": MAX_LIST_LIMIT + 1}},
    )
    over_ids = await client.post(
        METRIC_RANK_PATH,
        json={
            "experiment_ids": [str(uuid.uuid4()) for _ in range(MAX_LIST_LIMIT + 1)],
            "query": {},
        },
    )
    assert ranked.status_code == 200
    rows = from_plain(
        json_loads(ranked.content, dict[str, object])["rows"],
        list[object],
    )
    assert len(rows) == 60
    assert (over_limit.status_code, over_ids.status_code) == (422, 422)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_rank_selects_runs_by_filter_and_pages_past_the_cap(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """A filter picks the runs, so a caller needs no list of ids, capped at 1,000.

    Only Experiments match: an Issue carrying the label is not a run.
    """
    client, store = pglite_route_client
    label = f"board:{uuid.uuid4().hex[:8]}"
    runs = [
        await _experiment(
            store,
            [MetricPoint(key="score", step=0, value=float(index))],
            labels=[label],
        )
        for index in range(5)
    ]
    await _experiment(store, [MetricPoint(key="score", step=0, value=99.0)])
    issue = await store.submit_issue(
        SubmitIssue(account="tester@example.com", title="not a run", labels=[label]),
    )
    # The API refuses metrics on an Issue; a row written around it must still not rank.
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO experiment_metrics (experiment_id, key, step, value) "
            "VALUES ($1, 'score', 0, 50.0)",
            issue,
        )
    runs_with_label = [{"field": "labels", "op": "is", "value": label}]
    pages = [
        await _rank_rows(
            client,
            {
                "filters": runs_with_label,
                "query": {"sort": "desc", "limit": 2, "offset": offset},
            },
        )
        for offset in (0, 2, 4, 6)
    ]
    assert [[value for _, value in page] for page in pages] == [
        [4.0, 3.0],
        [2.0, 1.0],
        [0.0],
        [],
    ]
    assert {run for page in pages for run, _ in page} == {str(run) for run in runs}


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_rank_filter_selects_the_runs_the_list_filter_selects(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """The two routes lower a filter through one table, so they pick the same runs."""
    client, store = pglite_route_client
    tag = uuid.uuid4().hex[:8]
    for index, (title, labels) in enumerate(
        [
            (f"alpha {tag}", [tag, "a"]),
            (f"beta {tag}", [tag]),
            (f"gamma {tag}", [tag, "a"]),
            (f"other {tag}", None),
        ],
    ):
        await _experiment(
            store,
            [MetricPoint(key="score", step=0, value=float(index))],
            labels=labels,
            title=title,
        )
    by_tag = {"field": "labels", "op": "is", "value": tag}
    for clauses in (
        [by_tag],
        [by_tag, {"field": "labels", "op": "ne", "value": "a"}],
        [{"field": "title", "op": "re", "value": f"^(alpha|other) {tag}$"}],
        [
            {"field": "title", "op": "re", "value": tag},
            {"field": "labels", "op": "isnull"},
        ],
    ):
        listed = await client.get(
            "/api/inquiries",
            params=[
                ("kind", "Experiment"),
                ("fields", "id"),
                *(("filter", json.dumps(clause)) for clause in clauses),
            ],
        )
        assert listed.status_code == 200, listed.text
        ranked = await _rank_rows(client, {"filters": clauses, "query": {}})
        assert ranked, clauses
        assert {run for run, _ in ranked} == {
            from_plain(row["id"], str)
            for row in from_plain(listed.json(), list[dict[str, object]])
        }, clauses


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_rank_takes_ids_or_filters_and_refuses_filters_sql_cannot_run(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """Exactly one of the two selections, each filter checked as a list filter is."""
    client, store = pglite_route_client
    eid = await _experiment(store, [MetricPoint(key="score", step=0, value=1.0)])
    label = [{"field": "labels", "op": "is", "value": "x"}]
    bodies: tuple[dict[str, object], ...] = (
        {"query": {}},
        {"experiment_ids": [str(eid)], "filters": label, "query": {}},
        {"filters": [{"field": "bogus", "op": "is", "value": "x"}], "query": {}},
        {"filters": [{"field": "judgement", "op": "is", "value": "x"}], "query": {}},
        {"filters": [{"field": "title", "op": "re", "value": "["}], "query": {}},
        {"experiment_ids": [str(eid)], "query": {"offset": -1}},
    )
    statuses = [
        (await client.post(METRIC_RANK_PATH, json=body)).status_code for body in bodies
    ]
    assert statuses == [422, 422, 400, 400, 400, 422]
    # ``offset`` is a read control, refused beside a write like ``sort``/``limit``.
    written = await client.post(
        experiment_metric_write_path(eid),
        json={"masks": _cell("score", "0"), "write": 2.0, "offset": 1},
    )
    assert written.status_code == 422


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_rank_filter_regex_postgres_rejects_is_a_400_as_on_the_list(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """``[a-b-c]`` compiles in Python and fails in Postgres, a caller error either way."""
    client, store = pglite_route_client
    await _experiment(store, [MetricPoint(key="score", step=0, value=1.0)])
    clause = {"field": "title", "op": "re", "value": "[a-b-c]"}
    listed = await client.get(
        "/api/inquiries",
        params=[("kind", "Experiment"), ("filter", json.dumps(clause))],
    )
    ranked = await client.post(
        METRIC_RANK_PATH,
        json={"filters": [clause], "query": {}},
    )
    assert (listed.status_code, ranked.status_code) == (400, 400), ranked.text


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_query_pages_by_offset(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """``offset`` skips selected cells on the one-experiment query, as on rank."""
    client, store = pglite_route_client
    eid = await _experiment(
        store,
        [MetricPoint(key="loss", step=step, value=float(step)) for step in range(3)],
    )
    queried = await client.post(
        experiment_metric_query_path(eid),
        json={"masks": [], "sort": "asc", "limit": 1, "offset": 1},
    )
    assert queried.status_code == 200, queried.text
    points = from_plain(
        json_loads(queried.content, dict[str, object])["points"],
        list[dict[str, object]],
    )
    assert [point["value"] for point in points] == [1.0]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_rank_filter_with_no_sql_form_is_a_bad_request(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """``config is x`` names a real column but cannot select runs: 400, not 409."""
    client, store = pglite_route_client
    await _experiment(store, [MetricPoint(key="score", step=0, value=1.0)])
    ranked = await client.post(
        METRIC_RANK_PATH,
        json={"filters": [{"field": "config", "op": "is", "value": "x"}], "query": {}},
    )
    assert ranked.status_code == 400, ranked.text
    assert "has no SQL form" in ranked.text


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_rank_filter_missing_its_value_is_refused_as_on_the_list(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """``title is`` with no value matched every empty title on rank; the list 400s."""
    client, store = pglite_route_client
    await _experiment(store, [MetricPoint(key="score", step=0, value=1.0)])
    clause = {"field": "title", "op": "is"}
    listed = await client.get(
        "/api/inquiries",
        params=[("kind", "Experiment"), ("filter", json.dumps(clause))],
    )
    ranked = await client.post(
        METRIC_RANK_PATH,
        json={"filters": [clause], "query": {}},
    )
    assert (listed.status_code, ranked.status_code) == (400, 400), ranked.text


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_read_refuses_ids_that_are_not_experiments(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    """A missing id is 404 and a non-Experiment 409, not an empty 200."""
    client, store = pglite_route_client
    issue_id = await store.submit_issue(
        SubmitIssue(account="tester@example.com", title="not a run"),
    )
    missing = await client.get(experiment_metrics_path(uuid.uuid4()))
    not_run = await client.get(experiment_metrics_path(issue_id))
    assert (missing.status_code, not_run.status_code) == (404, 409)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_logged_points_read_back_and_a_retry_logs_none(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    client, store = pglite_route_client
    eid = await _experiment(store, [])
    points = [
        {"key": "loss", "step": 0, "value": 1.0},
        {"key": "acc", "step": 0, "value": 0.5},
    ]
    path = experiment_metrics_path(eid)

    first = await client.post(path, json={"points": points})
    again = await client.post(path, json={"points": points})
    read = await client.get(path, params={"key": "loss"})

    assert first.status_code == 200, first.text
    assert json_loads(first.content, dict[str, int]) == {"logged": 2, "skipped": 0}
    assert json_loads(again.content, dict[str, int])["logged"] == 0
    assert [
        (p["key"], p["value"])
        for p in from_plain(
            json_loads(read.content, dict[str, object])["points"],
            list[dict[str, object]],
        )
    ] == [("loss", 1.0)]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_read_page_out_of_bounds_is_a_bad_request(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    client, store = pglite_route_client
    path = experiment_metrics_path(await _experiment(store, []))

    statuses = [
        (await client.get(path, params=params)).status_code
        for params in ({"limit": 0}, {"limit": MAX_LIST_LIMIT + 1}, {"offset": -1})
    ]

    assert statuses == [400, 400, 400]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_masked_write_assigns_every_selected_cell_and_needs_a_value(
    pglite_route_client: tuple[httpx2.AsyncClient, Store],
) -> None:
    client, store = pglite_route_client
    eid = await _experiment(
        store,
        [MetricPoint(key="loss", step=step, value=0.5) for step in range(3)],
    )
    path = experiment_metric_write_path(eid)
    masks = [
        {"axis": "key", "op": "is", "value": "loss"},
        {"axis": "step", "op": "ge", "value": "1"},
    ]

    valueless = await client.post(path, json={"masks": masks})
    written = await client.post(path, json={"masks": masks, "write": 9.0})

    assert valueless.status_code == 400
    assert from_plain(valueless.json(), dict[str, str])["detail"] == (
        "write requires a 'to' value"
    )
    assert written.status_code == 200, written.text
    assert json_loads(written.content, dict[str, int]) == {"written": 2}
    assert [p.value for p in await store.read_metrics(eid)] == [0.5, 9.0, 9.0]


async def _experiment(
    store: Store,
    points: list[MetricPoint],
    *,
    labels: list[str] | None = None,
    title: str = "run",
) -> uuid.UUID:
    """Create an Experiment with ``labels`` and log ``points`` against it."""
    eid = await store.submit_experiment(
        SubmitExperiment(account="tester@example.com", title=title, labels=labels),
    )
    if points:
        await store.log_metrics(eid, points)
    return eid


async def _rank_rows(
    client: httpx2.AsyncClient,
    body: dict[str, object],
) -> list[tuple[str, float]]:
    """POST a rank request and return each row's run and value."""
    response = await client.post(METRIC_RANK_PATH, json=body)
    assert response.status_code == 200, response.text
    rows = from_plain(
        json_loads(response.content, dict[str, object])["rows"],
        list[dict[str, object]],
    )
    return [
        (
            from_plain(row["experiment_id"], str),
            from_plain(from_plain(row["point"], dict[str, object])["value"], float),
        )
        for row in rows
    ]


def _cell(key: str, step: str) -> list[dict[str, str]]:
    """Return the masks pinning one ``(key, step)`` cell."""
    return [
        {"axis": "key", "op": "is", "value": key},
        {"axis": "step", "op": "is", "value": step},
    ]


def _reduce(op: str) -> dict[str, str]:
    """Return a step-axis reduction clause."""
    return {"axis": "step", "op": op}


@pytest.mark.asyncio
async def test_metric_log_and_read_forward_counts_points_and_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, store, principal = _unit_metrics_request()
    identity = make_test_identity()
    experiment = uuid.UUID(int=1)
    point = MetricPoint(key="score", step=2, value=0.5)
    log = AsyncMock(side_effect=partial(_written, store.engine, (1, 2)))
    read = AsyncMock(return_value=[point])
    monkeypatch.setattr(store, "log_metrics", log)
    monkeypatch.setattr(store, "read_metrics", read)

    logged = await metrics_routes.log_metrics_route(
        experiment,
        LogMetricsRequest(points=[point]),
        request,
        identity,
    )
    result = await metrics_routes.read_metrics_route(
        experiment,
        request,
        identity=identity,
        key="score",
        limit=2,
        offset=3,
    )

    assert (logged.logged, logged.skipped) == (1, 2)
    assert result.points == [point]
    log.assert_awaited_once_with(experiment, [point], principal=principal)
    read.assert_awaited_once_with(
        experiment,
        key="score",
        limit=2,
        offset=3,
        principal=principal,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "offset", "detail"),
    [
        (0, 0, "limit must be"),
        (MAX_LIST_LIMIT + 1, 0, "limit must be"),
        (1, -1, "offset must be >= 0"),
    ],
)
async def test_metric_read_refuses_bad_pages_before_store_access(
    limit: int,
    offset: int,
    detail: str,
) -> None:
    request = Request({"type": "http", "app": FastAPI()})
    with pytest.raises(HTTPException) as refused:
        await metrics_routes.read_metrics_route(
            uuid.UUID(int=1),
            request,
            identity=make_test_identity(),
            limit=limit,
            offset=offset,
        )
    assert refused.value.status_code == 400
    assert detail in refused.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [None, 2])
async def test_metric_mask_query_and_write_preserve_selection_and_zero_value(
    monkeypatch: pytest.MonkeyPatch,
    offset: int | None,
) -> None:
    request, store, principal = _unit_metrics_request()
    experiment = uuid.UUID(int=1)
    identity = make_test_identity()
    point = MetricPoint(key="score", step=0, value=0.0)
    masks = [MetricMaskClause(axis="key", op="is", value="score")]
    query = MetricQueryRequest(masks=masks, sort="desc", limit=2, offset=offset)
    write = MetricQueryRequest(masks=masks, write=0.0)
    query_store = AsyncMock(return_value=[(experiment, point)])
    write_store = AsyncMock(side_effect=partial(_written, store.engine, 2))
    monkeypatch.setattr(store, "query_metrics", query_store)
    monkeypatch.setattr(store, "write_metrics_masked", write_store)

    read = await metrics_routes.query_metrics_route(
        experiment,
        query,
        request,
        identity,
    )
    written = await metrics_routes.write_metrics_route(
        experiment,
        write,
        request,
        identity,
    )

    assert read.points == [point]
    assert written.written == 2
    query_store.assert_awaited_once_with(
        [experiment],
        masks=masks,
        sort="desc",
        limit=2,
        offset=offset or 0,
        principal=principal,
    )
    write_store.assert_awaited_once_with(
        experiment,
        masks=masks,
        value=0.0,
        principal=principal,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deny", [False, True], ids=["allowed", "refused"])
@pytest.mark.parametrize("route", ["log", "write"])
async def test_each_metric_write_asks_the_policy_about_its_experiment_inside_it(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    deny: bool,
) -> None:
    """First in the write's transaction, so a refusal writes nothing."""
    request, store, principal = _unit_metrics_request()
    engine = cast("FakeEngine", store.engine)
    policy = RecordingPolicy(deny_writes=deny)
    store.access_policy = policy
    engine.conn.fetchval.return_value = _HOLDER
    method, result, call = _METRIC_WRITES[route]
    written = AsyncMock(side_effect=partial(_written, store.engine, result))
    monkeypatch.setattr(metrics_routes, "require_readable", AsyncMock())
    monkeypatch.setattr(store, method, written)
    experiment = uuid.UUID(int=1)

    if deny:
        with pytest.raises(AccessDeniedError):
            await call(request, experiment)
    else:
        await call(request, experiment)

    engine.conn.fetchval.assert_awaited_once_with(
        "SELECT account FROM inquiries WHERE id = $1",
        experiment,
    )
    assert policy.of("check") == [
        (
            principal,
            Resource(kind="inquiry", id=str(experiment), account=_HOLDER),
            "write",
        ),
    ]
    assert policy.sent == [["BEGIN"]]
    assert executed_sql(engine.conn) == (
        ["BEGIN", "ROLLBACK"] if deny else ["BEGIN", "UPDATE written", "COMMIT"]
    )


@pytest.mark.asyncio
async def test_metric_routes_reject_misplaced_write_controls_before_store_access() -> (
    None
):
    request = Request({"type": "http", "app": FastAPI()})
    identity = make_test_identity()
    experiment = uuid.UUID(int=1)
    write = MetricQueryRequest(write=0.0)
    with pytest.raises(HTTPException, match="takes no 'to' value") as refused:
        await metrics_routes.query_metrics_route(experiment, write, request, identity)
    assert refused.value.status_code == 400
    with pytest.raises(HTTPException, match="requires a 'to' value") as refused:
        await metrics_routes.write_metrics_route(
            experiment,
            MetricQueryRequest(),
            request,
            identity,
        )
    assert refused.value.status_code == 400
    with pytest.raises(HTTPException, match="takes no 'to' value") as refused:
        await metrics_routes.rank_metrics_route(
            MetricRankRequest(experiment_ids=[experiment], query=write),
            request,
            identity,
        )
    assert refused.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("by_filter", [False, True])
async def test_metric_rank_preserves_ids_or_validated_filters_and_tags_points(
    monkeypatch: pytest.MonkeyPatch,
    by_filter: bool,
) -> None:
    request, store, principal = _unit_metrics_request()
    experiment = uuid.UUID(int=1)
    point = MetricPoint(key="score", step=0, value=0.5)
    clause = RankFilter(field="title", op="is", value="run")
    query = MetricQueryRequest(sort="asc", limit=2, offset=1)
    body = MetricRankRequest(
        experiment_ids=None if by_filter else [experiment],
        filters=[clause] if by_filter else None,
        query=query,
    )
    read = AsyncMock(return_value=[(experiment, point)])
    monkeypatch.setattr(store, "query_metrics", read)

    ranked = await metrics_routes.rank_metrics_route(
        body,
        request,
        make_test_identity(),
    )

    assert [(row.experiment_id, row.point) for row in ranked.rows] == [
        (experiment, point),
    ]
    selection = (metrics_routes._rank_filter(clause),) if by_filter else [experiment]
    read.assert_awaited_once_with(
        selection,
        masks=[],
        sort="asc",
        limit=2,
        offset=1,
        principal=principal,
    )


def test_metric_rank_refuses_filters_without_a_sql_form() -> None:
    with pytest.raises(HTTPException) as refused:
        metrics_routes._rank_filter(RankFilter(field="config", op="is", value="x"))
    assert refused.value.status_code == 400
    assert refused.value.detail == (
        "filter experiment_config is has no SQL form; "
        "a metric query cannot select runs by it"
    )


def _unit_metrics_request() -> tuple[Request, Store, Principal]:
    store, _engine = make_store()
    app = FastAPI()
    app.state.store = store
    request = Request({"type": "http", "app": app})
    principal = Principal(email="reader@example.com", role="writer")
    request.state.access_principal = principal
    return request, store, principal


async def _written(
    engine: DatabaseEngine,
    result: object,
    *args: object,
    **kwargs: object,
) -> object:
    """Answer ``result`` from a transaction, as the store write it stands for does."""
    del args, kwargs
    async with engine.acquire() as conn, tx(conn):
        await conn.execute("UPDATE written")
        return result


async def _log(request: Request, experiment: uuid.UUID) -> object:
    return await metrics_routes.log_metrics_route(
        experiment,
        LogMetricsRequest(points=[MetricPoint(key="loss", step=0, value=1.0)]),
        request,
        make_test_identity(),
    )


async def _write(request: Request, experiment: uuid.UUID) -> object:
    masks = [MetricMaskClause(axis="key", op="is", value="loss")]
    return await metrics_routes.write_metrics_route(
        experiment,
        MetricQueryRequest(masks=masks, write=0.5),
        request,
        make_test_identity(),
    )


_HOLDER: Final = "ada@example.com"
"""Who holds the experiment the policy is asked about; not the caller."""

_METRIC_WRITES: Final[
    dict[str, tuple[str, object, Callable[[Request, uuid.UUID], Awaitable[object]]]]
] = {"log": ("log_metrics", (1, 0), _log), "write": ("write_metrics_masked", 1, _write)}
"""Each metric write route: the store write it makes, its answer, and its call."""


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
