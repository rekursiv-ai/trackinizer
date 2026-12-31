"""Tests for schema generation helpers."""

from __future__ import annotations

from dataclasses import fields, replace
from typing import Literal

import re

import pytest

from trackinizer.server import schema_gen
from trackinizer.server.schema_gen import (
    CHANGE_LOG_COLUMN_ORDER,
    SEQ_FOR_KIND,
    column_check_body,
    generate_edge_metadata_columns,
    generate_edge_metadata_mirror_new,
    generate_edge_metadata_mirror_old,
    generate_inquiry_kind_columns,
    quote_literal,
    substitute_schema_placeholders,
)
from trackinizer.server.sql import load_sql, schema_migrations
from trackinizer.types.change_log import Snapshot
from trackinizer.types.columns import ColumnSpec, column_specs
from trackinizer.types.inquiries import AccessGroup, AgentSession
from trackinizer.wire.audience import AUDIENCE_SHAPE


# Snapshot fields generated OUTSIDE ``CHANGE_LOG_COLUMN_ORDER``: the edge-metadata
# mirror (peer triple + edge_* columns) and the composite ``marginal_cost`` (its
# own ``marginal_cost_*`` columns). Every OTHER Snapshot field is an audited
# inquiry column and MUST appear in the order, or its old/new value is silently
# dropped from the change_log INSERT (the AgentSession audit-loss bug).
_NON_COLUMN_ORDER_SNAPSHOT_FIELDS = frozenset(
    {
        "peer_id",
        "peer_kind",
        "peer_edge_kind",
        "edge_priority",
        "edge_note",
        "edge_valence",
        "edge_labels",
        "marginal_cost",
    },
)


def test_change_log_column_order_covers_every_audited_snapshot_field() -> None:
    """Every audited ``Snapshot`` field is in ``CHANGE_LOG_COLUMN_ORDER``.

    The change_log INSERT (``Store.emit_change``) and the schema mirror columns
    both derive from this order. A ``Snapshot`` field missing here means the
    audit records a change kind but drops the old/new value -- exactly the
    AgentSession bug, where ``set_cli`` / ``set_rooms`` etc. logged an event
    with NULL mirrors. This pins coverage so a new audited field cannot be
    forgotten.
    """
    audited = {
        f.name
        for f in fields(Snapshot)
        if f.name not in _NON_COLUMN_ORDER_SNAPSHOT_FIELDS
    }
    missing = audited - set(CHANGE_LOG_COLUMN_ORDER)
    assert not missing, (
        f"Snapshot fields missing from CHANGE_LOG_COLUMN_ORDER (audit silently "
        f"drops their old/new value): {sorted(missing)}"
    )


class TestPureFunctions:
    def test_inquiry_kind_order_rejects_missing_builtin(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            schema_gen,
            "INQUIRY_KIND_ORDER",
            tuple(kind for kind in schema_gen.INQUIRY_KIND_ORDER if kind != "Artifact"),
        )
        with pytest.raises(
            AssertionError,
            match=r"INQUIRY_KIND_ORDER missing.*Artifact",
        ):
            generate_inquiry_kind_columns()

    def test_seq_for_kind_covers_every_kind(self) -> None:
        kinds = {
            "Artifact",
            "Experiment",
            "Paper",
            "Belief",
            "Issue",
            "CodeChange",
            "WebResult",
            "WebSearch",
            "AgentSession",
            "AccessGroup",
        }
        assert set(SEQ_FOR_KIND.keys()) == kinds


