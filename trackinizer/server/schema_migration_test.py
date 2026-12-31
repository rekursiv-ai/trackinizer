"""Schema invariants against a real Postgres database.

Three properties, each needing a live server. The derived
``NON_NULLABLE_COLUMNS`` set matches what Postgres enforces; a CHECK rejects
an out-of-vocabulary value; and a database migrated by the numbered files ends
up with the same session-IR shape a fresh one gets from the baseline.

That last is the parity gate. A fresh install runs ``schema.sql`` and records
every numbered migration applied WITHOUT executing it, while an existing
database records the baseline unrun and executes only the numbered files --
so the two files are read by disjoint populations and can drift with nothing
noticing until a query hits the column one of them lacks.

Each migration test is a unit test of its steps: it starts from the session's build,
takes away what the steps add, runs their files itself, and compares with the build
(whose catalog ``fresh_install`` reads once a session),
all inside a transaction rolled back after it (``integ_rollback_conn``,
``pglite_rollback_conn``), so the next test meets the build untouched. A CHECK test
writes to the build itself (``integ_store``, ``pglite_db``). All skip cleanly when the
Postgres toolchain is absent.

Where a test once let a booting store apply its migrations, two of its claims moved
to units of the runner in ``store/core_test.py``. That a boot applies an unrecorded
migration and records it once (042's ``ledger == 1``, and the boot that applied 041,
042, 046 to 051 and 059, and migrated again after the rollback) is
``test_bootstrap_skips_baseline_for_existing_db``. 047 and 059 also delete the
embedding of each row they re-title; here each is shown to take it away.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Protocol, cast, get_args

import uuid

from treekle import from_plain

import asyncpg
import pytest
import pytest_asyncio

from trackinizer.addons.embedding.fakes import HashEmbedder
from trackinizer.conftest import restore, savepoint
from trackinizer.server.notify import tx
from trackinizer.server.preferences import stored_preferences
from trackinizer.server.primitives import insert_inquiry
from trackinizer.server.schema_gen import substitute_schema_placeholders
from trackinizer.server.sql import load_sql, schema_migrations
from trackinizer.server.values import vec_to_text, vetted_sql
from trackinizer.types.change_log import Change
from trackinizer.wire.filters import NON_NULLABLE_COLUMNS


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from trackinizer.lib.postgres import Conn, PGliteEngine
    from trackinizer.server.store.core import Store


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_non_nullable_columns_match_rendered_schema(integ_store: Store) -> None:
    """``NON_NULLABLE_COLUMNS`` equals the actual NOT-NULL ``inquiries`` columns.

    The unit drift guard recomputes the set with the production rule, so it
    only catches a hardcoded edit -- not a column made NOT NULL in
    ``schema.sql`` without a matching ``required`` / ``flatten`` spec. This
    bootstraps the real schema and compares against ``information_schema`` so
    the derivation can't silently diverge from what Postgres actually
    enforces.
    """
    async with integ_store.engine.acquire() as conn:
        schema_not_null = {
            r["column_name"]
            for r in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'inquiries' "
                "AND is_nullable = 'NO'",
            )
        }
    assert set(NON_NULLABLE_COLUMNS) == schema_not_null


_SESSION_IR_TABLES = (
    "session_records",
    "session_manifests",
    "session_ciphertext",
    "session_slash_commands",
)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_019_matches_the_baseline_shape(
    integ_rollback_conn: Conn,
) -> None:
    """The migrated session-IR tables equal the ones a fresh install gets.

    Bootstrap builds the baseline shape. This drops the four tables (as a
    pre-019 database has them), replays ``schema.019.sql`` and the columns 051 and
    063 add after it, and compares every column against what the baseline
    produced -- the check neither file can make about itself, since each is read by
    a different population.
    """
    conn = integ_rollback_conn
    columns = (
        "SELECT table_name, column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = ANY($1) ORDER BY table_name, ordinal_position"
    )
    baseline = [dict(r) for r in await conn.fetch(columns, _SESSION_IR_TABLES)]
    assert baseline, "the baseline created no session IR tables"

    for table in _SESSION_IR_TABLES:
        await conn.execute(f"DROP TABLE {table}")
    await conn.execute(load_sql("schema.019"))
    await conn.execute(load_sql("schema.051"))
    await conn.execute(load_sql("schema.063"))
    migrated = [dict(r) for r in await conn.fetch(columns, _SESSION_IR_TABLES)]

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_session_ir_migrations_match_the_baseline_indexes(
    integ_rollback_conn: Conn,
) -> None:
    """Indexes match too, not just columns.

    Column parity is not shape parity. An index declared in one file and not
    the other leaves the two populations with the same rows and different
    performance -- and nothing fails, because every query still returns the
    right answer. That is the failure this catches: silent, and visible only
    as latency on whichever population got the thinner schema.
    """
    conn = integ_rollback_conn
    indexes = (
        "SELECT tablename, indexdef FROM pg_indexes "
        "WHERE schemaname = 'public' AND tablename = ANY($1) "
        "ORDER BY tablename, indexdef"
    )
    baseline = [dict(r) for r in await conn.fetch(indexes, _SESSION_IR_TABLES)]
    assert baseline, "the baseline created no session IR indexes"

    for table in _SESSION_IR_TABLES:
        await conn.execute(f"DROP TABLE {table}")
    await conn.execute(load_sql("schema.019"))
    await conn.execute(load_sql("schema.029"))
    await conn.execute(load_sql("schema.063"))
    await conn.execute(load_sql("schema.086"))
    migrated = [dict(r) for r in await conn.fetch(indexes, _SESSION_IR_TABLES)]

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_063_matches_the_baseline_shape(
    integ_rollback_conn: Conn,
) -> None:
    """063's change stamp equals the fresh install's.

    Bootstrap builds the baseline. This strips what 063 adds -- the trigger, its
    function, the index and the column, as a pre-063 database lacks them -- replays
    ``schema.063`` and then ``schema.081``, which drops the cursor table 063 also
    builds, and compares columns, indexes and the trigger, which neither file can
    check about the other.
    """
    conn = integ_rollback_conn
    baseline = await _change_stamp_shape(conn)
    assert baseline[2], "the baseline created no change-stamp trigger"
    await conn.execute(
        "DROP TRIGGER session_records_stamp_change ON session_records; "
        "DROP FUNCTION session_records_stamp_change(); "
        "ALTER TABLE session_records DROP COLUMN changed_xid",
    )
    await conn.execute(load_sql("schema.063"))
    await conn.execute(load_sql("schema.081"))
    migrated = await _change_stamp_shape(conn)

    assert migrated == baseline


async def _change_stamp_shape(
    conn: Conn,
) -> tuple[list[dict[str, object]], set[str], set[str]]:
    """Return the columns, indexes and triggers schema.063 shapes."""
    tables = ["session_records", "session_index_cursor"]
    columns = await conn.fetch(
        "SELECT table_name, column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = ANY($1::text[]) ORDER BY table_name, ordinal_position",
        tables,
    )
    indexes = await conn.fetch(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
        "AND tablename = ANY($1::text[])",
        tables,
    )
    triggers = await conn.fetch(
        "SELECT pg_get_triggerdef(oid) AS def FROM pg_trigger "
        "WHERE tgrelid = 'session_records'::regclass AND NOT tgisinternal",
    )
    return (
        [dict(row) for row in columns],
        {str(row["indexdef"]) for row in indexes},
        {str(row["def"]) for row in triggers},
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_records_are_stamped_on_insert_and_on_a_text_change_alone(
    integ_store: Store,
) -> None:
    """Every writer's insert is stamped; only a changed ``text`` restamps.

    The trigger stands in for four writers, so it is checked against raw SQL: an
    insert (as a fork's ``INSERT ... SELECT`` makes), a same-text upsert (a
    compaction replay) and a payload-only update keep the stamp, and a rewrite
    of the text (the body offload, a restart) takes the writer's transaction.
    Each statement commits on its own, so it writes to the build, not to a
    rolled-back transaction whose one id every stamp would share.
    """
    session_id = uuid.uuid4()
    stamp = "SELECT changed_xid::text FROM session_records WHERE session_id = $1"
    async with integ_store.engine.acquire() as conn:
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "agentsession_audience) VALUES ($1, 'AgentSession', "
            "nextval('seq_agentsession'), 'active', 'tester@example.com', 'stamp', "
            "'open')",
            session_id,
        )
        await conn.execute(
            "INSERT INTO session_records (session_id, part, idx, kind, payload, text) "
            "SELECT $1, 0, 0, 'UserMessage', '{}'::json, 'first words'",
            session_id,
        )
        inserted = await conn.fetchval(stamp, session_id)
        await conn.execute(
            "UPDATE session_records SET text = text, payload = '{\"v\": 1}'::json "
            "WHERE session_id = $1",
            session_id,
        )
        kept = await conn.fetchval(stamp, session_id)
        async with tx(conn):
            await conn.execute(
                "UPDATE session_records SET text = 'second words' WHERE session_id = $1",
                session_id,
            )
            writer = await conn.fetchval("SELECT pg_current_xact_id()::text")
            restamped = await conn.fetchval(stamp, session_id)

    assert inserted is not None
    assert kept == inserted
    assert restamped == writer != inserted


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_recent_turn_index_exists_on_a_fresh_install(integ_store: Store) -> None:
    """Fresh bootstrap must include the index the numbered migration installs."""
    async with integ_store.engine.acquire() as conn:
        index = await conn.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "
            "AND tablename = 'session_records' "
            "AND indexname = 'idx_session_records_recent_turns'",
        )
    assert index is not None


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_console_feed_reads_an_index_not_the_whole_table(
    integ_rollback_conn: Conn,
) -> None:
    """The feed's order key is indexed, so polling does not sort the table.

    ``read_feed`` is a keyset scan over ``(created, session_id, part, idx)``
    polled every 1.5s by every open console. The retired
    ``agent_session_events`` carried a dedicated index for exactly this; the
    IR tables that replaced it must too, or the hot path degrades to a
    sequential scan plus a sort that grows with the whole capture corpus --
    millions of rows on a busy server.

    Asserted against the PLANNER rather than by checking an index exists: an
    index the planner declines to use is not a fix.

    75,000 rows because that is where the choice becomes real. Measured on
    this schema: the planner takes a sequential scan at 5,001 and 25,002 rows
    (correctly -- sorting a small table beats walking an index) and switches
    to an index-only scan at 75,003. A fixture below the crossover asserts
    nothing about the schema, only about the fixture's size.
    """
    conn = integ_rollback_conn
    session_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inquiries (id, kind, seq, status, account, title, "
        "agentsession_audience) "
        "VALUES ($1, 'AgentSession', nextval('seq_agentsession'), 'active', "
        "'tester@example.com', 'feed', 'open')",
        session_id,
    )
    await conn.execute(
        "INSERT INTO session_records "
        "(session_id, part, idx, kind, payload, text) "
        "SELECT $1, 0, g, 'UserMessage', '{}'::json, 'x' "
        "FROM generate_series(0, 75000) g",
        session_id,
    )
    await conn.execute("ANALYZE session_records")
    plan_rows = await conn.fetch(
        "EXPLAIN SELECT e.session_id, e.part, e.idx, e.created "
        "FROM session_records e JOIN inquiries i ON i.id = e.session_id "
        "WHERE i.kind = 'AgentSession' "
        "ORDER BY e.created, e.session_id, e.part, e.idx LIMIT 200",
    )
    plan_parts: list[str] = []
    for row in plan_rows:
        value = row["QUERY PLAN"]
        assert isinstance(value, str)
        plan_parts.append(value)
    plan = "\n".join(plan_parts)
    assert "idx_session_records_created_session_part_idx" in plan, (
        f"the console feed scans every record instead of its index:\n{plan}"
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_session_records_context_id_check_rejects_a_forward_reference(
    integ_store: Store,
) -> None:
    """``context_id`` may name its own row but never a later one.

    A context applies to the records that FOLLOW it, so a record naming a
    higher idx would be reading settings that did not exist yet. ``<=`` rather
    than ``<`` because a claude SessionContext is appended at its own index and
    names itself.
    """
    async with integ_store.engine.acquire() as conn:
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "agentsession_audience) "
            "VALUES ($1, 'AgentSession', 2, 'active', 'tester@example.com', 't', 'open')",
            sid,
        )
        insert = (
            "INSERT INTO session_records (session_id, part, idx, kind, "
            "context_id, payload) VALUES ($1, 0, $2, 'SessionContext', $3, '{}')"
        )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError):
            await conn.execute(insert, sid, 4, 5)
        # Naming itself is legal, and is what claude actually writes.
        await conn.execute(insert, sid, 6, 6)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_022_matches_the_baseline_session_bodies(
    integ_rollback_conn: Conn,
) -> None:
    """The ``session_bodies`` table 022 builds equals the fresh-install one.

    This drops it (as a pre-022 database lacks it) and replays the chain an existing
    database runs over the vector table 022 also builds: ``schema.022``, ``schema.023``
    and ``schema.081``, which drops that table again. Columns and indexes compare.
    """
    conn = integ_rollback_conn
    columns = (
        "SELECT table_name, column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'session_bodies' ORDER BY ordinal_position"
    )
    indexes = "SELECT indexdef FROM pg_indexes WHERE tablename = 'session_bodies'"
    base_cols = [dict(r) for r in await conn.fetch(columns)]
    base_idx = {str(r["indexdef"]) for r in await conn.fetch(indexes)}
    assert base_cols, "the baseline did not create session_bodies"

    await conn.execute("DROP TABLE session_bodies")
    for step in ("schema.022", "schema.023", "schema.081"):
        await conn.execute(load_sql(step))

    assert [dict(r) for r in await conn.fetch(columns)] == base_cols
    assert {str(r["indexdef"]) for r in await conn.fetch(indexes)} == base_idx
    assert await conn.fetchval("SELECT to_regclass('session_embeddings')") is None


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_031_matches_the_baseline_metric_checks(
    integ_rollback_conn: Conn,
) -> None:
    """A database migrated by 031 enforces the fresh install's metric-key CHECK.

    Bootstrap builds the baseline shape. This restores the pre-031 ``btrim``
    CHECK, replays ``schema.031`` alone, and compares every
    ``experiment_metrics`` constraint against what the baseline produced.
    """
    conn = integ_rollback_conn
    constraints = (
        "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = 'experiment_metrics'::regclass"
    )
    baseline = {(r["conname"], r["def"]) for r in await conn.fetch(constraints)}
    await conn.execute(
        "ALTER TABLE experiment_metrics "
        "DROP CONSTRAINT experiment_metrics_key_check, "
        "ADD CONSTRAINT experiment_metrics_key_check "
        "CHECK (char_length(key) BETWEEN 1 AND 512 AND btrim(key) <> '')",
    )
    await conn.execute(load_sql("schema.031"))
    migrated = {(r["conname"], r["def"]) for r in await conn.fetch(constraints)}
    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_033_gives_an_old_canvas_chat_once_on_postgres(
    integ_rollback_conn: Conn,
) -> None:
    """The migration's JSON surgery works on Postgres, and is safe to run again."""
    conn = integ_rollback_conn
    user, canvas = uuid.uuid4(), uuid.uuid4()
    browse = {
        "id": str(uuid.uuid4()),
        "type": "trax.browse",
        "version": 1,
        "placement": "main",
    }
    await conn.execute(
        "INSERT INTO users (id, email, name, role, status) "
        "VALUES ($1, 'old-canvas@example.com', 'O', 'writer', 'active')",
        user,
    )
    await conn.execute(
        "INSERT INTO visual_canvases (id, user_id, metadata, revision, state) "
        'VALUES ($1, $2, \'{"name": "unnamed-canvas#1"}\', 5, $3)',
        canvas,
        user,
        {"visuals": [browse]},
    )
    for expected_revision in (6, 6):
        await conn.execute(load_sql("canvas_rename_down"))
        await conn.execute(load_sql("schema.033"))
        await conn.execute(load_sql("schema.058"))
        row = await conn.fetchrow(
            "SELECT revision, (SELECT array_agg(v ->> 'type' || ':' || (v ->> 'placement')) "
            "FROM jsonb_array_elements(state -> 'visuals') AS v) AS visuals "
            "FROM visual_canvases WHERE id = $1",
            canvas,
        )
        assert row is not None
        assert row["revision"] == expected_revision
        assert row["visuals"] == ["trax.browse:main", "trax.chat:floating"]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_034_matches_the_baseline_variables_table(
    integ_rollback_conn: Conn,
) -> None:
    """The ``variables`` table 034 builds equals the fresh-install one.

    Bootstrap builds the baseline shape. This drops the table (as a pre-034
    database lacks it), replays ``schema.034`` alone, and compares every
    column, constraint and index against what the baseline produced.
    """
    conn = integ_rollback_conn
    columns = (
        "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'variables' ORDER BY ordinal_position"
    )
    constraints = (
        "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = 'variables'::regclass"
    )
    indexes = "SELECT indexdef FROM pg_indexes WHERE tablename = 'variables'"
    baseline_cols = [dict(r) for r in await conn.fetch(columns)]
    baseline_cons = {(r["conname"], r["def"]) for r in await conn.fetch(constraints)}
    baseline_idx = {str(r["indexdef"]) for r in await conn.fetch(indexes)}
    assert baseline_cols, "the baseline did not create variables"

    await conn.execute("DROP TABLE variables")
    await conn.execute(load_sql("schema.034"))
    await conn.execute(load_sql("schema.076"))
    migrated_cols = [dict(r) for r in await conn.fetch(columns)]
    migrated_cons = {(r["conname"], r["def"]) for r in await conn.fetch(constraints)}
    migrated_idx = {str(r["indexdef"]) for r in await conn.fetch(indexes)}
    # Replaying it over the existing table is a no-op, not an error.
    await conn.execute(load_sql("schema.034"))

    assert migrated_cols == baseline_cols
    assert migrated_cons == baseline_cons
    assert migrated_idx == baseline_idx


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_variables_checks_refuse_a_secret_that_stores_its_value(
    integ_store: Store,
) -> None:
    """A secret row cannot hold a value, a plain row must, and names are bounded."""
    insert = (
        "INSERT INTO variables (layer, name, secret, value, updated_by) "
        "VALUES ('org', $1, $2, $3, 'tester')"
    )
    async with integ_store.engine.acquire() as conn:
        await conn.execute(insert, "OK_NAME", True, None)
        for name, secret, value in (
            ("SECRET_WITH_VALUE", True, "leaked"),
            ("PLAIN_WITHOUT_VALUE", False, None),
            ("1BAD", False, "v"),
            ("A" * 129, False, "v"),
            ("a/b", False, "v"),
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(insert, name, secret, value)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_035_matches_the_baseline_hosts_table(
    integ_rollback_conn: Conn,
) -> None:
    """The ``hosts`` table 035 builds, then later migrations equal the fresh one.

    Bootstrap builds the baseline shape. This drops the table (as a pre-035
    database lacks it), replays 035, 036, 049 and 052, and compares every column,
    constraint and index against what the baseline produced.
    """
    conn = integ_rollback_conn
    columns = (
        "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = 'hosts' ORDER BY ordinal_position"
    )
    constraints = (
        "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = 'hosts'::regclass"
    )
    indexes = "SELECT indexdef FROM pg_indexes WHERE tablename = 'hosts'"
    baseline_cols = [dict(r) for r in await conn.fetch(columns)]
    baseline_cons = {(r["conname"], r["def"]) for r in await conn.fetch(constraints)}
    baseline_idx = {str(r["indexdef"]) for r in await conn.fetch(indexes)}
    assert baseline_cols, "the baseline did not create hosts"

    # ``host_jobs`` (057) and ``api_keys.host_id`` (060) refer to ``hosts``,
    # so they go first and come back.
    await conn.execute("ALTER TABLE api_keys DROP COLUMN host_id")
    await conn.execute(
        "DROP TABLE host_jobs, host_credentials, host_enrollments, hosts",
    )
    await conn.execute(load_sql("schema.035"))
    # The baseline holds later migrations' columns too, so they are added before
    # comparing.
    await conn.execute(load_sql("schema.036"))
    await conn.execute(load_sql("schema.049"))
    await conn.execute(load_sql("schema.052"))
    await conn.execute(load_sql("schema.057"))
    await conn.execute(load_sql("schema.060"))
    await conn.execute(load_sql("schema.076"))
    migrated_cols = [dict(r) for r in await conn.fetch(columns)]
    migrated_cons = {(r["conname"], r["def"]) for r in await conn.fetch(constraints)}
    migrated_idx = {str(r["indexdef"]) for r in await conn.fetch(indexes)}
    # Replaying it over the existing table is a no-op, not an error.
    await conn.execute(load_sql("schema.035"))

    assert migrated_cols == baseline_cols
    assert migrated_cons == baseline_cons
    assert migrated_idx == baseline_idx


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_hosts_checks_bound_names_roles_and_how(integ_store: Store) -> None:
    """Names, roles and the how line are bounded, and a name is unique."""
    insert = (
        "INSERT INTO hosts (name, role, how, updated_by) VALUES ($1, $2, $3, 'tester')"
    )
    async with integ_store.engine.acquire() as conn:
        await conn.execute(insert, "dev-1", "", "")
        await conn.execute(insert, "a" * 63, "r" * 32, "h" * 2_000)
        await conn.execute(insert, "9lives", "gpu-2", "ssh in")
        for name, role, how in (
            ("dev-1", "", ""),
            ("Upper", "", ""),
            ("-lead", "", ""),
            ("a" * 64, "", ""),
            ("a/b", "", ""),
            ("ok", "Bad", ""),
            ("ok", "1st", ""),
            ("ok", "r" * 33, ""),
            ("ok", "", "h" * 2_001),
        ):
            with pytest.raises(
                (asyncpg.CheckViolationError, asyncpg.UniqueViolationError),
            ):
                await conn.execute(insert, name, role, how)
        row = await conn.fetchrow("SELECT id, labels, created FROM hosts LIMIT 1")
    assert row is not None
    assert row["labels"] == []


_HOST_TABLES = ("hosts", "host_enrollments", "host_credentials")


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_036_matches_the_baseline_host_tables(
    integ_rollback_conn: Conn,
) -> None:
    """The host-host tables after later migrations equal the fresh-install ones.

    Bootstrap builds the baseline shape. This drops the three tables (as a
    pre-035 database lacks them), replays 035, 036, 049 and 052,
    and compares every column, constraint and index of each table against what
    the baseline produced.
    """
    conn = integ_rollback_conn
    baseline = {t: await _table_shape(conn, t) for t in _HOST_TABLES}
    assert baseline["host_credentials"][0], "the baseline lacks the tables"

    # ``host_jobs`` (057) and ``api_keys.host_id`` (060) refer to ``hosts``,
    # so they go first and come back.
    await conn.execute("ALTER TABLE api_keys DROP COLUMN host_id")
    await conn.execute(
        "DROP TABLE host_jobs, host_credentials, host_enrollments, hosts",
    )
    await conn.execute(load_sql("schema.035"))
    await conn.execute(load_sql("schema.036"))
    await conn.execute(load_sql("schema.049"))
    await conn.execute(load_sql("schema.052"))
    await conn.execute(load_sql("schema.057"))
    await conn.execute(load_sql("schema.060"))
    # Replaying it over the existing tables is a no-op, not an error.
    await conn.execute(load_sql("schema.036"))
    await conn.execute(load_sql("schema.076"))
    migrated = {t: await _table_shape(conn, t) for t in _HOST_TABLES}

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_daemon_checks_bound_each_column(integ_store: Store) -> None:
    """Each CHECK refuses its bad row, and one live credential per host holds."""
    digest = b"x" * 32
    async with integ_store.engine.acquire() as conn:
        host = await conn.fetchval(
            "INSERT INTO hosts (name, updated_by) VALUES ('dev-1', 'tester') "
            "RETURNING id",
        )
        for update, value in (
            ("UPDATE hosts SET daemon_version = $2 WHERE id = $1", "v" * 65),
            ("UPDATE hosts SET facts = $2 WHERE id = $1", ["not", "an", "object"]),
            ("UPDATE hosts SET facts = $2 WHERE id = $1", {"k": "v" * 8_200}),
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(update, host, value)
        for short_digest in (
            (
                "INSERT INTO host_enrollments "
                "(host_id, secret_sha256, created_by, expires_at) "
                "VALUES ($1, $2, 'tester', now())"
            ),
            ("INSERT INTO host_credentials (host_id, secret_sha256) VALUES ($1, $2)"),
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(short_digest, host, b"short")
        insert = (
            "INSERT INTO host_credentials (host_id, secret_sha256, revoked_at) "
            "VALUES ($1, $2, $3)"
        )
        await conn.execute(insert, host, digest, None)
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(insert, host, digest, None)
        # A revoked row does not count against the one live credential.
        await conn.execute(insert, host, digest, datetime.now(UTC))
        await conn.execute(insert, host, digest, datetime.now(UTC))


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_039_runs_and_changes_nothing(
    integ_rollback_conn: Conn,
) -> None:
    """``schema.039`` executes on PGlite and leaves ``hosts`` as it was.

    A fresh database records every migration without running it, so nothing
    else ever executes this file; a body of only comments fails under asyncpg.
    """
    conn = integ_rollback_conn
    columns = (
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'hosts' "
        "ORDER BY ordinal_position"
    )
    before = [r["column_name"] for r in await conn.fetch(columns)]
    await conn.execute(load_sql("schema.039"))
    after = [r["column_name"] for r in await conn.fetch(columns)]

    assert before
    assert after == before


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_040_matches_the_baseline_audience_columns(
    integ_rollback_conn: Conn,
) -> None:
    """The columns 040 adds to ``users`` and ``api_keys`` equal the fresh-install ones.

    Bootstrap builds the baseline shape. This drops the three columns (as a pre-040
    database lacks them) and the one 044 adds to ``users`` after them, replays
    ``schema.040`` then ``schema.044`` as a deployed database ran them, and compares
    every column, constraint and index of both tables against what the baseline
    produced.
    """
    conn = integ_rollback_conn
    baseline = {t: await _table_shape(conn, t) for t in ("users", "api_keys")}
    assert {"hosted_domain", "google_sub"} <= {
        c["column_name"] for c in baseline["users"][0]
    }
    assert "open_into" in {c["column_name"] for c in baseline["api_keys"][0]}
    await _make_host_old(conn)

    # ``session_generation`` (078) and ``consents`` (090) come after ``preferences``,
    # so they go too.
    await conn.execute(
        "ALTER TABLE users DROP COLUMN hosted_domain, DROP COLUMN google_sub, "
        "DROP COLUMN preferences, DROP COLUMN session_generation, DROP COLUMN consents",
    )
    # ``machine_id`` (060) comes after ``open_into``, so it goes too and comes back.
    await conn.execute(
        "ALTER TABLE api_keys DROP COLUMN open_into, DROP COLUMN machine_id",
    )
    await conn.execute(load_sql("schema.040"))
    await conn.execute(load_sql("schema.044"))
    await conn.execute(load_sql("schema.060"))
    await conn.execute(load_sql("schema.076"))
    await conn.execute(load_sql("schema.078"))
    await conn.execute(load_sql("schema.090"))
    migrated = {t: await _table_shape(conn, t) for t in ("users", "api_keys")}
    # Replaying it over the existing columns is a no-op, not an error.
    await conn.execute(load_sql("schema.040"))

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_audience_checks_bound_each_column(integ_store: Store) -> None:
    """A bad shape is refused; absent and well-formed values are kept."""
    async with integ_store.engine.acquire() as conn:
        user = await conn.fetchval(
            "INSERT INTO users (id, email, name, role, status) "
            "VALUES (gen_random_uuid(), 'a@x.y', 'a', 'writer', 'active') RETURNING id",
        )
        for domain in ("Example.com", "a" * 254):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "UPDATE users SET hosted_domain = $2 WHERE id = $1",
                    user,
                    domain,
                )
        for domain in ("example.com", None):
            await conn.execute(
                "UPDATE users SET hosted_domain = $2 WHERE id = $1",
                user,
                domain,
            )
        for sub in ("", "s" * 256):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "UPDATE users SET google_sub = $2 WHERE id = $1",
                    user,
                    sub,
                )
        for sub in ("1234567890", None):
            await conn.execute(
                "UPDATE users SET google_sub = $2 WHERE id = $1",
                user,
                sub,
            )
        insert = (
            "INSERT INTO api_keys (id, user_id, name, secret_hash, prefix, role, open_into) "
            "VALUES (gen_random_uuid(), $1, 'k', 'h', 'p', 'writer', $2)"
        )
        for pin in ("Staff", "", "a" * 33, "0open"):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(insert, user, pin)
        for pin in (None, "staff"):
            await conn.execute(insert, user, pin)


# Table-level constraints are unnamed in the baseline, so the catalog picks names the
# migration cannot predict; what must agree is what each one checks. An added column
# lands last, where the baseline puts it among the others, so columns are compared by
# name.
async def _inquiries_shape(
    conn: Conn,
) -> tuple[list[dict[str, object]], list[str], set[str]]:
    """Return ``inquiries``' columns and constraint definitions, names aside."""
    columns, constraints, indexes = await _table_shape(conn, "inquiries")
    return (
        sorted(columns, key=lambda column: str(column["column_name"])),
        sorted(definition for _, definition in constraints),
        indexes,
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_041_brings_a_pre_audience_database_to_the_baseline_shape(
    integ_rollback_conn: Conn,
) -> None:
    """An existing database that applies 041 ends with the column a fresh one has.

    Bootstrap builds the baseline. This takes the audience column away again (its
    CHECK goes with it), leaves a session behind as such a database holds it, and
    applies the migration. The session must come out ``open``, and every column and
    constraint of ``inquiries`` must equal the baseline's, and a replay of the file
    changes nothing.
    """
    conn = integ_rollback_conn
    baseline = await _inquiries_shape(conn)
    await conn.execute("ALTER TABLE inquiries DROP COLUMN agentsession_audience")
    await conn.execute(
        "INSERT INTO inquiries (id, kind, seq, status, account, title) "
        "VALUES (gen_random_uuid(), 'AgentSession', 1, 'active', "
        "'tester@example.com', 'before')",
    )
    await conn.execute(load_sql("schema.041"))
    migrated = await _inquiries_shape(conn)
    audience = await conn.fetchval(
        "SELECT agentsession_audience FROM inquiries WHERE title = 'before'",
    )
    await conn.execute(load_sql("schema.041"))
    replayed = await _inquiries_shape(conn)

    assert audience == "open"
    assert migrated == baseline
    assert replayed == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_audience_column_checks_the_shape_and_the_kind_of_row(
    integ_store: Store,
) -> None:
    """A session needs a well-formed audience; no other row may hold one."""
    session = (
        "INSERT INTO inquiries (id, kind, seq, status, account, title, "
        "agentsession_audience) VALUES (gen_random_uuid(), 'AgentSession', "
        "nextval('seq_agentsession'), 'active', 'a@x.y', 't', $1)"
    )
    issue = (
        "INSERT INTO inquiries (id, kind, seq, status, account, title, "
        "agentsession_audience) VALUES (gen_random_uuid(), 'Issue', "
        "nextval('seq_issue'), 'active', 'a@x.y', 't', $1)"
    )
    async with integ_store.engine.acquire() as conn:
        for bad in (None, "", "Staff", "has space", "0open", "a" * 33, "open,staff"):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(session, bad)
        for good in ("open", "staff", "partner-1", "a" * 32):
            await conn.execute(session, good)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(issue, "open")
        await conn.execute(issue, None)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_064_names_the_assistants_sessions_and_parts_assistant(
    pglite_rollback_conn: Conn,
) -> None:
    """Until 064 only the assistant wrote ``sagent``; from it, a host's sagent run does.

    The assistant's session, its parts and its liveness row take its provider's name;
    claude's keep theirs, and a replay changes nothing.
    """
    conn = pglite_rollback_conn
    sessions: dict[str, uuid.UUID] = {}
    for cli in ("sagent", "claude"):
        session = from_plain(
            await conn.fetchval(
                "INSERT INTO inquiries (id, kind, seq, status, account, title, "
                "agentsession_cli, agentsession_audience) VALUES "
                "(gen_random_uuid(), 'AgentSession', nextval('seq_agentsession'), "
                "'active', 'a@x.y', 't', $1, 'open') RETURNING id",
                cli,
            ),
            uuid.UUID,
        )
        await conn.execute(
            "INSERT INTO session_manifests (session_id, part, name, metadata, "
            "ir_id, format, records) "
            "VALUES ($1, 0, 'p.jsonl', '{}', gen_random_uuid(), $2, 0)",
            session,
            cli,
        )
        await conn.execute(
            "INSERT INTO session_liveness (session_id, last_seen, cli) "
            "VALUES ($1, now(), $2)",
            session,
            cli,
        )
        sessions[cli] = session

    await conn.execute(load_sql("schema.064"))
    await conn.execute(load_sql("schema.064"))
    named = {
        cli: tuple(
            await conn.fetchrow(
                "SELECT i.agentsession_cli, m.format, l.cli FROM inquiries AS i "
                "JOIN session_manifests AS m ON m.session_id = i.id "
                "JOIN session_liveness AS l ON l.session_id = i.id "
                "WHERE i.id = $1",
                session,
            )
            or (),
        )
        for cli, session in sessions.items()
    }

    assert named == {
        "sagent": ("assistant", "assistant", "assistant"),
        "claude": ("claude", "claude", "claude"),
    }


async def _table_shape(
    conn: Conn,
    table: str,
) -> tuple[list[dict[str, object]], set[tuple[str, str]], set[str]]:
    """Return one table's columns, constraints and indexes, as the catalog holds them."""
    columns = await conn.fetch(
        "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = $1 ORDER BY ordinal_position",
        table,
    )
    constraints = await conn.fetch(
        "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = $1::regclass",
        table,
    )
    indexes = await conn.fetch(
        "SELECT indexdef FROM pg_indexes WHERE tablename = $1",
        table,
    )
    return (
        [dict(r) for r in columns],
        {
            (from_plain(r["conname"], str), from_plain(r["def"], str))
            for r in constraints
        },
        {from_plain(r["indexdef"], str) for r in indexes},
    )


_CATALOG = (
    "SELECT 'table' AS kind, tablename AS name, '' AS definition "
    "FROM pg_tables WHERE schemaname = 'public' "
    "UNION ALL SELECT 'column', table_name || '.' || column_name, "
    "data_type || ':' || is_nullable || ':' || coalesce(column_default, '') "
    "FROM information_schema.columns WHERE table_schema = 'public' "
    "UNION ALL SELECT 'constraint', relation.relname || '.' || con.conname, "
    "regexp_replace(pg_get_constraintdef(con.oid), '\\s+', ' ', 'g') "
    "FROM pg_constraint AS con "
    "JOIN pg_class AS relation ON relation.oid = con.conrelid "
    "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
    "WHERE namespace.nspname = 'public' "
    "UNION ALL SELECT 'index', tablename || '.' || indexname, indexdef "
    "FROM pg_indexes WHERE schemaname = 'public' "
    "UNION ALL SELECT 'sequence', relation.relname, '' "
    "FROM pg_class AS relation "
    "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
    "WHERE namespace.nspname = 'public' AND relation.relkind = 'S'"
)
"""Every table, column, constraint, index and sequence of the public schema."""


async def _make_canvases_old(conn: Conn) -> None:
    """Turn a fresh database's canvases back into 038's one-default-canvas shape."""
    await conn.execute(load_sql("canvas_rename_down"))
    await conn.execute(
        "ALTER TABLE visual_workspaces DROP COLUMN station, "
        "ADD COLUMN is_default BOOLEAN NOT NULL DEFAULT TRUE, "
        "ADD COLUMN session_id UUID REFERENCES inquiries(id) ON DELETE SET NULL",
    )
    await conn.execute(
        "CREATE UNIQUE INDEX uq_visual_workspaces_default_user "
        "ON visual_workspaces (user_id) WHERE is_default",
    )
    await conn.execute(load_sql("schema.027"))
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.042.sql'")


async def _seed_old_canvases(conn: Conn) -> dict[str, uuid.UUID]:
    """Give two users a canvas each, and presets that collide in every way."""
    ada, bo = uuid.uuid4(), uuid.uuid4()
    for user, email in ((ada, "ada@example.com"), (bo, "bo@example.com")):
        await conn.execute(
            "INSERT INTO users (id, email, name, role, status) "
            "VALUES ($1, $2, 'T', 'writer', 'active')",
            user,
            email,
        )
    canvas, continuation = uuid.uuid4(), uuid.uuid4()
    for owner in (ada, bo):
        await conn.execute(
            "INSERT INTO visual_workspaces (id, user_id, revision, state) "
            "VALUES ($1, $2, 4, $3)",
            canvas if owner == ada else uuid.uuid4(),
            owner,
            {"visuals": []},
        )
    guided: dict[str, object] = {
        "visuals": [],
        "agent_instructions": "Compare the tails first.",
        "continuation_record_id": str(continuation),
    }
    empty: dict[str, object] = {"visuals": []}
    presets = (
        (ada, "Review", guided, 1),
        (ada, "Review", empty, 2),
        (ada, "unnamed-workstream#1", empty, 3),
        (ada, "x" * 120, empty, 4),
        (ada, "x" * 120, empty, 5),
        (bo, "Review", empty, 6),
    )
    for owner, name, state, day in presets:
        await conn.execute(
            "INSERT INTO visual_workspace_presets "
            "(id, user_id, name, state, created_at, modified_at) "
            "VALUES (gen_random_uuid(), $1, $2, $3, $4, $4)",
            owner,
            name,
            state,
            datetime(2026, 1, day, tzinfo=UTC),
        )
    return {"ada": ada, "bo": bo, "canvas": canvas, "continuation": continuation}


async def _check_canvases_migrated(conn: Conn) -> None:
    """Migrate 038's canvases by 042 and 058, and compare them with a fresh install."""
    fresh = {tuple(row.values()) for row in await conn.fetch(_CATALOG)}
    await _make_canvases_old(conn)
    ids = await _seed_old_canvases(conn)
    # The steps a boot of such a database runs: 042, and the 058 the rollback undid.
    await conn.execute(load_sql("schema.042"))
    await conn.execute(load_sql("schema.058"))
    migrated = {tuple(row.values()) for row in await conn.fetch(_CATALOG)}
    canvases = await conn.fetch(
        "SELECT id, user_id, metadata->>'name' AS name, metadata->>'conversation_id' "
        "AS conversation_id, revision, state "
        "FROM visual_canvases ORDER BY modified_at DESC, metadata->>'name'",
    )
    columns = await conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'visual_canvases' ORDER BY ordinal_position",
    )
    assert fresh
    assert migrated == fresh
    # Trax's columns stay as they were; the canvas's fields are one optional JSON.
    assert [r["column_name"] for r in columns] == [
        "id",
        "user_id",
        "revision",
        "state",
        "created_at",
        "modified_at",
        "metadata",
    ]
    ada = sorted(
        from_plain(r["name"], str) for r in canvases if r["user_id"] == ids["ada"]
    )
    assert ada == sorted(
        [
            "unnamed-workstream#1",
            "Review",
            "Review (2)",
            "unnamed-workstream#1 (2)",
            "x" * 120,
            "x" * 116 + " (2)",
        ],
    )
    assert [r["name"] for r in canvases if r["user_id"] == ids["bo"]].count(
        "Review",
    ) == 1
    assert {r["conversation_id"] for r in canvases} == {None}
    # The canvas stays the canvas the app opens, ahead of every converted view.
    [canvas] = [r for r in canvases if r["id"] == ids["canvas"]]
    assert (canvas["name"], canvas["revision"]) == ("unnamed-workstream#1", 4)
    assert ids["canvas"] in {r["id"] for r in canvases[:2]}
    kept = [r for r in canvases if r["name"] == "Review" and r["user_id"] == ids["ada"]]
    state = from_plain(kept[0]["state"], dict[str, object])
    assert state["agent_instructions"] == "Compare the tails first."
    assert state["continuation_record_id"] == str(ids["continuation"])


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_042_makes_canvases_of_canvases_and_presets_on_pglite(
    pglite_rollback_conn: Conn,
) -> None:
    """Old canvases and saved views become canvases, and the catalog equals fresh."""
    await _check_canvases_migrated(pglite_rollback_conn)


@pytest.mark.db_postgres
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_042_makes_canvases_of_canvases_and_presets_on_postgres(
    integ_rollback_conn: Conn,
) -> None:
    """The same on real Postgres, whose constraint and DO-block handling PGlite mirrors."""
    await _check_canvases_migrated(integ_rollback_conn)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_043_matches_the_baseline_science_chat_tables(
    pglite_rollback_conn: Conn,
) -> None:
    """The science chat tables 043 builds equal the fresh-install ones.

    Bootstrap builds the baseline shapes. This drops both tables (as a pre-043
    database lacks them), replays ``schema.043`` alone, and compares every column,
    constraint and index against what the baseline produced.
    """
    conn = pglite_rollback_conn
    tables = ("science_chat_shares", "science_chat_tombstones")
    baseline = [await _table_shape(conn, table) for table in tables]
    assert all(shape[0] for shape in baseline), "the baseline lacks a table"

    await conn.execute("DROP TABLE science_chat_shares, science_chat_tombstones")
    await conn.execute(load_sql("schema.043"))
    await conn.execute(load_sql("schema.082"))
    await conn.execute(load_sql("schema.085"))
    migrated = [await _table_shape(conn, table) for table in tables]
    # Replaying it over the existing table is a no-op, not an error.
    await conn.execute(load_sql("schema.043"))
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO science_chat_shares (conversation_id, email, shared_by) "
            "VALUES ($1, 'Ada@Example.com', 'bob@example.com')",
            uuid.uuid4(),
        )

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_044_matches_the_baseline_users_table(
    pglite_rollback_conn: Conn,
) -> None:
    """The preferences column 044 adds equals the fresh-install one.

    Bootstrap builds the baseline. This drops the column (as a pre-044 database
    lacks it), replays ``schema.044`` alone, and compares every column, constraint
    and index of ``users`` against what the baseline produced.
    """
    conn = pglite_rollback_conn
    baseline = await _table_shape(conn, "users")

    # ``session_generation`` (078) and ``consents`` (090) come after ``preferences``,
    # so they go too.
    await conn.execute(
        "ALTER TABLE users DROP COLUMN preferences, DROP COLUMN session_generation, "
        "DROP COLUMN consents",
    )
    await conn.execute(load_sql("schema.044"))
    await conn.execute(load_sql("schema.078"))
    await conn.execute(load_sql("schema.090"))
    migrated = await _table_shape(conn, "users")
    # Replaying it over the existing column is a no-op, not an error.
    await conn.execute(load_sql("schema.044"))
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO users (id, email, name, role, status, preferences) "
            "VALUES ($1, 'ada@example.com', 'Ada', 'writer', 'active', $2::jsonb)",
            uuid.uuid4(),
            ["dark"],
        )

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_073_drops_the_old_credit_books_a_fresh_install_lacks(
    pglite_rollback_conn: Conn,
) -> None:
    """073 drops the tables 045 and 053 built, rows and all, and runs again as a no-op.

    Bootstrap builds the baseline, which has neither table. This builds them as an
    upgraded database still holds them, with a row, then replays ``schema.073``.
    """
    conn = pglite_rollback_conn
    gone = "SELECT to_regclass('credit_entries') IS NULL AND to_regclass('credit_grace') IS NULL"
    assert await conn.fetchval(gone), "the baseline still builds an old book"

    await conn.execute(load_sql("schema.045"))
    await conn.execute(load_sql("schema.053"))
    await conn.execute(
        "INSERT INTO credit_entries (email, kind, usd, ref, idem) "
        "VALUES ('jan@example.com', 'grant', 500, 'grant', 'grant:jan@example.com')",
    )
    await conn.execute(
        "INSERT INTO credit_grace (email, until, set_by) "
        "VALUES ('jan@example.com', '2026-12-31', 'admin@example.com')",
    )
    await conn.execute(load_sql("schema.073"))
    await conn.execute(load_sql("schema.073"))

    assert await conn.fetchval(gone)


