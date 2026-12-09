"""The logical export reads the whole graph, all of it, and the same way twice.

Against a real PGlite engine rather than the mock connection: what the export
promises is about the catalog, the column types asyncpg hands back, and the
order Postgres returns rows in, none of which a mock can stand in for.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, cast
from uuid import UUID, uuid4

import json

from fastapi import HTTPException
from treekle import from_plain, json_loads

import pytest

from trackinizer.sagent.journal.types import AssistantMessage
from trackinizer.server.access_policy import Principal
from trackinizer.server.api._routes_shared import parse_fields
from trackinizer.server.api.export_routes import export_lines
from trackinizer.server.api.query import _parse_filter_param
from trackinizer.server.audience import SessionReader
from trackinizer.server.store.export import _SCOPE_COLUMNS
from trackinizer.server.store.session_ir import PartFile
from trackinizer.server.web import _row_to_dict
from trackinizer.types.session_records import SessionRecordRow
from trackinizer.types.streams import Stdout
from trackinizer.wire.audience import AUDIENCES
from trackinizer.wire.bodies import SubmitExperiment, SubmitIssue
from trackinizer.wire.filters import Filter
from trackinizer.wire.wire_export import EXPORT_FORMAT, EXPORT_TABLES, EXPORT_VERSION
from trackinizer.wire.wire_metrics import MetricPoint


if TYPE_CHECKING:
    from trackinizer.server.store.core import Store
    from trackinizer.server.store.export import GraphExport


# Reads every session's transcript, as a whole backup is taken.
_ANYONE: Final = SessionReader(audiences=AUDIENCES, every_session=True, oversight=True)
_LEFT_OUT: Final = frozenset(
    {
        "allowlist",
        "api_keys",
        "applied_migrations",
        "code_blobs",
        "code_snapshots",
        "device_logins",
        "gpu_box_credentials",
        "gpu_issuances",
        "gpu_jobs",
        "gpu_owners",
        "host_credentials",
        "host_enrollments",
        "host_jobs",
        "hosts",
        "science_chat_shares",
        "science_chat_tombstones",
        "session_bodies",
        "session_ciphertext",
        "session_liveness",
        "users",
        "variables",
        "visual_report_revisions",
        "visual_reports",
        "visual_canvas_operations",
        "visual_canvases",
    },
)
"""Tables the export omits on purpose; ``wire_export.EXPORT_TABLES`` says why.