class TestSchema:
    def test_schema_has_expected_tables(self) -> None:
        sql = load_sql("schema")
        for table in ("inquiries", "edges", "change_log"):
            assert f"TABLE IF NOT EXISTS {table}" in sql

    def test_schema_allows_many_to_many_supersedes_edges(self) -> None:
        sql = load_sql("schema")
        assert "idx_edges_one_supersedes_out" not in sql
        assert "idx_edges_one_supersedes_in" not in sql
        assert "edge_kind = 'supersedes'" in sql

    def test_produced_by_check_admits_any_inquiry_endpoints(self) -> None:
        """The ``produced_by`` CHECK admits any-Inquiry endpoints.

        Provenance is ``Inquiry -> Inquiry`` (stored produced -> producer), so
        any inquiry can be the produced child. The rendered CHECK arm must gate
        both endpoints with ``IN (<every inquiry kind>)``.
        """
        sql = substitute_schema_placeholders(load_sql("schema"))
        arm = sql.split("edge_kind = 'produced_by'", 1)[1].split("OR", 1)[0]
        assert "from_kind IN (" in arm
        for kind in ("'Issue'", "'Belief'", "'Experiment'"):
            assert kind in arm

    def test_schema_has_per_kind_sequences(self) -> None:
        sql = substitute_schema_placeholders(load_sql("schema"))
        for kind in (
            "issue",
            "artifact",
            "experiment",
            "paper",
            "belief",
            "codechange",
            "webresult",
            "websearch",
        ):
            assert f"CREATE SEQUENCE IF NOT EXISTS seq_{kind}" in sql

    def test_schema_emits_issue_kind_cardinality_check(self) -> None:
        """``min_items=1`` on ``Issue.issue_kind`` propagates from ``ColumnSpec``.

        Metadata into both the per-kind ``inquiries`` CHECK and the matching
        ``change_log`` mirror, so empty ``issue_kind`` is rejected by the DB rather than
        by a racy application-layer precheck. ``cardinality`` (not ``array_length(col,
        1)``) because the latter returns NULL on empty arrays and CHECK treats NULL as
        pass.
        """
        sql = substitute_schema_placeholders(load_sql("schema"))
        assert "cardinality(issue_kind) >= 1" in sql
        assert "cardinality(old_issue_kind) >= 1" in sql
        assert "cardinality(new_issue_kind) >= 1" in sql

    def test_edge_metadata_columns_are_generated_from_edge_specs(self) -> None:
        columns = generate_edge_metadata_columns()
        assert "priority" in columns
        assert "INTEGER" in columns
        assert "note" in columns
        assert "note           TEXT" in columns
        assert "valence" in columns
        assert "DOUBLE PRECISION" in columns
        assert "labels" in columns
        assert "labels         TEXT[]" in columns
        assert "priority >= 0" in columns
        assert "edge_kind IN ('narrows', 'requires')" in columns
        assert "valence >= -1 AND valence <= 1" in columns

    def test_edge_metadata_mirrors_are_generated_from_edge_specs(self) -> None:
        old = generate_edge_metadata_mirror_old()
        new = generate_edge_metadata_mirror_new()
        assert "old_edge_priority INTEGER" in old
        assert "new_edge_priority INTEGER" in new
        assert "old_edge_priority >= 0" in old
        assert "new_edge_priority >= 0" in new
        assert "old_peer_edge_kind IN ('narrows', 'requires')" in old
        assert "new_peer_edge_kind IN ('narrows', 'requires')" in new
        sql = substitute_schema_placeholders(load_sql("schema"))
        assert "{edge_metadata_mirror" not in sql
        assert "old_edge_priority INTEGER" in sql
        assert "new_edge_priority INTEGER" in sql

    def test_canonical_schema_contains_folded_change_kinds(self) -> None:
        sql = substitute_schema_placeholders(load_sql("schema"))
        assert "'marginal_cost'" in sql
        assert "'edge_added'" in sql
        assert "'edge_removed'" in sql
        assert "'edge_annotation_changed'" in sql
        assert "'edge_changed'" not in sql

    def test_canonical_schema_contains_edge_priority_contract(self) -> None:
        sql = substitute_schema_placeholders(load_sql("schema"))
        assert "old_edge_priority INTEGER" in sql
        assert "new_edge_priority INTEGER" in sql
        assert "old_peer_edge_kind IN ('narrows', 'requires')" in sql
        assert "new_peer_edge_kind IN ('narrows', 'requires')" in sql
        assert "{edge_kinds}" not in sql
        assert "{inquiry_kinds}" not in sql

    def test_schema_migrations_are_the_reviewed_manifest(self) -> None:
        """The baseline plus every numbered migration, named explicitly.

        A manifest, not a bound: a migration reaches the deployed database on
        the next boot and can never be un-run, so adding one is a decision
        that gets recorded here rather than a file that appears unnoticed.

        Numbered from 019 because the deployed ``applied_migrations`` ledger
        already holds ``schema.018.sql`` -- the repo squashed to a bare
        baseline without resetting it, so a lower number reads as already
        applied and its tables would silently never be created.
        """
        migrations = list(dict(schema_migrations()))
        assert migrations == [
            "schema.sql",
            "schema.019.sql",
            "schema.020.sql",
            "schema.021.sql",
            "schema.022.sql",
            "schema.023.sql",
            "schema.024.sql",
            "schema.025.sql",
            "schema.026.sql",
            "schema.027.sql",
            "schema.028.sql",
            "schema.029.sql",
            "schema.030.sql",
            "schema.031.sql",
            "schema.032.sql",
            "schema.033.sql",
            "schema.034.sql",
            "schema.035.sql",
            "schema.036.sql",
            "schema.037.sql",
            "schema.038.sql",
            "schema.039.sql",
            "schema.040.sql",
            "schema.041.sql",
            "schema.042.sql",
            "schema.043.sql",
            "schema.044.sql",
            "schema.045.sql",
            "schema.046.sql",
            "schema.047.sql",
            "schema.048.sql",
            "schema.049.sql",
            "schema.050.sql",
            "schema.051.sql",
            "schema.052.sql",
            "schema.053.sql",
            "schema.054.sql",
            "schema.055.sql",
            "schema.056.sql",
            "schema.057.sql",
            "schema.058.sql",
            "schema.059.sql",
            "schema.060.sql",
            "schema.061.sql",
            "schema.062.sql",
            "schema.063.sql",
            "schema.064.sql",
            "schema.065.sql",
            "schema.066.sql",
            "schema.067.sql",
            "schema.068.sql",
            "schema.069.sql",
            "schema.070.sql",
            "schema.071.sql",
            "schema.072.sql",
            "schema.073.sql",
            "schema.074.sql",
            "schema.075.sql",
            "schema.076.sql",
            "schema.077.sql",
            "schema.078.sql",
            "schema.079.sql",
            "schema.080.sql",
            "schema.081.sql",
            "schema.082.sql",
            "schema.083.sql",
            "schema.084.sql",
            "schema.085.sql",
            "schema.086.sql",
            "schema.090.sql",
        ]

    def test_the_pin_check_spells_the_wire_shape(self) -> None:
        """The baseline and 040 check the shape ``wire/audience.py`` accepts."""
        for sql in (load_sql("schema"), load_sql("schema.040")):
            assert f"CHECK (open_into ~ '{AUDIENCE_SHAPE}')" in sql

    def test_migration_082_and_baseline_declare_chat_session_and_share_indexes(
        self,
    ) -> None:
        """The baseline and 082 both define the partial CLI/chat and share-email indexes."""
        for sql in (load_sql("schema"), load_sql("schema.082")):
            assert "idx_inquiries_agentsession_cli_session_id" in sql
            assert "idx_inquiries_science_chat_sessions" in sql
            assert "idx_science_chat_shares_email" in sql

    def test_migration_083_and_baseline_declare_worked_on_index_and_changelog_autovacuum(
        self,
    ) -> None:
        """The baseline and 083 both define the worked_on partial index and autovacuum options."""
        for sql in (load_sql("schema"), load_sql("schema.083")):
            assert "idx_change_log_work_key_created" in sql
            assert "autovacuum_analyze_threshold = 50000" in sql
        assert "idx_change_log_work_key_created" not in load_sql("schema.082")

    def test_migration_085_keeps_write_for_existing_shares_and_new_ones_read(
        self,
    ) -> None:
        """085 fills every existing share with write, then new shares read only."""
        statements = [
            line for line in load_sql("schema.085").splitlines() if line[:2] != "--"
        ]
        assert [line for line in statements if line] == [
            (
                "ALTER TABLE science_chat_shares ADD COLUMN IF NOT EXISTS writes BOOLEAN "
                "NOT NULL DEFAULT TRUE;"
            ),
            "ALTER TABLE science_chat_shares ALTER COLUMN writes SET DEFAULT FALSE;",
        ]
        assert "writes          BOOLEAN NOT NULL DEFAULT FALSE," in load_sql("schema")

    def test_the_session_audience_column_spells_the_wire_shape(self) -> None:
        """``types`` cannot import ``wire``, so the two spellings are compared here."""
        spec = column_specs(AgentSession)["audience"]
        assert spec.sql_check == f"audience ~ '{AUDIENCE_SHAPE}'"
        assert spec.required
        assert f"~ '{AUDIENCE_SHAPE}'" in load_sql("schema.041")
        assert f"agentsession_audience ~ '{AUDIENCE_SHAPE}'" in (
            generate_inquiry_kind_columns()
        )

    def test_canonical_schema_contains_artifact_audit_columns(self) -> None:
        sql = substitute_schema_placeholders(load_sql("schema"))
        assert "old_codechange_sha TEXT" in sql
        assert "new_codechange_sha TEXT" in sql
        assert "old_webresult_url TEXT" in sql
        assert "new_webresult_url TEXT" in sql
        assert "kind = 'codechange_sha' OR old_codechange_sha IS NULL" in sql
        assert "kind = 'webresult_url' OR new_webresult_url IS NULL" in sql

    def test_the_app_column_holds_one_bounded_json_object_on_both_sides(self) -> None:
        """``Inquiry.app`` is an object of at most 64 KiB, and so is its audit."""
        sql = substitute_schema_placeholders(load_sql("schema"))
        for column in ("app", "old_app", "new_app"):
            assert re.search(rf"\b{column} +JSONB", sql)
            assert (
                f"jsonb_typeof({column}) = 'object' "
                f"AND octet_length({column}::text) <= 65536"
            ) in sql
        # Every kind carries it, so no change kind ties it to one.
        assert "kind <> 'app'" not in sql

    def test_a_sessions_audience_move_is_audited_on_both_sides(self) -> None:
        """Each side holds an audience of the wire shape, on a session's move alone."""
        sql = substitute_schema_placeholders(load_sql("schema"))
        for side in ("old", "new"):
            column = f"{side}_agentsession_audience"
            assert re.search(rf"\b{column} +TEXT", sql)
            assert f"({column} IS NOT NULL) = (kind = 'agentsession_audience')" in sql
            assert f"{column} IS NULL OR {column} ~ '{AUDIENCE_SHAPE}'" in sql
        assert "kind <> 'agentsession_audience' OR subject_kind = 'AgentSession'" in sql