_LOCK_CHANGES: Final = ("locked", "unlocked")
"""The change kinds 074 adds."""

_MIGRATION_074: Final = substitute_schema_placeholders(load_sql("schema.074"))
"""The 074 migration as the runner applies it."""


# Lock history has no change kind, and ``inquiry_lock_log``, which 075 drops from a
# fresh install, is back as 038 built it.
async def _make_lock_history_old(conn: Conn) -> None:
    """Turn a fresh database back into 073's shape."""
    await conn.execute(
        "ALTER TABLE change_log DROP CONSTRAINT change_log_kind_check, "
        "ADD CONSTRAINT change_log_kind_check CHECK (kind IN ("
        f"{_change_kinds(*_LOCK_CHANGES)}))",
    )
    await conn.execute(load_sql("schema.038"))
    await conn.execute(
        "DELETE FROM applied_migrations WHERE name IN ('schema.074.sql', 'schema.075.sql')",
    )


# Return ``(id, subject, kind, actor)``.
#
# One subject is a live Issue, one is purged (only its ``created`` change remains), and
# one is known to nothing but the lock log.
async def _seed_lock_log(conn: Conn) -> list[tuple[int, uuid.UUID, str, str]]:
    """Fill ``inquiry_lock_log`` as 038's writer did."""
    issue = await _old_issue(conn)
    purged, orphan = uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO change_log (id, actor, subject_id, subject_kind, kind) "
        "VALUES (gen_random_uuid(), 'tester', $1, 'Artifact', 'created')",
        purged,
    )
    events = (
        (issue, True, "a@example.com", datetime(2026, 1, 2, 3, 4, 5, 678_000, UTC)),
        (issue, False, "b@example.com", datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)),
        (purged, True, "c@example.com", datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)),
        (orphan, True, "d@example.com", datetime(2026, 4, 5, 6, 7, 8, tzinfo=UTC)),
    )
    logged: list[tuple[int, uuid.UUID, str, str]] = []
    for subject, locked, actor, created in events:
        log_id = from_plain(
            await conn.fetchval(
                "INSERT INTO inquiry_lock_log (inquiry_id, locked, actor, created) "
                "VALUES ($1, $2, $3, $4) RETURNING id",
                subject,
                locked,
                actor,
                created,
            ),
            int,
        )
        logged.append((log_id, subject, "locked" if locked else "unlocked", actor))
    return logged