``variables`` is also left out: its secret rows name values that live outside
the database, so a restored export could not carry them, and its plain values
are launch configuration, not graph records. ``hosts`` is the same: it names
where campaigns may run, which belongs to the deployment, not the graph.
``host_enrollments`` and ``host_credentials`` hold hashes of the secrets a
host joins with, which is access control, as ``api_keys`` is. So is ``device_logins``,
the short-lived codes a program polls with to be given a key.
"""


async def _seed(store: Store) -> dict[str, UUID]:
    """Write at least one row into every exported table; return the ids."""
    broad = await store.submit_issue(
        SubmitIssue(account="tester@example.com", title="Broad question"),
    )
    narrow = await store.submit_issue(
        SubmitIssue(account="tester@example.com", title="Narrow question"),
    )
    await store.add_edge(
        from_id=narrow,
        to_id=broad,
        edge_kind="narrows",
        actor="tester",
    )
    run = await store.submit_experiment(
        SubmitExperiment(account="tester@example.com", title="Loss sweep"),
    )
    await store.log_metrics(
        run,
        [
            MetricPoint(key="loss", step=1, value=0.5),
            MetricPoint(key="loss", step=0, value=1.5),
        ],
    )
    session = uuid4()
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "agentsession_audience) "
            "VALUES ($1, 'AgentSession', nextval('seq_agentsession'), 'active', "
            "'tester@example.com', 'export test', 'open')",
            session,
        )
    part = await store.upsert_session_manifest(
        session,
        name="session.jsonl",
        metadata={"encoding": "utf-8"},
        ir_id=uuid4(),
        format="claude",
        records=1,
    )
    await store.append_session_records(
        session,
        [
            SessionRecordRow.of(
                session_id=session,
                part=part,
                idx=0,
                record=Stdout(text="hello\n"),
            ),
        ],
    )
    # No route writes a typed command any more; the table's old rows still export.
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_slash_commands (session_id, seq, timestamp, command) "
            "VALUES ($1, 0, $2, 'compact')",
            session,
            datetime(2026, 9, 19, tzinfo=UTC),
        )
    return {"broad": broad, "narrow": narrow, "run": run, "session": session}


def _rows(graph: GraphExport, table: str) -> tuple[dict[str, object], ...]:
    """Return the exported rows of one table."""
    return dict(graph.tables)[table]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_every_table_is_exported_or_deliberately_left_out(store: Store) -> None:
    """A new table fails here until someone decides whether it is exported."""
    async with store.engine.acquire() as conn:
        rows = await conn.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'",
        )
    tables = {cast(str, row["table_name"]) for row in rows}

    assert tables == set(EXPORT_TABLES) | _LEFT_OUT


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_export_carries_every_seeded_row(store: Store) -> None:
    """Rows, edges, audit, metrics and session parts all come out, in order."""
    ids = await _seed(store)

    graph = await store.export_graph(reader=_ANYONE)

    assert [table for table, _ in graph.tables] == list(EXPORT_TABLES)
    inquiry_ids = {row["id"] for row in _rows(graph, "inquiries")}
    assert set(ids.values()) <= inquiry_ids
    assert {
        (row["from_id"], row["edge_kind"], row["to_id"])
        for row in _rows(graph, "edges")
    } >= {(ids["narrow"], "narrows", ids["broad"])}
    # Provenance: every submit wrote a ``change_log`` row, and a change's id is
    # the idempotency key its client sent.
    audited = {row["subject_id"] for row in _rows(graph, "change_log")}
    assert {ids["broad"], ids["narrow"], ids["run"]} <= audited
    assert [row["step"] for row in _rows(graph, "experiment_metrics")] == [0, 1]
    # ``json`` columns arrive decoded, not as the text asyncpg returns for them.
    (manifest,) = _rows(graph, "session_manifests")
    assert manifest["metadata"] == {"encoding": "utf-8"}
    (record,) = _rows(graph, "session_records")
    assert isinstance(record["payload"], dict)
    assert "search" not in record
    (command,) = _rows(graph, "session_slash_commands")
    assert command["command"] == "compact"


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_no_export_and_no_detail_tells_when_a_session_last_took_a_turn(
    store: Store,
) -> None:
    """The time is the transcript's: only the session list, behind its gate, reads it."""
    session = (await _seed(store))["session"]
    said = datetime(2026, 9, 19, 12, tzinfo=UTC)
    await store.append_session_part(
        session,
        file=PartFile(
            name="session.jsonl",
            metadata={"encoding": "utf-8"},
            ir_id=uuid4(),
            format="claude",
            records=2,
        ),
        rows=[
            SessionRecordRow.of(
                session_id=session,
                part=0,
                idx=1,
                record=AssistantMessage(content="Done.", timestamp=said),
            ),
        ],
    )
    async with store.engine.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM inquiries WHERE id = $1", session)
    assert row is not None
    assert row["last_turn_at"] == said

    exported = [
        exported_row
        for graph in (
            await store.export_graph(),
            await store.export_graph(reader=_ANYONE),
        )
        for exported_row in _rows(graph, "inquiries")
    ]
    detail = _row_to_dict(row)

    assert not [each for each in exported if "last_turn_at" in each]
    assert "last_turn_at" not in detail
    assert said.isoformat() not in json.dumps(detail, default=str)