class TestCLIHelpers:
    def testquote_literal_rejects_non_literal_target(self) -> None:
        """The codegen helper points at its caller, not at empty SQL."""
        with pytest.raises(AssertionError, match="no Literal members"):
            quote_literal(int)
        with pytest.raises(AssertionError, match="non-string members"):
            quote_literal(Literal[1, 2, 3])


def test_column_check_body_joins_the_value_check_and_the_cardinality_bound() -> None:
    authors = ColumnSpec(
        applies_to_inquiry_kinds=frozenset({"Paper"}),
        sql_check="authors <> '{}'",
        min_items=1,
    )
    assert column_check_body("paper_authors", authors) == (
        "paper_authors <> '{}' AND cardinality(paper_authors) >= 1"
    )
    assert column_check_body("labels", ColumnSpec()) == ""


def test_an_access_group_domain_is_lowercase_and_held_by_a_system_group() -> None:
    domain = column_specs(AccessGroup)["domain"]
    assert column_check_body("accessgroup_domain", domain) == (
        "accessgroup_domain = lower(accessgroup_domain) AND accessgroup_system"
    )


def test_an_edge_column_without_a_value_check_is_checked_by_kind_alone() -> None:
    spec = ColumnSpec(
        sql_type="TEXT",
        applies_to_edge_kinds=frozenset({"proves", "favors"}),
    )
    assert schema_gen._edge_column_check_body(
        "new_edge_note",
        spec,
        edge_kind_col="edge_kind",
    ) == ("edge_kind IN ('favors', 'proves')")
    assert schema_gen._edge_column_check_body(
        "new_edge_notes",
        replace(spec, sql_type="TEXT[]", min_items=1),
        edge_kind_col="edge_kind",
    ) == ("cardinality(new_edge_notes) >= 1 AND edge_kind IN ('favors', 'proves')")


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