async def _lock_events(conn: Conn) -> list[tuple[object, ...]]:
    """Read every lock event in ``change_log``, oldest first."""
    return [
        tuple(row)
        for row in await conn.fetch(
            "SELECT id, created, actor, subject_id, subject_kind, kind, api_key_id, "
            "caused_by, reason, subscribers_snapshot FROM change_log "
            "WHERE kind IN ('locked', 'unlocked') ORDER BY created, id",
        )
    ]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_074_moves_each_lock_log_row_into_the_change_log_once(
    pglite_rollback_conn: Conn,
) -> None:
    """Every row keeps its time and actor under a deterministic id; a rerun adds none.

    The id is a name-based UUID of the log row's number, which SQL can compute without
    an extension: MD5 (version 3), as ``uuid.uuid3`` does.
    """
    conn = pglite_rollback_conn
    await _make_lock_history_old(conn)
    logged = await _seed_lock_log(conn)
    times = await conn.fetch("SELECT created FROM inquiry_lock_log ORDER BY id")

    await conn.execute(_MIGRATION_074)
    first = await _lock_events(conn)
    await conn.execute(_MIGRATION_074)

    assert await _lock_events(conn) == first
    assert first == [
        (
            uuid.uuid3(uuid.NAMESPACE_URL, f"inquiry_lock_log:{log_id}"),
            stamp["created"],
            actor,
            subject,
            subject_kind,
            kind,
            None,
            None,
            "",
            [],
        )
        for (log_id, subject, kind, actor), stamp, subject_kind in zip(
            logged,
            times,
            ("Issue", "Issue", "Artifact", "Issue"),
            strict=True,
        )
    ]
    assert await conn.fetchval("SELECT count(*) FROM inquiry_lock_log") == 4


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_074_admits_the_lock_kinds_an_older_database_refuses(
    pglite_rollback_conn: Conn,
) -> None:
    conn = pglite_rollback_conn
    await _make_lock_history_old(conn)
    event = (
        "INSERT INTO change_log (id, actor, subject_id, subject_kind, kind) "
        "VALUES (gen_random_uuid(), 'a', gen_random_uuid(), 'Issue', $1)"
    )
    with pytest.raises(asyncpg.CheckViolationError):
        async with savepoint(conn):
            await conn.execute(event, "locked")

    await conn.execute(_MIGRATION_074)
    await conn.execute(event, "locked")
    await conn.execute(event, "unlocked")

    assert len(await _lock_events(conn)) == 2


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_075_drops_the_retired_tables_a_fresh_install_lacks(
    pglite_rollback_conn: Conn,
) -> None:
    """075 drops the tables 038 and 061 built, rows and all, and runs again as a no-op.

    Bootstrap builds the baseline, which has neither table. This builds them as an
    upgraded database still holds them, with a row each, then replays ``schema.075``;
    the lock events 074 moved stay in the change log.
    """
    conn = pglite_rollback_conn
    gone = (
        "SELECT to_regclass('gpu_allowance_resets') IS NULL "
        "AND to_regclass('inquiry_lock_log') IS NULL"
    )
    assert await conn.fetchval(gone), "the baseline still builds a retired table"

    await _make_lock_history_old(conn)
    await conn.execute(load_sql("schema.061"))
    await conn.execute(
        "INSERT INTO gpu_allowance_resets (email, job_ids) "
        "VALUES ('jan@example.com', '{1}')",
    )
    logged = await _seed_lock_log(conn)
    await conn.execute(_MIGRATION_074)
    await conn.execute(load_sql("schema.075"))
    await conn.execute(load_sql("schema.075"))

    assert await conn.fetchval(gone)
    assert len(await _lock_events(conn)) == len(logged)