def test_no_read_projects_or_filters_by_when_a_session_last_took_a_turn() -> None:
    with pytest.raises(HTTPException) as projected:
        parse_fields(["last_turn_at"])
    with pytest.raises(HTTPException) as filtered:
        _parse_filter_param(
            json.dumps({"field": "last_turn_at", "op": "is", "value": "2026"}),
            "AgentSession",
        )

    assert (projected.value.status_code, projected.value.detail) == (
        400,
        "unknown field 'last_turn_at'",
    )
    assert (filtered.value.status_code, filtered.value.detail) == (
        400,
        "unknown filter field 'last_turn_at' for AgentSession",
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_export_leaves_out_lock_events_for_every_reader(store: Store) -> None:
    """Lock history is protected: not even an admin's export carries it."""
    ids = await _seed(store)
    async with store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO change_log (id, actor, subject_id, subject_kind, kind) "
            "SELECT gen_random_uuid(), 'admin@example.com', $1, 'Issue', kind "
            "FROM unnest(ARRAY['locked', 'unlocked']) AS kind",
            ids["broad"],
        )

    exported = [
        {row["kind"] for row in _rows(graph, "change_log")}
        for graph in [
            await store.export_graph(reader=_ANYONE),
            await store.export_graph(
                reader=_ANYONE,
                principal=Principal(email="admin@example.com", role="admin"),
            ),
        ]
    ]

    assert all("created" in kinds for kinds in exported)
    assert not any(kinds & {"locked", "unlocked"} for kinds in exported)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_header_names_the_applied_migrations(store: Store) -> None:
    """A reader learns which schema wrote the rows from the first line alone."""
    graph = await store.export_graph(reader=_ANYONE)
    async with store.engine.acquire() as conn:
        applied = await conn.fetch("SELECT name FROM applied_migrations")

    header = json_loads(next(iter(export_lines(graph))), dict[str, object])

    assert header["format"] == EXPORT_FORMAT
    assert header["version"] == EXPORT_VERSION
    migrations = from_plain(header["migrations"], list[object])
    assert migrations[0] == "schema.sql"
    assert sorted(map(str, migrations)) == sorted(
        cast(str, row["name"]) for row in applied
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_every_line_is_json_and_an_unchanged_graph_exports_identically(
    store: Store,
) -> None:
    """Real column types serialize, and two exports of one graph match byte for byte."""
    await _seed(store)

    first = b"".join(export_lines(await store.export_graph(reader=_ANYONE)))
    second = b"".join(export_lines(await store.export_graph(reader=_ANYONE)))

    assert first == second
    lines = first.decode().splitlines()
    assert all(isinstance(json.loads(line), dict) for line in lines)
    assert len(lines) > 1 + len(EXPORT_TABLES)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_rows_written_later_land_at_the_end(store: Store) -> None:
    """A re-export appends new inquiries instead of reshuffling the old ones."""
    await _seed(store)
    before = _rows(await store.export_graph(reader=_ANYONE), "inquiries")

    await store.submit_issue(
        SubmitIssue(account="tester@example.com", title="Asked later"),
    )
    after = _rows(await store.export_graph(reader=_ANYONE), "inquiries")

    assert after[: len(before)] == before
    assert after[-1]["title"] == "Asked later"


async def _seed_partitioned(store: Store) -> dict[str, UUID]:
    """Two orgs plus a device-scoped row, the partition the request describes."""
    ours = await store.submit_issue(
        SubmitIssue(
            account="tester@example.com",
            title="Ours",
            labels=["org:rekursiv"],
        ),
    )
    ours_child = await store.submit_issue(
        SubmitIssue(
            account="tester@example.com",
            title="Ours, narrower",
            labels=["org:rekursiv"],
        ),
    )
    theirs = await store.submit_issue(
        SubmitIssue(account="tester@example.com", title="Theirs", labels=["org:other"]),
    )
    device = await store.submit_issue(
        SubmitIssue(
            account="tester@example.com",
            title="Ours, device scoped",
            labels=["org:rekursiv", "host:laptop-1"],
        ),
    )
    for child in (ours_child, device):
        await store.add_edge(
            from_id=child,
            to_id=ours,
            edge_kind="narrows",
            actor="tester",
        )
    return {"ours": ours, "ours_child": ours_child, "theirs": theirs, "device": device}


def test_every_exported_table_says_how_a_selector_reaches_it() -> None:
    """A new exported table fails here until it declares its scope column."""
    assert set(_SCOPE_COLUMNS) == set(EXPORT_TABLES)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_selector_exports_only_the_inquiries_it_matches(store: Store) -> None:
    """The subgraph holds the selected rows and nothing from the other org."""
    ids = await _seed_partitioned(store)

    graph = await store.export_graph(
        reader=_ANYONE,
        selector=(Filter(field="labels", op="is", value="org:rekursiv"),),
    )

    assert {row["id"] for row in _rows(graph, "inquiries")} == {
        ids["ours"],
        ids["ours_child"],
        ids["device"],
    }


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_clauses_and_together_the_way_the_request_spells_it(store: Store) -> None:
    """``org:rekursiv AND NOT host:*`` is two clauses, and drops the device row."""
    ids = await _seed_partitioned(store)

    graph = await store.export_graph(
        reader=_ANYONE,
        selector=(
            Filter(field="labels", op="is", value="org:rekursiv"),
            Filter(field="labels", op="nre", value="^host:"),
        ),
    )

    assert {row["id"] for row in _rows(graph, "inquiries")} == {
        ids["ours"],
        ids["ours_child"],
    }


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_an_edge_rides_along_only_when_both_ends_do(store: Store) -> None:
    """A subgraph never carries an edge naming a row the reader will not receive."""
    ids = await _seed_partitioned(store)

    graph = await store.export_graph(
        reader=_ANYONE,
        selector=(
            Filter(field="labels", op="is", value="org:rekursiv"),
            Filter(field="labels", op="nre", value="^host:"),
        ),
    )

    exported = {row["id"] for row in _rows(graph, "inquiries")}
    edges = {(row["from_id"], row["to_id"]) for row in _rows(graph, "edges")}
    assert (ids["ours_child"], ids["ours"]) in edges
    # The device row's edge points at a selected parent, but the device end was
    # excluded, so the edge goes with it.
    assert (ids["device"], ids["ours"]) not in edges
    assert all({source, target} <= exported for source, target in edges)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_selector_reaches_the_tables_hanging_off_the_inquiries(
    store: Store,
) -> None:
    """Audit and the per-kind detail tables are scoped too, not exported whole."""
    await _seed(store)
    ids = await _seed_partitioned(store)

    graph = await store.export_graph(
        reader=_ANYONE,
        selector=(Filter(field="labels", op="is", value="org:rekursiv"),),
    )

    selected = {ids["ours"], ids["ours_child"], ids["device"]}
    assert {row["subject_id"] for row in _rows(graph, "change_log")} <= selected
    # ``_seed`` wrote metrics and session rows under unlabelled inquiries, so
    # every one of them is out of scope here.
    assert _rows(graph, "experiment_metrics") == ()
    assert _rows(graph, "session_manifests") == ()
    assert _rows(graph, "session_records") == ()
    assert _rows(graph, "session_slash_commands") == ()


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_header_says_which_subgraph_this_is(store: Store) -> None:
    """A reader can tell a selector's slice from a backup, and read the selector."""
    await _seed_partitioned(store)
    selector = (Filter(field="labels", op="is", value="org:rekursiv"),)

    scoped = await store.export_graph(reader=_ANYONE, selector=selector)
    whole = await store.export_graph(reader=_ANYONE)

    header = json_loads(next(iter(export_lines(scoped))), dict[str, object])
    assert header["selector"] == [
        {"field": "labels", "op": "is", "value": "org:rekursiv"},
    ]
    # Absent, not empty: a whole-graph export is byte-identical to the ones
    # written before selectors existed.
    assert "selector" not in json_loads(
        next(iter(export_lines(whole))),
        dict[str, object],
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_an_empty_selector_is_the_whole_graph(store: Store) -> None:
    """The unfiltered export is untouched, byte for byte, by this feature."""
    await _seed_partitioned(store)

    explicit = b"".join(
        export_lines(await store.export_graph(reader=_ANYONE, selector=())),
    )
    default = b"".join(export_lines(await store.export_graph(reader=_ANYONE)))

    assert explicit == default


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_selector_matching_nothing_exports_a_header_and_no_rows(
    store: Store,
) -> None:
    """An empty subgraph is a valid export, not an error and not everything."""
    await _seed_partitioned(store)

    graph = await store.export_graph(
        reader=_ANYONE,
        selector=(Filter(field="labels", op="is", value="org:nobody"),),
    )

    assert all(rows == () for _, rows in graph.tables)
    assert len(b"".join(export_lines(graph)).decode().splitlines()) == 1


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