_GPU_TABLES = ("gpu_owners", "gpu_jobs", "gpu_issuances")


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_054_matches_the_baseline_gpu_tables(
    pglite_rollback_conn: Conn,
) -> None:
    """The three GPU tables 054 builds equal the fresh-install ones.

    Bootstrap builds the baseline shape. This drops the tables (as a pre-054 database
    lacks them), replays 054 and the later job migrations, and compares every column,
    constraint and index of each against what the baseline produced.
    """
    conn = pglite_rollback_conn
    baseline = {t: await _table_shape(conn, t) for t in _GPU_TABLES}
    assert baseline["gpu_jobs"][0], "the baseline lacks the tables"
    await _make_host_old(conn)

    # ``machine_jobs`` (057) takes its ids from ``gpu_jobs``' sequence, so it goes
    # first and comes back after.
    await conn.execute("DROP TABLE machine_jobs, gpu_issuances, gpu_jobs, gpu_owners")
    await conn.execute(load_sql("schema.054"))
    # Later migrations add the columns the baseline's ``gpu_jobs`` ends with.
    await conn.execute(load_sql("schema.056"))
    await conn.execute(load_sql("schema.057"))
    await conn.execute(load_sql("schema.062"))
    await conn.execute(load_sql("schema.068"))
    await conn.execute(load_sql("schema.069"))
    await conn.execute(load_sql("schema.070"))
    await conn.execute(load_sql("schema.076"))
    migrated = {t: await _table_shape(conn, t) for t in _GPU_TABLES}
    # Replaying it over the existing tables is a no-op, not an error.
    await conn.execute(load_sql("schema.054"))
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO gpu_issuances (job_id, email, kind) "
            "VALUES (1, 'jan@example.com', 'ssh-key')",
        )

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_055_matches_the_baseline_device_logins_table(
    pglite_rollback_conn: Conn,
) -> None:
    """The device login table 055 builds equals the fresh-install one.

    Bootstrap builds the baseline shape. This drops the table (as a pre-055 database
    lacks it), replays ``schema.055`` alone, and compares every column, constraint and
    index against what the baseline produced.
    """
    conn = pglite_rollback_conn
    baseline = await _table_shape(conn, "device_logins")
    assert baseline[0], "the baseline lacks the table"

    await conn.execute("DROP TABLE device_logins")
    await conn.execute(load_sql("schema.055"))
    await conn.execute(load_sql("schema.076"))
    migrated = await _table_shape(conn, "device_logins")
    # Replaying it over the existing table is a no-op, not an error.
    await conn.execute(load_sql("schema.055"))
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO device_logins (device_sha256, user_code, client, "
            "expires_at) VALUES (decode(repeat('00', 32), 'hex'), 'abcdefgh', "
            "'trax', now())",
        )

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_056_matches_the_baseline_box_credentials(
    pglite_rollback_conn: Conn,
) -> None:
    """The box-credential table and the job column 056 adds equal the baseline's.

    Drops the table and job columns added since 056, replays 056, 062, 068, 069 and
    070, and compares both tables' shapes against the baseline, including column order.
    """
    conn = pglite_rollback_conn
    tables = ("gpu_box_credentials", "gpu_jobs")
    baseline = {t: await _table_shape(conn, t) for t in tables}
    assert baseline["gpu_box_credentials"][0], "the baseline lacks the table"

    await conn.execute(
        "ALTER TABLE gpu_jobs DROP COLUMN box_credential_id, "
        "DROP COLUMN requested_node, DROP COLUMN usd_per_gpu_minute, "
        "DROP COLUMN campaign_ref, DROP COLUMN gpu_seconds",
    )
    await conn.execute("DROP TABLE gpu_box_credentials")
    await conn.execute(load_sql("schema.056"))
    await conn.execute(load_sql("schema.062"))
    await conn.execute(load_sql("schema.068"))
    await conn.execute(load_sql("schema.069"))
    await conn.execute(load_sql("schema.070"))
    migrated = {t: await _table_shape(conn, t) for t in tables}
    # Replaying it over the existing table is a no-op, not an error.
    await conn.execute(load_sql("schema.056"))

    assert migrated == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_068_gives_every_existing_job_the_old_books(
    pglite_rollback_conn: Conn,
) -> None:
    """068's rate column equals the baseline's, and an existing job keeps none.

    A job without a rate is one the old credit books hold, so no job of a database
    068 upgrades is ever charged through usage.
    """
    conn = pglite_rollback_conn
    baseline = await _table_shape(conn, "gpu_jobs")
    await conn.execute(
        "ALTER TABLE gpu_jobs DROP COLUMN usd_per_gpu_minute, DROP COLUMN campaign_ref, "
        "DROP COLUMN gpu_seconds",
    )
    owner = await conn.fetchval(
        "INSERT INTO gpu_owners (email) VALUES ('jan@example.com') RETURNING id",
    )
    job = await conn.fetchval(
        "INSERT INTO gpu_jobs (email, owner_id, state, gpus, minutes, argv, commit, "
        "public_key, key_sha256) VALUES ('jan@example.com', $1, 'running', 1, 10, "
        "'[]', 'c', 'k', 'h') RETURNING id",
        owner,
    )

    await conn.execute(load_sql("schema.068"))
    await conn.execute(load_sql("schema.068"))
    await conn.execute(load_sql("schema.069"))
    await conn.execute(load_sql("schema.070"))

    rate = await conn.fetchval(
        "SELECT usd_per_gpu_minute FROM gpu_jobs WHERE id = $1",
        job,
    )
    assert await _table_shape(conn, "gpu_jobs") == baseline
    assert rate is None


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_069_leaves_every_existing_job_and_credential_no_campaigns(
    pglite_rollback_conn: Conn,
) -> None:
    """069's ref columns equal the baseline's, and what exists keeps an empty ref.

    An empty ref is charged under ``gpu/<id>``, so a job running across the upgrade
    goes on as it was charged.
    """
    conn = pglite_rollback_conn
    tables = ("gpu_box_credentials", "gpu_jobs")
    baseline = {t: await _table_shape(conn, t) for t in tables}
    await conn.execute(
        "ALTER TABLE gpu_jobs DROP COLUMN campaign_ref, DROP COLUMN gpu_seconds",
    )
    await conn.execute("ALTER TABLE gpu_box_credentials DROP COLUMN campaign_ref")
    owner = await conn.fetchval(
        "INSERT INTO gpu_owners (email) VALUES ('jan@example.com') RETURNING id",
    )
    job = await conn.fetchval(
        "INSERT INTO gpu_jobs (email, owner_id, state, gpus, minutes, argv, commit, "
        "public_key, key_sha256) VALUES ('jan@example.com', $1, 'running', 1, 10, "
        "'[]', 'c', 'k', 'h') RETURNING id",
        owner,
    )

    await conn.execute(load_sql("schema.069"))
    await conn.execute(load_sql("schema.069"))
    await conn.execute(load_sql("schema.070"))

    ref = await conn.fetchval("SELECT campaign_ref FROM gpu_jobs WHERE id = $1", job)
    assert {t: await _table_shape(conn, t) for t in tables} == baseline
    assert ref == ""


# The status CHECK on inquiries and its change-log mirror are the CHECKs that say
# ``stopped``; each is rebuilt under its own name without it.
async def _make_stopped_old(conn: Conn) -> None:
    """Turn a fresh database back into 070's shape: no row can be ``stopped``."""
    for row in await conn.fetch(
        "SELECT conrelid::regclass::text AS relation, conname, "
        "pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE conrelid IN ('inquiries'::regclass, 'change_log'::regclass) "
        "AND pg_get_constraintdef(oid) LIKE '%''stopped''%'",
    ):
        relation = from_plain(row["relation"], str)
        name = from_plain(row["conname"], str)
        definition = from_plain(row["definition"], str)
        await conn.execute(
            f'ALTER TABLE {relation} DROP CONSTRAINT "{name}", ADD CONSTRAINT "{name}" '
            + definition.replace(", 'stopped'::text", ""),
        )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.071.sql'")


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_071_matches_the_baseline_status_checks(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """A 070 database migrated by 071, once or twice, has a fresh install's catalog.

    The two tables it touches keep their constraints' names too.
    """
    conn = pglite_rollback_conn
    tables = ("inquiries", "change_log")
    baseline = {t: await _table_shape(conn, t) for t in tables}
    await _make_stopped_old(conn)
    assert {t: await _table_shape(conn, t) for t in tables} != baseline
    assert await _catalog_names_aside(conn) != fresh_install

    await conn.execute(load_sql("schema.071"))
    await conn.execute(load_sql("schema.071"))

    assert {t: await _table_shape(conn, t) for t in tables} == baseline
    assert await _catalog_names_aside(conn) == fresh_install


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_077_matches_the_baseline_filed_from_chat(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """A 076 database migrated by 077, once or twice, has a fresh install's catalog."""
    conn = pglite_rollback_conn
    baseline = await _inquiries_shape(conn)
    await conn.execute("ALTER TABLE inquiries DROP COLUMN filed_from_chat")
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.077.sql'")
    assert await _catalog_names_aside(conn) != fresh_install

    await conn.execute(load_sql("schema.077"))
    await conn.execute(load_sql("schema.077"))

    assert await _inquiries_shape(conn) == baseline
    assert await _catalog_names_aside(conn) == fresh_install


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_078_gives_every_user_the_first_session_generation(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """A 077 database migrated by 078, once or twice, has a fresh install's catalog.

    A user from before 078 gets generation 0, the one a cookie signed before it reads
    as, so the migration signs nobody out.
    """
    conn = pglite_rollback_conn
    baseline = await _table_shape(conn, "users")
    user = uuid.uuid4()
    await conn.execute(
        "ALTER TABLE users DROP COLUMN session_generation, DROP COLUMN consents",
    )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.078.sql'")
    await conn.execute(
        "INSERT INTO users (id, email, name, role, status) "
        "VALUES ($1, 'old@example.com', 'o', 'writer', 'active')",
        user,
    )
    assert await _catalog_names_aside(conn) != fresh_install

    await conn.execute(load_sql("schema.078"))
    await conn.execute(load_sql("schema.078"))
    await conn.execute(load_sql("schema.090"))

    assert await _table_shape(conn, "users") == baseline
    assert await _catalog_names_aside(conn) == fresh_install
    assert (
        await conn.fetchval("SELECT session_generation FROM users WHERE id = $1", user)
        == 0
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_090_gives_every_user_an_empty_record_of_answers(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """An 086 database migrated by 090, once or twice, has a fresh install's catalog.

    A user from before it, who may have agreed to older rules, has answered nothing.
    """
    conn = pglite_rollback_conn
    user = uuid.uuid4()
    await conn.execute("ALTER TABLE users DROP COLUMN consents")
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.090.sql'")
    await conn.execute(
        "INSERT INTO users (id, email, name, role, status) "
        "VALUES ($1, 'old@example.com', 'o', 'writer', 'active')",
        user,
    )
    assert await _catalog_names_aside(conn) != fresh_install

    await conn.execute(load_sql("schema.090"))
    await conn.execute(load_sql("schema.090"))

    assert await _catalog_names_aside(conn) == fresh_install
    answers = await conn.fetchval("SELECT consents FROM users WHERE id = $1", user)
    assert from_plain(answers, list[object]) == []
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute("UPDATE users SET consents = '{}' WHERE id = $1", user)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_071_lets_an_existing_issue_be_stopped(
    pglite_rollback_conn: Conn,
) -> None:
    """A 070 database refuses ``stopped``; after 071 an Issue it holds takes it, audited."""
    conn = pglite_rollback_conn
    await _make_stopped_old(conn)
    issue = await _old_issue(conn)
    stop = "UPDATE inquiries SET status = 'stopped' WHERE id = $1"
    audit = (
        "INSERT INTO change_log (id, actor, subject_id, subject_kind, kind, "
        "old_status, new_status) VALUES (gen_random_uuid(), 'tester', $1, 'Issue', "
        "'status', $2, $3)"
    )
    for statement, args in ((stop, ()), (audit, ("active", "stopped"))):
        with pytest.raises(asyncpg.CheckViolationError):
            async with savepoint(conn):
                await conn.execute(statement, issue, *args)

    await conn.execute(load_sql("schema.071"))

    await conn.execute(stop, issue)
    await conn.execute(audit, issue, "active", "stopped")
    await conn.execute(audit, issue, "stopped", "active")
    assert await conn.fetchval("SELECT status FROM inquiries WHERE id = $1", issue) == (
        "stopped"
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_070_keeps_what_each_job_was_charged_in_gpu_seconds(
    pglite_rollback_conn: Conn,
) -> None:
    """070's column equals the baseline's, and a job charged in minutes keeps them.

    A running job's whole minutes become its seconds, so its next report charges from
    where the last one stopped; a job charged nothing stays so. Replaying it changes
    nothing.
    """
    conn = pglite_rollback_conn
    baseline = await _table_shape(conn, "gpu_jobs")
    await conn.execute("ALTER TABLE gpu_jobs DROP COLUMN gpu_seconds")
    owner = await conn.fetchval(
        "INSERT INTO gpu_owners (email) VALUES ('jan@example.com') RETURNING id",
    )
    insert = (
        "INSERT INTO gpu_jobs (email, owner_id, state, gpus, minutes, argv, commit, "
        "public_key, key_sha256, gpu_minutes) VALUES ('jan@example.com', $1, "
        "'running', 2, 10, '[]', 'c', 'k', 'h', $2) RETURNING id"
    )
    charged = await conn.fetchval(insert, owner, 6)
    uncharged = await conn.fetchval(insert, owner, None)

    await conn.execute(load_sql("schema.070"))
    await conn.execute(load_sql("schema.070"))

    seconds = await conn.fetch(
        "SELECT id, gpu_seconds FROM gpu_jobs WHERE id = ANY($1) ORDER BY id",
        [charged, uncharged],
    )
    assert await _table_shape(conn, "gpu_jobs") == baseline
    assert [(row["id"], row["gpu_seconds"]) for row in seconds] == [
        (charged, 360),
        (uncharged, None),
    ]


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_057_matches_the_baseline_host_jobs_table(
    pglite_rollback_conn: Conn,
) -> None:
    """The host-job table 057 builds equals the fresh-install one.

    Drops the table (as a pre-057 database lacks it), replays ``schema.057`` alone, and
    compares its shape against the baseline. Its ids come from the GPU jobs' sequence,
    so one number never names two jobs.
    """
    conn = pglite_rollback_conn
    baseline = await _table_shape(conn, "host_jobs")
    assert baseline[0], "the baseline lacks the table"
    await _make_host_old(conn)

    await conn.execute("DROP TABLE machine_jobs")
    await conn.execute(load_sql("schema.057"))
    # Replaying it over the existing table is a no-op, not an error.
    await conn.execute(load_sql("schema.057"))
    await conn.execute(load_sql("schema.076"))
    migrated = await _table_shape(conn, "host_jobs")
    gpu = from_plain(await conn.fetchval("SELECT nextval('gpu_jobs_id_seq')"), int)
    host = await conn.fetchval(
        "INSERT INTO host_jobs (email, host, state, gpus, memory_mb, "
        "minutes, argv, remote, ref, commit) VALUES ('jan@example.com', 'gx10', "
        "'requested', 0, 1024, 5, '[\"true\"]', 'https://github.com/o/r.git', "
        "'refs/heads/main', repeat('a', 40)) RETURNING id",
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute("UPDATE host_jobs SET state = 'placed' WHERE id = $1", host)

    assert migrated == baseline
    assert host == gpu + 1


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_060_matches_the_baseline_run_places_and_key_hosts(
    pglite_rollback_conn: Conn,
) -> None:
    """The columns 060 adds to ``session_liveness`` and ``api_keys`` equal the baseline's.

    Drops them (as a pre-060 database lacks them), replays ``schema.060`` alone, and
    compares both tables' shapes, the key's host reference included.
    """
    conn = pglite_rollback_conn
    tables = ("session_liveness", "api_keys")
    baseline = {t: await _table_shape(conn, t) for t in tables}
    assert [c["column_name"] for c in baseline["session_liveness"][0]][-4:] == [
        "host",
        "run",
        "cli",
        "cwd",
    ]
    await _make_host_old(conn)

    for column in ("machine", "run", "cli", "cwd"):
        await conn.execute(f"ALTER TABLE session_liveness DROP COLUMN {column}")
    await conn.execute("ALTER TABLE api_keys DROP COLUMN machine_id")
    await conn.execute(load_sql("schema.060"))
    # Replaying it over the existing columns is a no-op, not an error.
    await conn.execute(load_sql("schema.060"))
    await conn.execute(load_sql("schema.076"))
    migrated = {t: await _table_shape(conn, t) for t in tables}

    assert migrated == baseline
    assert (
        "api_keys_host_id_fkey",
        "FOREIGN KEY (host_id) REFERENCES hosts(id) ON DELETE SET NULL",
    ) in migrated["api_keys"][1]


# Joined in the database: narrowing each field of ~1,200 rows cost a read as much as the
# query did.
_CATALOG_NAMES_ASIDE: Final = vetted_sql(
    "SELECT coalesce(string_agg(line, E'\\n' ORDER BY line), '') FROM ("
    " SELECT kind || '|' || CASE WHEN kind = 'constraint'"
    " THEN split_part(name, '.', 1) ELSE name END || '|' || definition AS line"
    " FROM (",
    _CATALOG,
    ") AS catalog) AS lines",
)
"""``_CATALOG`` as sorted ``kind|name|definition`` lines, a constraint named by its table."""


async def _catalog_names_aside(conn: Conn) -> list[str]:
    """Return ``_CATALOG``, each constraint keyed by its table rather than its name."""
    return from_plain(await conn.fetchval(_CATALOG_NAMES_ASIDE), str).splitlines()


class _Engines(Protocol):
    """The session's started PGlite engines, one per extension set."""

    async def get(self, extensions: tuple[str, ...]) -> PGliteEngine:
        """Return the started engine loading ``extensions``."""
        ...


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def fresh_install(
    pglite_engine_cache: _Engines,
    pglite_extensions: tuple[str, ...],
) -> list[str]:
    """Read the build's catalog once, names aside, as a fresh install has it.

    Every build is the same bootstrap of the same files, so one read serves the session.
    """
    engine = await pglite_engine_cache.get(pglite_extensions)
    await restore(engine)
    async with engine.acquire() as conn:
        return await _catalog_names_aside(conn)


# Nor is an audience move audited, which came after, in 047.
async def _make_app_old(conn: Conn) -> None:
    """Turn a fresh database back into 045's shape: no row has an ``app``."""
    await _make_audience_old(conn)
    # Dropping a column drops its CHECKs.
    await conn.execute("ALTER TABLE inquiries DROP COLUMN app")
    await conn.execute(
        "ALTER TABLE change_log "
        "DROP COLUMN old_app, DROP COLUMN new_app, "
        "DROP CONSTRAINT change_log_kind_check, "
        "ADD CONSTRAINT change_log_kind_check CHECK (kind IN ("
        f"{_change_kinds('app', 'agentsession_audience', *_LATER_CHANGES)}))",
    )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.046.sql'")


def _change_kinds(*left_out: str) -> str:
    """Return the change kinds but ``left_out``, quoted for a SQL ``IN`` list."""
    return ", ".join(
        f"'{kind}'"
        for kind in cast(tuple[str, ...], get_args(cast(object, Change.Kind.__value__)))
        if kind not in left_out
    )


# Each 046-048 test checks one thing its migrations do, on the build in a rolled-back
# transaction. That a database turned back into an older shape and migrated has a
# fresh install's catalog, and that a replay of its files changes none, is
# test_a_migrated_database_has_a_fresh_installs_catalog and
# test_a_replay_over_a_migrated_database_changes_no_catalog, below 066's helpers.
@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_046_gives_an_existing_issue_no_app(
    pglite_rollback_conn: Conn,
) -> None:
    """An Issue a 045 database holds, with its ``created`` change, comes out with none."""
    conn = pglite_rollback_conn
    await _make_app_old(conn)
    issue = await _old_issue(conn)

    await conn.execute(load_sql("schema.046"))

    assert await conn.fetchval("SELECT app FROM inquiries WHERE id = $1", issue) is None


async def _old_issue(conn: Conn) -> uuid.UUID:
    """Insert an Issue and its ``created`` change, as an older database holds them."""
    issue = from_plain(
        await conn.fetchval(
            "INSERT INTO inquiries (id, kind, seq, status, account, title) "
            "VALUES (gen_random_uuid(), 'Issue', 1, 'active', "
            "'tester@example.com', 'before') RETURNING id",
        ),
        uuid.UUID,
    )
    await conn.execute(
        "INSERT INTO change_log (id, actor, subject_id, subject_kind, kind) "
        "VALUES (gen_random_uuid(), 'tester', $1, 'Issue', 'created')",
        issue,
    )
    return issue


async def _migrate(conn: Conn, *steps: str) -> None:
    """Run ``steps`` in order, then 066 and 074 to 076 and 081, as the runner does."""
    # Every database older than 081 has the old embedding tables, which 047 deletes
    # from and a fresh install lacks.
    await conn.execute(load_sql("embedding_tables_down"))
    for step in steps:
        await conn.execute(load_sql(step))
    await conn.execute(_MIGRATION_066)
    # Every database older than 075 has 038's lock log, which a fresh install lacks.
    await conn.execute(load_sql("schema.038"))
    await conn.execute(_MIGRATION_074)
    await conn.execute(load_sql("schema.075"))
    await conn.execute(load_sql("schema.076"))
    await conn.execute(load_sql("schema.081"))


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_app_column_holds_one_object_of_at_most_64_kib_on_any_kind(
    pglite_db: PGliteEngine,
) -> None:
    """An ``app`` is one JSON object of at most 65,536 bytes, on a row of any kind.

    ``{"b": "<n x>"}`` renders as n + 9 bytes, so n = 65,527 is the largest that fits.
    The audit columns hold the same shape, on a change to a row of any kind.
    """
    inquiry = (
        "INSERT INTO inquiries (id, kind, seq, status, account, title, app) "
        "VALUES (gen_random_uuid(), $1, $2, 'active', 'a@x.y', 't', $3)"
    )
    change = (
        "INSERT INTO change_log (id, actor, subject_id, subject_kind, kind, "
        "old_app, new_app) "
        "VALUES (gen_random_uuid(), 'tester', gen_random_uuid(), $1, 'app', $2, $3)"
    )
    largest: dict[str, str] = {"b": "x" * 65_527}
    async with pglite_db.acquire() as conn:
        for seq, bad in enumerate((["works"], "works", 7, {"b": "x" * 65_528}), 1):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(inquiry, "Issue", seq, bad)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(change, "Issue", None, bad)
        goods: tuple[tuple[str, dict[str, str] | None], ...] = (
            ("Issue", None),
            ("Artifact", {}),
            ("Experiment", largest),
        )
        for seq, (kind, good) in enumerate(goods, 1):
            await conn.execute(inquiry, kind, seq, good)
            await conn.execute(change, kind, {}, good)
        stored = await conn.fetchval(
            "SELECT max(octet_length(app::text)) FROM inquiries",
        )

    assert stored == 65_536


# Nor is there a code store, which came after, in 048.
async def _make_audience_old(conn: Conn) -> None:
    """Turn a fresh database back into 046's shape: no audience move is audited."""
    await _make_code_store_old(conn)
    # Dropping a column drops the CHECKs that name it; the one tying the kind to the
    # subject names neither, so it is found by what it says.
    subject = from_plain(
        await conn.fetchval(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = 'change_log'::regclass "
            "AND pg_get_constraintdef(oid) LIKE '%kind <> ''agentsession_audience''%'",
        ),
        str,
    )
    await conn.execute(
        "ALTER TABLE change_log "
        "DROP COLUMN old_agentsession_audience, DROP COLUMN new_agentsession_audience, "
        f'DROP CONSTRAINT "{subject}", '
        "DROP CONSTRAINT change_log_kind_check, "
        "ADD CONSTRAINT change_log_kind_check CHECK (kind IN ("
        f"{_change_kinds('agentsession_audience', *_LATER_CHANGES)}))",
    )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.047.sql'")


# Each is embedded by its title, as a 046 server's writes left it.
async def _seed_chat_titles(conn: Conn) -> dict[str, uuid.UUID]:
    """Insert a chat titled by its line, another session, and one titled as chats are."""
    sessions = {name: uuid.uuid4() for name in ("chat", "other", "reference")}
    for name, title, cli in (
        ("chat", "my secret line", f"chat:{uuid.uuid4()}"),
        ("other", "my run", "codex-1"),
        ("reference", "Science chat", None),
    ):
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "agentsession_audience, agentsession_cli_session_id) VALUES ($1, "
            "'AgentSession', nextval('seq_agentsession'), 'active', 'a@x.y', $2, "
            "'open', $3)",
            sessions[name],
            title,
            cli,
        )
        await _embed_title(conn, sessions[name], title)
    await conn.execute(
        "INSERT INTO change_log (id, actor, subject_id, subject_kind, kind, "
        "old_title, new_title) VALUES ($1, 'scout', $2, 'AgentSession', 'title', "
        "'first', 'my secret line')",
        uuid.uuid4(),
        sessions["chat"],
    )
    return sessions


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_047_retitles_chats(pglite_rollback_conn: Conn) -> None:
    """A database 047 migrates holds no chat's line on its row.

    Titles embedded as they stand, a chat's first line among them, in a 046 database.
    The chat comes out ``Science chat``: its row, the title change the log kept for it,
    and its embedding, which 047 takes away. No other row changes.
    """
    conn = pglite_rollback_conn
    sessions = await _seed_chat_titles(conn)
    await _make_audience_old(conn)

    await conn.execute(load_sql("schema.047"))

    titles = await conn.fetch(
        "SELECT id, title FROM inquiries WHERE id = ANY($1::uuid[]) ORDER BY title",
        [sessions["chat"], sessions["other"]],
    )
    logged = await conn.fetchrow(
        "SELECT old_title, new_title FROM change_log WHERE subject_id = $1",
        sessions["chat"],
    )
    embedded = {
        from_plain(row["inquiry_id"], uuid.UUID)
        for row in await conn.fetch(
            "SELECT inquiry_id FROM inquiry_embeddings WHERE inquiry_id = ANY($1)",
            list(sessions.values()),
        )
    }

    assert [(row["id"], row["title"]) for row in titles] == [
        (sessions["chat"], "Science chat"),
        (sessions["other"], "my run"),
    ]
    assert logged is not None
    assert (logged["old_title"], logged["new_title"]) == ("", "")
    assert embedded == {sessions["other"], sessions["reference"]}


# Nor is AccessGroup a kind, which came after, in 066.
async def _make_code_store_old(conn: Conn) -> None:
    """Turn a fresh database back into 047's shape: no code store."""
    await _make_access_group_old(conn)
    await conn.execute("DROP TABLE code_snapshots, code_blobs")
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.048.sql'")


async def _make_host_old(conn: Conn) -> None:
    """Turn a fresh database back into 075's shape, as the operator's rollback does."""
    await conn.execute(load_sql("host_rename_down"))


async def _host_names(conn: Conn) -> set[str]:
    """Return each constraint and index, by table, on the tables 076 renames in."""
    rows = await conn.fetch(
        "SELECT rel.relname || '.' || con.conname AS name FROM pg_constraint con "
        "JOIN pg_class rel ON rel.oid = con.conrelid "
        "WHERE rel.relname = ANY($1::text[]) "
        "UNION ALL SELECT tablename || '.' || indexname FROM pg_indexes "
        "WHERE tablename = ANY($1::text[])",
        [
            "hosts",
            "host_enrollments",
            "host_credentials",
            "host_jobs",
            "api_keys",
            "device_logins",
            "variables",
        ],
    )
    return {from_plain(row["name"], str) for row in rows}


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_076_brings_a_075_database_to_a_fresh_installs_catalog(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """076 renames machines to hosts and keeps every row; a replay changes nothing.

    The constraints and indexes take a fresh install's names too.
    """
    conn = pglite_rollback_conn
    names = await _host_names(conn)
    await _make_host_old(conn)
    old_catalog = await _catalog_names_aside(conn)
    await conn.execute(
        "INSERT INTO variables (layer, owner, name, secret, value, updated_by) "
        "VALUES ('machine', 'gx10', 'A', false, 'v', 'tester')",
    )
    await conn.execute(
        "INSERT INTO device_logins (device_sha256, user_code, client, host, machine, "
        "expires_at) VALUES ($1, 'ABCDEFGH', 'trax', 'Ada_Mac', 'ada-mac', now())",
        b"d" * 32,
    )

    await conn.execute(load_sql("schema.076"))
    migrated = await _catalog_names_aside(conn)
    migrated_names = await _host_names(conn)
    await conn.execute(load_sql("schema.076"))

    assert old_catalog != fresh_install
    assert (migrated, migrated_names) == (fresh_install, names)
    assert await _catalog_names_aside(conn) == fresh_install
    assert await conn.fetchval("SELECT layer FROM variables WHERE name = 'A'") == "host"
    login = await conn.fetchrow("SELECT hostname, host FROM device_logins")
    assert login is not None
    assert (login["hostname"], login["host"]) == ("Ada_Mac", "ada-mac")
    assert "host_rename_down.sql" not in {name for name, _ in schema_migrations()}


# Dropping a column drops the CHECKs naming it. The kind lists and the subject checks
# name no AccessGroup column, so they are found by what they say.
async def _make_access_group_old(conn: Conn) -> None:
    """Turn a fresh database back into 065's shape: AccessGroup is no kind."""
    await conn.execute(load_sql("embedding_tables_down"))
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.074.sql'")
    await conn.execute(
        "ALTER TABLE inquiries DROP COLUMN accessgroup_read_group, "
        "DROP COLUMN accessgroup_write_group, DROP COLUMN accessgroup_system, "
        "DROP COLUMN accessgroup_domain",
    )
    await conn.execute(
        "ALTER TABLE change_log "
        "DROP COLUMN old_accessgroup_read_group, DROP COLUMN new_accessgroup_read_group, "
        "DROP COLUMN old_accessgroup_write_group, "
        "DROP COLUMN new_accessgroup_write_group, "
        "DROP CONSTRAINT change_log_kind_check, "
        "ADD CONSTRAINT change_log_kind_check CHECK (kind IN ("
        f"{_change_kinds(*_LATER_CHANGES)}))",
    )
    for row in await conn.fetch(
        "SELECT conrelid::regclass::text AS relation, conname, "
        "pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE conrelid IN ('inquiries'::regclass, 'change_log'::regclass, "
        "'edges'::regclass) AND pg_get_constraintdef(oid) LIKE '%''AccessGroup''%'",
    ):
        relation = from_plain(row["relation"], str)
        name = from_plain(row["conname"], str)
        definition = from_plain(row["definition"], str)
        await conn.execute(f'ALTER TABLE {relation} DROP CONSTRAINT "{name}"')
        if "subject_kind = 'AccessGroup'" not in definition:
            await conn.execute(
                f'ALTER TABLE {relation} ADD CONSTRAINT "{name}" '
                + definition.replace(", 'AccessGroup'::text", ""),
            )
    await conn.execute("DROP SEQUENCE seq_accessgroup")
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.066.sql'")


_ACCESS_GROUP_CHANGES: Final = ("accessgroup_read_group", "accessgroup_write_group")
"""The change kinds 066 adds."""

_LATER_CHANGES: Final = (*_ACCESS_GROUP_CHANGES, *_LOCK_CHANGES)
"""The change kinds 066 and 074 add: an older shape has neither."""

_MIGRATION_066: Final = substitute_schema_placeholders(load_sql("schema.066"))
"""The 066 migration as the runner applies it."""


# Each 066 test is one step on the build: it turns the build into 065's shape (taking
# AccessGroup away again: its columns, their audit, its kind in every kind CHECK and
# its sequence) on the rolled-back connection, and checks one thing 066 does.
@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_065_database_lacks_what_066_adds(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    conn = pglite_rollback_conn

    await _make_access_group_old(conn)

    assert await _catalog_names_aside(conn) != fresh_install


# The 065 shape is the head of main before AccessGroup: 063's change stamp and cursor
# stand, and the ledger records 063 to 065 but not 066, so a boot runs 066 alone over
# it.
@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_065_database_holds_what_063_added_and_has_not_run_066(
    pglite_rollback_conn: Conn,
) -> None:
    conn = pglite_rollback_conn

    await _make_access_group_old(conn)

    held = await conn.fetchrow(
        "SELECT to_regclass('session_index_cursor') IS NOT NULL AS cursor, "
        "EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'session_records' AND column_name = 'changed_xid') "
        "AS stamp, "
        "EXISTS (SELECT 1 FROM pg_trigger "
        "WHERE tgname = 'session_records_stamp_change') AS stamper, "
        "ARRAY(SELECT name FROM applied_migrations WHERE name IN ('schema.063.sql', "
        "'schema.064.sql', 'schema.065.sql', 'schema.066.sql') ORDER BY name) "
        "AS ledger",
    )
    assert held is not None
    assert (held["cursor"], held["stamp"], held["stamper"]) == (True, True, True)
    assert from_plain(held["ledger"], list[str]) == [
        "schema.063.sql",
        "schema.064.sql",
        "schema.065.sql",
    ]


# 063 to 065 run between 048 and 066, as the runner runs them. The older shapes keep
# 063's stamp and cursor, which 046-048 never touch, so 063 runs over them and keeps
# them; 064 and 065 change rows only.
_OLDER_SHAPES: Final = (
    pytest.param(
        _make_app_old,
        (
            "schema.046",
            "schema.047",
            "schema.048",
            "schema.063",
            "schema.064",
            "schema.065",
        ),
        id="045",
    ),
    pytest.param(
        _make_audience_old,
        ("schema.047", "schema.048", "schema.063", "schema.064", "schema.065"),
        id="046",
    ),
    pytest.param(
        _make_code_store_old,
        ("schema.048", "schema.063", "schema.064", "schema.065"),
        id="047",
    ),
)
"""Each older shape a test makes of the build, and the steps that migrate it."""


# Each older shape is the build with what its migrations add taken away again, and
# what came after them, as ``_make_app_old`` and the others below it say.
@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("make_old", "steps"),
    [*_OLDER_SHAPES, pytest.param(_make_access_group_old, (), id="065")],
)
async def test_a_migrated_database_has_a_fresh_installs_catalog(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
    make_old: Callable[[Conn], Awaitable[None]],
    steps: tuple[str, ...],
) -> None:
    """A database of the older shape, migrated, has a fresh install's catalog.

    Every table, column, constraint, index and sequence equals the build's, names aside.
    """
    conn = pglite_rollback_conn
    await make_old(conn)

    await _migrate(conn, *steps)

    assert await _catalog_names_aside(conn) == fresh_install


# A replay meets the constraints as the files named them, not as the baseline did, so
# it runs over a database the files migrated. The files run again in turn, as the
# runner runs them: 046 or 047 alone is no invariant, since each sets a kind CHECK
# that a later file widens.
@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(("make_old", "steps"), _OLDER_SHAPES)
async def test_a_replay_over_a_migrated_database_changes_no_catalog(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
    make_old: Callable[[Conn], Awaitable[None]],
    steps: tuple[str, ...],
) -> None:
    """The files a database of the older shape was migrated by, run again, change nothing."""
    conn = pglite_rollback_conn
    await make_old(conn)
    await _migrate(conn, *steps)

    await _migrate(conn, *steps)

    assert await _catalog_names_aside(conn) == fresh_install


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_replayed_066_changes_no_catalog(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    conn = pglite_rollback_conn

    await _migrate(conn)

    assert await _catalog_names_aside(conn) == fresh_install


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_066_keeps_a_065_databases_rows_and_takes_a_group(
    pglite_rollback_conn: Conn,
) -> None:
    """An Issue and its ``created`` change, as a 065 database holds them, stay."""
    conn = pglite_rollback_conn
    await _make_access_group_old(conn)
    issue = await _old_issue(conn)

    await conn.execute(_MIGRATION_066)

    kept = await conn.fetchval("SELECT title FROM inquiries WHERE id = $1", issue)
    group = await conn.fetchval(
        "INSERT INTO inquiries (id, kind, seq, status, account, title, "
        "accessgroup_read_group, accessgroup_write_group, accessgroup_system) "
        "VALUES ($1, 'AccessGroup', nextval('seq_accessgroup'), 'active', "
        "'tester@example.com', 'group', $1, $1, false) RETURNING seq",
        uuid.uuid4(),
    )
    assert (kept, group) == ("before", 1)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_048_gives_the_code_tables_the_baselines_names(
    pglite_rollback_conn: Conn,
) -> None:
    """A 047 database migrated by 048 gets both code tables as the build has them.

    Their columns, constraints and indexes equal the build's, by name too.
    """
    conn = pglite_rollback_conn
    tables = ("code_blobs", "code_snapshots")
    baseline = [await _table_shape(conn, table) for table in tables]
    await _make_code_store_old(conn)

    await conn.execute(load_sql("schema.048"))

    shapes = [await _table_shape(conn, table) for table in tables]
    assert all(shape[0] for shape in baseline), "the baseline lacks a code table"
    assert shapes == baseline


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_code_tables_check_owner_hash_size_and_files(
    pglite_db: PGliteEngine,
) -> None:
    """A blob's owner is a lowercase address, its hash 32 bytes, its size at most 1 MiB.

    A snapshot's owner is the same, and its files are one JSON object.
    """
    blob = (
        "INSERT INTO code_blobs (owner, sha256, size, data_zst) VALUES ($1, $2, $3, '')"
    )
    snapshot = (
        "INSERT INTO code_snapshots (record_id, owner, files, file_count, total_bytes) "
        "VALUES ($1, $2, $3, 0, 0)"
    )
    async with pglite_db.acquire() as conn:
        record = await conn.fetchval(
            "INSERT INTO inquiries (id, kind, seq, status, account, title) VALUES "
            "(gen_random_uuid(), 'Experiment', 1, 'active', 'a@x.y', 't') RETURNING id",
        )
        for owner, sha256, size in (
            ("Ada@x.y", bytes(32), 0),
            ("", bytes(32), 0),
            ("ada@x.y", bytes(31), 0),
            ("ada@x.y", bytes(32), 1_048_577),
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(blob, owner, sha256, size)
        await conn.execute(blob, "ada@x.y", bytes(32), 1_048_576)
        bad_files: tuple[tuple[str, object], ...] = (
            ("Ada@x.y", {}),
            ("ada@x.y", ["a.py"]),
        )
        for owner, files in bad_files:
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(snapshot, record, owner, files)
        await conn.execute(snapshot, record, "ada@x.y", {})


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_049_gives_a_host_the_owner_who_enrolled_it_last(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """A 048 database gains ``hosts.owner``, filled from the latest used enrollment.

    A host that never joined stays NULL. The catalog equals a fresh install's, and a
    replay keeps an owner already set.
    """
    conn = pglite_rollback_conn
    await _make_host_old(conn)
    await conn.execute(
        "ALTER TABLE machines DROP COLUMN owner, DROP COLUMN confirmed_at",
    )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.049.sql'")
    await conn.execute(
        "INSERT INTO machines (name, updated_by) VALUES "
        "('joined', 'x@y.z'), ('never', 'x@y.z')",
    )
    enroll = (
        "INSERT INTO machine_enrollments "
        "(machine_id, secret_sha256, created_by, expires_at, used_at) "
        "SELECT id, $1, $2, now(), now() - make_interval(mins => $3) "
        "FROM machines WHERE name = 'joined'"
    )
    await conn.execute(enroll, bytes(32), "old@x.y", 10)
    await conn.execute(enroll, bytes(32), "new@x.y", 1)

    await conn.execute(load_sql("schema.049"))
    owners = await conn.fetch(
        "SELECT name, owner, confirmed_at IS NOT NULL AS confirmed "
        "FROM machines ORDER BY name",
    )
    await conn.execute("UPDATE machines SET owner = 'kept@x.y'")
    await conn.execute(load_sql("schema.049"))
    kept = await conn.fetchval("SELECT DISTINCT owner FROM machines")
    await conn.execute(load_sql("schema.076"))
    migrated = await _catalog_names_aside(conn)

    assert migrated == fresh_install
    assert [(row["name"], row["owner"], row["confirmed"]) for row in owners] == [
        ("joined", "new@x.y", True),
        ("never", None, False),
    ]
    assert kept == "kept@x.y"


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_050_opens_every_staff_session_and_audits_the_move(
    pglite_rollback_conn: Conn,
) -> None:
    """A 049 database's ``staff`` sessions come out ``open``, each move logged.

    A ``private`` session stays hidden and an ``open`` one is untouched, so neither
    is logged. A replay moves nothing and logs nothing more.
    """
    conn = pglite_rollback_conn
    sessions = await _seed_audiences(conn)

    await conn.execute(load_sql("schema.050"))
    audiences = await conn.fetch(
        "SELECT id, agentsession_audience AS audience FROM inquiries "
        "WHERE id = ANY($1::uuid[])",
        list(sessions.values()),
    )
    logged = await conn.fetch(
        "SELECT subject_id, actor, reason, old_agentsession_audience AS old, "
        "new_agentsession_audience AS new FROM change_log "
        "WHERE kind = 'agentsession_audience'",
    )
    await conn.execute(load_sql("schema.050"))
    replayed = await conn.fetchval(
        "SELECT count(*) FROM change_log WHERE kind = 'agentsession_audience'",
    )

    assert {row["id"]: row["audience"] for row in audiences} == {
        sessions["staff"]: "open",
        sessions["private"]: "private",
        sessions["open"]: "open",
    }
    assert [tuple(row) for row in logged] == [
        (
            sessions["staff"],
            "schema.050",
            "campaign transcripts opened to every reader",
            "staff",
            "open",
        ),
    ]
    assert replayed == 1


async def _seed_audiences(conn: Conn) -> dict[str, uuid.UUID]:
    """Insert one session per audience, as 049 left them; return their ids."""
    sessions = {audience: uuid.uuid4() for audience in ("staff", "private", "open")}
    for audience, session_id in sessions.items():
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "agentsession_audience) "
            "VALUES ($1, 'AgentSession', nextval('seq_agentsession'), 'active', "
            "'campaign@service.invalid', 'lead', $2)",
            session_id,
            audience,
        )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.050.sql'")
    return sessions


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_051_gives_a_part_the_key_that_opened_it(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """A 050 database's manifests gain ``opened_by_api_key_id``, NULL for each one held.

    The catalog equals a fresh install's, and a replay keeps a key already stamped.
    """
    conn = pglite_rollback_conn
    session_id, key = uuid.uuid4(), uuid.uuid4()
    await conn.execute("ALTER TABLE session_manifests DROP COLUMN opened_by_api_key_id")
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.051.sql'")
    await conn.execute(
        "INSERT INTO inquiries (id, kind, seq, status, account, title, "
        "agentsession_audience) VALUES ($1, 'AgentSession', "
        "nextval('seq_agentsession'), 'active', 'a@x.y', 't', 'open')",
        session_id,
    )
    await conn.execute(
        "INSERT INTO session_manifests "
        "(session_id, part, name, metadata, ir_id, format, records) "
        "VALUES ($1, 0, 'held.jsonl', '{}'::json, $1, 'claude', 0)",
        session_id,
    )

    await conn.execute(load_sql("schema.051"))
    migrated = await _catalog_names_aside(conn)
    held = await conn.fetchval(
        "SELECT opened_by_api_key_id FROM session_manifests WHERE session_id = $1",
        session_id,
    )
    await conn.execute(
        "UPDATE session_manifests SET opened_by_api_key_id = $2 WHERE session_id = $1",
        session_id,
        key,
    )
    await conn.execute(load_sql("schema.051"))
    kept = await conn.fetchval(
        "SELECT opened_by_api_key_id FROM session_manifests WHERE session_id = $1",
        session_id,
    )

    assert migrated == fresh_install
    assert held is None
    assert kept == key


_KEPT_USER = uuid.UUID(int=0x5901)
_NAMED_USER = uuid.UUID(int=0x5902)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_059_makes_scratch_the_default_and_promotes_a_renamed_one(
    pglite_rollback_conn: Conn,
) -> None:
    """A 058 database's Scratch comes out the default, "Untitled workspace".

    A Scratch someone renamed was named, so it is promoted as a rename now promotes:
    it keeps its title, loses the mark, and keeps its canvases in no workspace. Each
    change is logged, the re-titled Scratch loses the embedding of its old title, and a
    replay changes nothing.
    """
    conn = pglite_rollback_conn
    ids = await _seed_scratches(conn)
    embedded_before = await _same_embedding(conn, ids["kept"], ids["reference"])

    await conn.execute(load_sql("schema.059"))
    workspaces = await _workspace_marks(conn, ids)
    canvases = await _canvas_workspaces(conn)
    kept_embedded = await conn.fetchval(
        "SELECT count(*) FROM inquiry_embeddings WHERE inquiry_id = $1",
        ids["kept"],
    )
    logged = await conn.fetch(
        "SELECT subject_id, kind, old_title, new_title, old_labels, new_labels "
        "FROM change_log WHERE actor = 'schema.059' ORDER BY kind DESC",
    )
    await conn.execute(load_sql("schema.059"))
    replayed = await conn.fetchval(
        "SELECT count(*) FROM change_log WHERE actor = 'schema.059'",
    )

    assert workspaces == {
        "kept": ("Untitled workspace", ["workspace", "scratch"]),
        "named": ("Inbox", ["workspace"]),
        "ordinary": ("Scratch", ["workspace"]),
    }
    assert canvases == {
        ids["kept_loose"]: None,
        ids["named_loose"]: str(ids["named"]),
        ids["named_placed"]: str(ids["reference"]),
    }
    assert (embedded_before, kept_embedded) == (False, 0)
    assert [tuple(row) for row in logged] == [
        (ids["kept"], "title", "Scratch", "Untitled workspace", None, None),
        (ids["named"], "labels", None, None, ["workspace", "scratch"], ["workspace"]),
    ]
    assert replayed == len(logged)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_default_workspace_rollback_puts_scratch_back(
    pglite_rollback_conn: Conn,
) -> None:
    """The operator's rollback returns each untitled default to Scratch, shown.

    The Scratch the migration promoted is marked again; a later default that is not a
    person's first stays as the old build would list it. Startup never runs the
    rollback; it unrecords 059, so the next boot migrates again.
    """
    conn = pglite_rollback_conn
    ids = await _seed_scratches(conn)
    await conn.execute(load_sql("schema.059"))
    ids["later"] = await _workspace(
        conn,
        email="named@x.y",
        title="Untitled workspace 2",
        labels=["workspace", "scratch"],
    )
    await conn.execute(
        "UPDATE users SET preferences = jsonb_build_object('workspaces', "
        "jsonb_build_object('hidden', jsonb_build_array($2::text, $3::text))) "
        "WHERE id = $1",
        _KEPT_USER,
        str(ids["kept"]),
        str(ids["ordinary"]),
    )
    # Within the test's own transaction, as the operator runs it within one.
    await conn.execute(load_sql("default_workspace_down"))
    rolled = await _workspace_marks(conn, ids)
    hidden = await conn.fetchval(
        "SELECT preferences->'workspaces'->'hidden' FROM users WHERE id = $1",
        _KEPT_USER,
    )
    ledger = await conn.fetchval(
        "SELECT count(*) FROM applied_migrations WHERE name = 'schema.059.sql'",
    )
    await conn.execute(load_sql("schema.059"))
    again = await _workspace_marks(conn, ids)

    assert rolled == {
        "kept": ("Scratch", ["workspace", "scratch"]),
        "named": ("Inbox", ["workspace", "scratch"]),
        "ordinary": ("Scratch", ["workspace"]),
        "later": ("Untitled workspace 2", ["workspace", "scratch"]),
    }
    assert from_plain(hidden, list[str]) == [str(ids["ordinary"])]
    assert ledger == 0
    assert again == {
        "kept": ("Untitled workspace", ["workspace", "scratch"]),
        "named": ("Inbox", ["workspace"]),
        "ordinary": ("Scratch", ["workspace"]),
        "later": ("Untitled workspace 2", ["workspace", "scratch"]),
    }
    assert "default_workspace_down.sql" not in {name for name, _ in schema_migrations()}


_TAB_USER = uuid.UUID(int=0x6501)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_065_leaves_a_tab_bar_the_new_build_reads(
    pglite_rollback_conn: Conn,
) -> None:
    """Runs close, a hidden default folds into its canvases, pins fold into the order.

    A ``unnamed-workstream#N`` canvas is numbered on past its owner's highest
    ``unnamed-canvas#N``, oldest first; a run's canvas that holds a chat stays open.
    A replay changes nothing.
    """
    conn = pglite_rollback_conn
    ids = await _seed_tab_bar(conn)

    await conn.execute(load_sql("schema.065"))
    canvases = await _canvas_tabs(conn)
    bar = await _bar(conn)
    await conn.execute(load_sql("schema.065"))
    replayed = (await _canvas_tabs(conn), await _bar(conn))

    assert canvases == {
        ids["run"]: ("Agent claude", True),
        ids["run_chat"]: ("chat run", False),
        ids["loose"]: ("loose", True),
        ids["in_default"]: ("in default", True),
        ids["named"]: ("unnamed-canvas#2", False),
        ids["legacy_old"]: ("unnamed-canvas#3", False),
        ids["legacy_new"]: ("unnamed-canvas#4", False),
    }
    assert bar == {
        "order": [str(ids[name]) for name in ("beta", "gamma", "alpha")],
        "hidden": [str(ids["closed"])],
        "last_canvas": {},
    }
    assert stored_preferences({"workspaces": bar}).workspaces.order == bar["order"]
    assert replayed == (canvases, bar)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_the_tab_groups_rollback_leaves_a_bar_the_old_build_reads(
    pglite_rollback_conn: Conn,
) -> None:
    """Colours, expanded groups and tab order go; pins come back empty; 065 reruns."""
    conn = pglite_rollback_conn
    _ = await _seed_tab_bar(conn)
    await conn.execute(load_sql("schema.065"))
    await conn.execute(
        "UPDATE users SET preferences = jsonb_set(preferences, '{workspaces}', "
        "preferences->'workspaces' || jsonb_build_object('colors', "
        "jsonb_build_object('g', 'red'), 'expanded', jsonb_build_array('g'), "
        "'tabs', jsonb_build_array('t'))) WHERE id = $1",
        _TAB_USER,
    )
    migrated = await _bar(conn)
    # Within the test's own transaction, as the operator runs it within one.
    await conn.execute(load_sql("tab_groups_down"))
    rolled = await _bar(conn)
    ledger = await conn.fetchval(
        "SELECT count(*) FROM applied_migrations WHERE name = 'schema.065.sql'",
    )

    assert rolled == {
        "order": migrated["order"],
        "hidden": migrated["hidden"],
        "last_canvas": {},
        "pinned": [],
    }
    assert ledger == 0
    assert "tab_groups_down.sql" not in {name for name, _ in schema_migrations()}


# The decoys are a workspace titled Scratch without the mark and one titled "Untitled
# workspace", whose embedding a re-titled Scratch must come to share.
async def _seed_scratches(conn: Conn) -> dict[str, uuid.UUID]:
    """Make two people's Scratch as a 058 server left it, one renamed, and decoys."""
    for user_id, email in ((_KEPT_USER, "kept@x.y"), (_NAMED_USER, "named@x.y")):
        await conn.execute(
            "INSERT INTO users (id, email, name, role, status) "
            "VALUES ($1, $2, 'Person', 'writer', 'active')",
            user_id,
            email,
        )
    ids = {
        name: await _workspace(conn, email=email, title=title, labels=labels)
        for name, email, title, labels in (
            ("kept", "kept@x.y", "Scratch", ["workspace", "scratch"]),
            ("named", "named@x.y", "Inbox", ["workspace", "scratch"]),
            ("ordinary", "kept@x.y", "Scratch", ["workspace"]),
            ("reference", "named@x.y", "Untitled workspace", ["workspace"]),
        )
    }
    for name, user_id, metadata in (
        ("kept_loose", _KEPT_USER, {"name": "kept-loose"}),
        ("named_loose", _NAMED_USER, {"name": "named-loose"}),
        (
            "named_placed",
            _NAMED_USER,
            {"name": "named-placed", "workspace_id": str(ids["reference"])},
        ),
    ):
        ids[name] = uuid.uuid4()
        await conn.execute(
            "INSERT INTO visual_canvases (id, user_id, metadata, state) "
            "VALUES ($1, $2, $3, $4)",
            ids[name],
            user_id,
            metadata,
            {"visuals": []},
        )
    return ids


async def _workspace(
    conn: Conn,
    *,
    email: str,
    title: str,
    labels: list[str],
) -> uuid.UUID:
    """File one of ``email``'s own active Issues and embed its title."""
    workspace = uuid.uuid4()
    await insert_inquiry(
        conn,
        workspace,
        "Issue",
        status="active",
        values={
            "title": title,
            "account": email,
            "owner": email,
            "labels": labels,
            "subscribers": (),
        },
    )
    await _embed_title(conn, workspace, title)
    return workspace


async def _workspace_marks(
    conn: Conn,
    ids: Mapping[str, uuid.UUID],
) -> dict[str, tuple[str, list[str]]]:
    """Read the title and labels of each seeded workspace, by its seed name."""
    names = {
        ids[name]: name
        for name in ("kept", "named", "ordinary", "later")
        if name in ids
    }
    rows = await conn.fetch(
        "SELECT id, title, labels FROM inquiries WHERE id = ANY($1::uuid[])",
        list(names),
    )
    return {
        names[from_plain(row["id"], uuid.UUID)]: (
            from_plain(row["title"], str),
            from_plain(row["labels"], list[str]),
        )
        for row in rows
    }


async def _canvas_workspaces(conn: Conn) -> dict[uuid.UUID, str | None]:
    """Read every canvas's stored workspace id."""
    rows = await conn.fetch(
        "SELECT id, metadata->>'workspace_id' AS workspace FROM visual_canvases",
    )
    return {
        from_plain(row["id"], uuid.UUID): from_plain(
            row["workspace"],
            str,
            default=None,
        )
        for row in rows
    }


# A 064 bar: the default and one group hidden, one pin in the saved order and one
# not, and canvases of every kind 065 touches or leaves.
async def _seed_tab_bar(conn: Conn) -> dict[str, uuid.UUID]:
    """Make one person's workspaces, bar and canvases as a 064 server left them."""
    email = "tabs@x.y"
    ids = {
        name: await _workspace(conn, email=email, title=name, labels=labels)
        for name, labels in (
            ("default", ["workspace", "scratch"]),
            ("alpha", ["workspace"]),
            ("beta", ["workspace"]),
            ("gamma", ["workspace"]),
            ("closed", ["workspace"]),
        )
    }
    bar: dict[str, list[str] | dict[str, str]] = {
        "order": [str(ids["alpha"]), str(ids["beta"])],
        "pinned": [str(ids["gamma"]), str(ids["beta"])],
        "hidden": [str(ids["default"]), str(ids["closed"])],
        "last_canvas": {},
    }
    alpha = str(ids["alpha"])
    await conn.execute(
        "INSERT INTO users (id, email, name, role, status, preferences) "
        "VALUES ($1, $2, 'Person', 'writer', 'active', $3)",
        _TAB_USER,
        email,
        {"workspaces": bar},
    )
    for day, (name, metadata) in enumerate(
        (
            (
                "run",
                {
                    "name": "Agent claude",
                    "session_id": str(uuid.uuid4()),
                    "workspace_id": alpha,
                },
            ),
            (
                "run_chat",
                {
                    "name": "chat run",
                    "session_id": str(uuid.uuid4()),
                    "conversation_id": str(uuid.uuid4()),
                    "workspace_id": alpha,
                },
            ),
            ("loose", {"name": "loose"}),
            ("in_default", {"name": "in default", "workspace_id": str(ids["default"])}),
            ("named", {"name": "unnamed-canvas#2", "workspace_id": alpha}),
            ("legacy_old", {"name": "unnamed-workstream#9", "workspace_id": alpha}),
            ("legacy_new", {"name": "unnamed-workstream#1", "workspace_id": alpha}),
        ),
        start=1,
    ):
        ids[name] = uuid.uuid4()
        await conn.execute(
            "INSERT INTO visual_canvases (id, user_id, metadata, state, created_at) "
            "VALUES ($1, $2, $3, $4, $5)",
            ids[name],
            _TAB_USER,
            metadata,
            {"visuals": []},
            datetime(2026, 10, day, tzinfo=UTC),
        )
    return ids


async def _canvas_tabs(conn: Conn) -> dict[uuid.UUID, tuple[str, bool]]:
    """Read every canvas's name and whether it is closed."""
    rows = await conn.fetch(
        "SELECT id, metadata->>'name' AS name, "
        "coalesce((metadata->>'hidden')::boolean, FALSE) AS hidden FROM visual_canvases",
    )
    return {
        from_plain(row["id"], uuid.UUID): (
            from_plain(row["name"], str),
            from_plain(row["hidden"], bool),
        )
        for row in rows
    }


async def _bar(conn: Conn) -> dict[str, list[str] | dict[str, str]]:
    """Read the seeded person's stored workspaces preference."""
    return from_plain(
        await conn.fetchval(
            "SELECT preferences->'workspaces' FROM users WHERE id = $1",
            _TAB_USER,
        ),
        dict[str, list[str] | dict[str, str]],
    )


_CHAT_USER = uuid.UUID(int=0x7901)


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_079_places_each_chat_in_its_canvas_workspace(
    pglite_rollback_conn: Conn,
) -> None:
    """079, once or twice, places each unplaced chat as a start would place it.

    A chat on a canvas in a workspace goes there, and one on a loose canvas to the
    default; each is labelled with its canvas. A placed chat, a run that is no chat,
    and another account's session under a chat's id stay as they were.
    """
    conn = pglite_rollback_conn
    ids = await _seed_chats(conn)

    await conn.execute(load_sql("schema.079"))
    await conn.execute(load_sql("schema.079"))

    assert await _placements(conn, ids) == {
        "held": ([ids["home"]], ["science-chat", f"canvas:{ids['home_canvas']}"]),
        "loose": ([ids["default"]], ["science-chat", f"canvas:{ids['loose_canvas']}"]),
        "placed": ([ids["home"]], ["science-chat", f"canvas:{ids['placed_canvas']}"]),
        "run": ([], []),
        "foreign": ([], ["science-chat"]),
    }


async def _seed_chats(conn: Conn) -> dict[str, uuid.UUID]:
    """Make one person's workspaces, canvases and chats as a 078 server left them."""
    await conn.execute(
        "INSERT INTO users (id, email, name, role, status) "
        "VALUES ($1, 'ada@x.y', 'Ada', 'writer', 'active')",
        _CHAT_USER,
    )
    ids = {
        "home": await _workspace(
            conn,
            email="ada@x.y",
            title="Home",
            labels=["workspace"],
        ),
        "default": await _workspace(
            conn,
            email="ada@x.y",
            title="Untitled workspace",
            labels=["workspace", "scratch"],
        ),
    }
    chats = {name: uuid.uuid4() for name in ("held", "loose", "placed")}
    for name, chat, workspace in (
        ("home", chats["held"], ids["home"]),
        ("loose", chats["loose"], None),
        ("placed", chats["placed"], None),
    ):
        ids[f"{name}_canvas"] = uuid.uuid4()
        await conn.execute(
            "INSERT INTO visual_canvases (id, user_id, metadata, state) "
            "VALUES ($1, $2, $3, $4)",
            ids[f"{name}_canvas"],
            _CHAT_USER,
            {"name": name, "conversation_id": str(chat)}
            | ({} if workspace is None else {"workspace_id": str(workspace)}),
            {"visuals": []},
        )
    for name, account, cli, labels in (
        ("held", "ada@x.y", f"chat:{chats['held']}", ["science-chat"]),
        ("loose", "ada@x.y", f"chat:{chats['loose']}", ["science-chat"]),
        (
            "placed",
            "ada@x.y",
            f"chat:{chats['placed']}",
            ["science-chat", f"canvas:{ids['placed_canvas']}"],
        ),
        ("run", "ada@x.y", "codex-1", list[str]()),
        ("foreign", "bea@x.y", f"chat:{chats['held']}", ["science-chat"]),
    ):
        ids[name] = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, labels, "
            "agentsession_audience, agentsession_cli_session_id) VALUES ($1, "
            "'AgentSession', nextval('seq_agentsession'), 'active', $2, "
            "'Science chat', $3, 'open', $4)",
            ids[name],
            account,
            labels,
            cli,
        )
    await conn.execute(
        "INSERT INTO edges (from_id, from_kind, to_id, to_kind, edge_kind) "
        "VALUES ($1, 'AgentSession', $2, 'Issue', 'produced_by')",
        ids["placed"],
        ids["home"],
    )
    return ids


async def _placements(
    conn: Conn,
    ids: Mapping[str, uuid.UUID],
) -> dict[str, tuple[list[uuid.UUID], list[str]]]:
    """Read each seeded session's workspace edges and labels, by its seed name."""
    placements: dict[str, tuple[list[uuid.UUID], list[str]]] = {}
    for name in ("held", "loose", "placed", "run", "foreign"):
        edges = await conn.fetch(
            "SELECT to_id FROM edges WHERE from_id = $1 AND edge_kind = 'produced_by' "
            "ORDER BY to_id",
            ids[name],
        )
        labels = await conn.fetchval(
            "SELECT coalesce(labels, ARRAY[]::text[]) FROM inquiries WHERE id = $1",
            ids[name],
        )
        placements[name] = (
            [from_plain(row["to_id"], uuid.UUID) for row in edges],
            from_plain(labels, list[str]),
        )
    return placements


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_080_matches_a_fresh_schema(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """A 079 database migrated by 080, once or twice, has a fresh install's catalog.

    The catalog holds no trigger or function, so their definitions are compared too.
    """
    conn = pglite_rollback_conn
    stamps = await _stamps(conn)
    assert len(stamps) == 6, "the baseline lacks a stamp trigger or function"
    await conn.execute(
        "DROP TRIGGER inquiries_stamp_change ON inquiries; "
        "DROP TRIGGER edges_stamp_owner_insert ON edges; "
        "DROP TRIGGER edges_stamp_owner_delete ON edges; "
        "DROP TRIGGER edges_stamp_owner_update ON edges; "
        "DROP FUNCTION inquiries_stamp_change(); DROP FUNCTION edges_stamp_owner(); "
        "DROP INDEX idx_inquiries_search; DROP INDEX idx_edges_note_search; "
        "ALTER TABLE inquiries DROP COLUMN changed_xid",
    )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.080.sql'")
    assert await _catalog_names_aside(conn) != fresh_install

    await conn.execute(load_sql("schema.080"))
    await conn.execute(load_sql("schema.080"))

    assert await _catalog_names_aside(conn) == fresh_install
    assert await _stamps(conn) == stamps


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_081_drops_the_old_embedding_tables_a_fresh_install_lacks(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """081 drops the old engine's four tables, rows and all, and runs again as a no-op.

    Bootstrap builds the baseline, which has none of them. This builds them as an
    upgraded database still holds them, with a row each, then replays ``schema.081``.
    """
    conn = pglite_rollback_conn
    await conn.execute(load_sql("embedding_tables_down"))
    issue = await _stamped_issue(conn, "embedded")
    await _embed_title(conn, issue, "embedded")
    await conn.execute(
        "INSERT INTO session_embeddings (session_id, part, idx, field, mapper, model, "
        "embedding, text_md5) VALUES ($1, 0, 0, 'content', 'm', 'retired', "
        "'[1,0]'::halfvec, 'md5')",
        issue,
    )
    await conn.execute(
        "INSERT INTO session_index_state (session_id, part, idx, mapper, model, "
        "text_md5) VALUES ($1, 0, 0, 'm', 'retired', 'md5')",
        issue,
    )
    await conn.execute(
        "INSERT INTO session_index_cursor (mapper, model, snapshot) "
        "VALUES ('m', 'retired', pg_current_snapshot())",
    )
    assert await _catalog_names_aside(conn) != fresh_install

    await conn.execute(load_sql("schema.081"))
    await conn.execute(load_sql("schema.081"))

    assert await _catalog_names_aside(conn) == fresh_install
    assert "embedding_tables_down.sql" not in {name for name, _ in schema_migrations()}


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_082_matches_a_fresh_schema(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """A 081 database migrated by 082, once or twice, has a fresh install's catalog."""
    conn = pglite_rollback_conn
    await conn.execute(
        "DROP INDEX idx_inquiries_agentsession_cli_session_id, "
        "idx_inquiries_science_chat_sessions, idx_science_chat_shares_email",
    )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.082.sql'")
    assert await _catalog_names_aside(conn) != fresh_install

    await conn.execute(load_sql("schema.082"))
    await conn.execute(load_sql("schema.082"))

    assert await _catalog_names_aside(conn) == fresh_install


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_083_matches_a_fresh_schema(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """A 082 database migrated by 083, once or twice, has a fresh install's catalog."""
    conn = pglite_rollback_conn
    await conn.execute("DROP INDEX idx_change_log_work_key_created")
    await conn.execute(
        "ALTER TABLE change_log RESET ("
        "autovacuum_analyze_scale_factor, autovacuum_analyze_threshold, "
        "autovacuum_vacuum_insert_scale_factor, autovacuum_vacuum_insert_threshold)",
    )
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.083.sql'")
    assert await _catalog_names_aside(conn) != fresh_install

    await conn.execute(load_sql("schema.083"))
    await conn.execute(load_sql("schema.083"))

    assert await _catalog_names_aside(conn) == fresh_install
    reloptions = from_plain(
        await conn.fetchval(
            "SELECT reloptions FROM pg_class WHERE relname = 'change_log'",
        ),
        list[str],
    )
    assert set(reloptions) >= {
        "autovacuum_analyze_scale_factor=0",
        "autovacuum_analyze_threshold=50000",
        "autovacuum_vacuum_insert_scale_factor=0",
        "autovacuum_vacuum_insert_threshold=200000",
    }


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_migration_086_matches_a_fresh_schema_and_fills_each_sessions_last_turn(
    pglite_rollback_conn: Conn,
    fresh_install: list[str],
) -> None:
    """An 085 database migrated by 086, once or twice, has a fresh install's catalog.

    Its triggers and their function are compared too, which the catalog holds none of,
    and a session it held before has the last turn its records say.
    """
    conn = pglite_rollback_conn
    refreshers = await _last_turn_refreshers(conn)
    assert len(refreshers) == 4, "the baseline lacks a last-turn trigger or function"
    await conn.execute(_UNDO_086)
    await conn.execute("DELETE FROM applied_migrations WHERE name = 'schema.086.sql'")
    assert await _catalog_names_aside(conn) != fresh_install
    said = datetime(2026, 11, 30, 9, tzinfo=UTC)
    session = await _session_with_a_turn(conn, said=said)

    await conn.execute(load_sql("schema.086"))
    await conn.execute(load_sql("schema.086"))

    assert await _catalog_names_aside(conn) == fresh_install
    assert await _last_turn_refreshers(conn) == refreshers
    assert (
        await conn.fetchval("SELECT last_turn_at FROM inquiries WHERE id = $1", session)
        == said
    )


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_a_boot_runs_086_on_an_085_database_and_records_it(
    store: Store,
    fresh_install: list[str],
) -> None:
    """Bootstrap, as a stack host boots, takes an 085 database to a fresh catalog.

    The ledger row 086 lacked comes back; a session it held is backfilled.
    """
    async with store.engine.acquire() as conn:
        refreshers = await _last_turn_refreshers(conn)
        await conn.execute(_UNDO_086)
        await conn.execute(
            "DELETE FROM applied_migrations WHERE name = 'schema.086.sql'",
        )
        said = datetime(2026, 11, 30, 9, tzinfo=UTC)
        session = await _session_with_a_turn(conn, said=said)

    await store.bootstrap()

    async with store.engine.acquire() as conn:
        assert await _catalog_names_aside(conn) == fresh_install
        assert await _last_turn_refreshers(conn) == refreshers
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM applied_migrations WHERE name = 'schema.086.sql'",
            )
            == 1
        )
        assert (
            await conn.fetchval(
                "SELECT last_turn_at FROM inquiries WHERE id = $1",
                session,
            )
            == said
        )


_UNDO_086: Final = (
    "DROP TRIGGER session_records_last_turn ON session_records; "
    "DROP TRIGGER session_manifests_insert_last_turn ON session_manifests; "
    "DROP TRIGGER session_manifests_update_last_turn ON session_manifests; "
    "DROP FUNCTION session_last_turn_refresh(); "
    "DROP INDEX idx_inquiries_session_activity, idx_session_records_goals; "
    "ALTER TABLE inquiries DROP COLUMN last_turn_at"
)
"""Take away what 086 adds, as an 085 database lacks it."""


async def _last_turn_refreshers(conn: Conn) -> set[str]:
    """Return the definitions of 086's triggers and their function."""
    rows = await conn.fetch(
        "SELECT pg_get_triggerdef(oid) AS def FROM pg_trigger "
        "WHERE tgname LIKE '%last_turn' UNION ALL SELECT pg_get_functiondef(oid) "
        "FROM pg_proc WHERE proname = 'session_last_turn_refresh'",
    )
    return {from_plain(row["def"], str) for row in rows}


async def _session_with_a_turn(conn: Conn, *, said: datetime) -> uuid.UUID:
    """Insert a session whose one live record is an answer given at ``said``."""
    session = from_plain(
        await conn.fetchval(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "agentsession_audience) VALUES (gen_random_uuid(), 'AgentSession', "
            "nextval('seq_agentsession'), 'active', 'tester@example.com', 's', 'open') "
            "RETURNING id",
        ),
        uuid.UUID,
    )
    await conn.execute(
        "INSERT INTO session_manifests (session_id, part, name, metadata, ir_id, "
        "format, records) VALUES ($1, 0, 's.jsonl', '{}', gen_random_uuid(), "
        "'claude', 1)",
        session,
    )
    await conn.execute(
        "INSERT INTO session_records (session_id, part, idx, kind, timestamp, payload) "
        "VALUES ($1, 0, 0, 'AssistantMessage', $2, '{}')",
        session,
        said,
    )
    return session


async def _stamps(conn: Conn) -> set[str]:
    """Return the definitions of 080's triggers and their functions."""
    rows = await conn.fetch(
        "SELECT pg_get_triggerdef(oid) AS def FROM pg_trigger "
        "WHERE tgrelid IN ('inquiries'::regclass, 'edges'::regclass) "
        "AND NOT tgisinternal UNION ALL SELECT pg_get_functiondef(oid) FROM pg_proc "
        "WHERE proname IN ('inquiries_stamp_change', 'edges_stamp_owner')",
    )
    return {from_plain(row["def"], str) for row in rows}


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_an_inquiry_is_stamped_by_its_text_columns_alone(
    integ_store: Store,
) -> None:
    """An insert stamps; a change of status or of a text to itself keeps the stamp.

    Each statement commits on its own, so each stamp is its writer's transaction.
    """
    async with integ_store.engine.acquire() as conn:
        issue = await _stamped_issue(conn, "said")
        inserted = await _stamp(conn, issue)
        await conn.execute(
            "UPDATE inquiries SET status = 'complete', title = title WHERE id = $1",
            issue,
        )
        kept = await _stamp(conn, issue)
        async with tx(conn):
            await conn.execute(
                "UPDATE inquiries SET description = 'said again' WHERE id = $1",
                issue,
            )
            writer = await conn.fetchval("SELECT pg_current_xact_id()::text")
            restamped = await _stamp(conn, issue)

    assert inserted is not None
    assert kept == inserted
    assert restamped == writer != inserted


@pytest.mark.db_pglite
@pytest.mark.asyncio(loop_scope="session")
async def test_an_edge_write_without_a_note_stamps_nothing(integ_store: Store) -> None:
    """Only an edge write that adds, changes or removes a note stamps its owner.

    Each statement commits on its own, so each stamp is its writer's transaction.
    """
    update = "UPDATE edges SET priority = 1 WHERE from_id = $1 AND to_id = $2"
    delete = "DELETE FROM edges WHERE from_id = $1 AND to_id = $2"
    async with integ_store.engine.acquire() as conn:
        owner = await _stamped_issue(conn, "owner")
        target = await _stamped_issue(conn, "target")
        inserted = await _stamp(conn, owner)
        for statement in (
            (
                "INSERT INTO edges (from_id, from_kind, to_id, to_kind, edge_kind) "
                "VALUES ($1, 'Issue', $2, 'Issue', 'narrows')"
            ),
            update,
            delete,
        ):
            await conn.execute(statement, owner, target)
        unnoted = await _stamp(conn, owner)
        noted: list[bool] = []
        for statement in (
            (
                "INSERT INTO edges (from_id, from_kind, to_id, to_kind, edge_kind, note) "
                "VALUES ($1, 'Issue', $2, 'Issue', 'narrows', 'why')"
            ),
            update,
            "UPDATE edges SET note = 'why not' WHERE from_id = $1 AND to_id = $2",
            delete,
        ):
            async with tx(conn):
                await conn.execute(statement, owner, target)
                writer = await conn.fetchval("SELECT pg_current_xact_id()::text")
                noted.append(await _stamp(conn, owner) == writer)

    assert unnoted == inserted
    assert noted == [True, False, True, True]


async def _stamped_issue(conn: Conn, description: str) -> uuid.UUID:
    """Insert an Issue with ``description``; return its id."""
    return from_plain(
        await conn.fetchval(
            "INSERT INTO inquiries (id, kind, seq, status, account, title, "
            "description) VALUES (gen_random_uuid(), 'Issue', nextval('seq_issue'), "
            "'active', 'tester@example.com', 't', $1) RETURNING id",
            description,
        ),
        uuid.UUID,
    )


async def _stamp(conn: Conn, inquiry_id: uuid.UUID) -> object:
    """Return the inquiry's change stamp as text."""
    return await conn.fetchval(
        "SELECT changed_xid::text FROM inquiries WHERE id = $1",
        inquiry_id,
    )


# A database older than 081 holds the old title vectors' table; the build does not.
async def _embed_title(conn: Conn, inquiry_id: uuid.UUID, title: str) -> None:
    """Store ``title``'s hash vector as the inquiry's embedding."""
    await conn.execute(load_sql("embedding_tables_down"))
    embedder = HashEmbedder(dim=384)
    await conn.execute(
        "INSERT INTO inquiry_embeddings (inquiry_id, model, embedding) "
        "VALUES ($1, $2, $3::vector)",
        inquiry_id,
        embedder.name,
        vec_to_text(await embedder.embed_query(title)),
    )


async def _same_embedding(conn: Conn, first: uuid.UUID, second: uuid.UUID) -> bool:
    """Say whether two inquiries hold the same embedding, as equal titles do."""
    return from_plain(
        await conn.fetchval(
            "SELECT a.embedding::text = b.embedding::text "
            "FROM inquiry_embeddings AS a JOIN inquiry_embeddings AS b "
            "ON a.model = b.model WHERE a.inquiry_id = $1 AND b.inquiry_id = $2",
            first,
            second,
        ),
        bool,
    )


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
