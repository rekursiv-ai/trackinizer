"""Tests for ``Store`` submit paths -- submit_*, submit_batch, idempotency."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import inspect

from treekle import json_loads

import asyncpg
import pytest

from trackinizer.conftest import (
    executed_sql,
    make_conn,
    make_store,
    new_uuid,
    queue_field_rows,
)
from trackinizer.mock_test_support import AsyncMockProtocol
from trackinizer.server.access_policy import Principal, Resource
from trackinizer.server.notify import NOTIFY_CHANNEL
from trackinizer.server.store import submit
from trackinizer.server.store.change_id_slot import (
    _peek_client_change_id,
    set_client_change_id,
)
from trackinizer.types.cost import Cost
from trackinizer.types.errors import ConflictError, NotFoundError
from trackinizer.wire.bodies import (
    BatchEdge,
    Citation,
    SubmitAccessGroup,
    SubmitAgentSession,
    SubmitArtifact,
    SubmitBase,
    SubmitBelief,
    SubmitCodeChange,
    SubmitExperiment,
    SubmitIssue,
    SubmitPaper,
    SubmitWebResult,
    SubmitWebSearch,
)


class TestSubmit:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("created", [None, "2020-01-02T05:04:05+02:00"])
    @pytest.mark.parametrize(
        "reason",
        ["", "  uploaded history\noriginal explanation  ", " "],
    )
    async def test_creation_audit_marks_only_backfills(
        self,
        created: str | None,
        reason: str,
    ) -> None:
        store, engine = make_store()
        await store.submit_issue(
            SubmitIssue.model_validate(
                {
                    "title": "imported",
                    "account": "tester@example.com",
                    "created": created,
                    "reason": reason,
                },
            ),
        )
        changes = [
            call
            for call in engine.conn.execute.call_args_list
            if isinstance(call.args[0], str)
            and "INSERT INTO change_log" in call.args[0]
        ]
        assert len(changes) == 1
        columns = str(changes[0].args[0]).split("(", 1)[1].split(")", 1)[0].split(", ")
        expected = ""
        if created is not None:
            expected = (
                f"backfill: created={datetime.fromisoformat(created).isoformat()}"
            )
            if reason:
                expected += "; " + reason
        assert changes[0].args[1 + columns.index("reason")] == expected

    @pytest.mark.asyncio
    async def test_submit_issue_notifies(self) -> None:
        store, engine = make_store()
        issue_id = await store.submit_issue(
            SubmitIssue(title="t", account="tester@example.com"),
        )
        assert len(engine.notify_calls) == 1
        ch, payload = engine.notify_calls[0]
        assert ch == NOTIFY_CHANNEL
        decoded = json_loads(payload, dict[str, object])
        assert decoded == {"id": str(issue_id), "filed": False}

    @pytest.mark.asyncio
    async def test_submit_idempotency_change_log_race_returns_winner(self) -> None:
        """Racer that loses the change_log PK race re-probes and returns the.

        Winner's server-minted inquiry id.

                Walk: pre-probe sees no row -> insert_inquiry succeeds ->
                emit_change attempts change_log INSERT and gets UniqueViolation
                (a concurrent winner committed first) -> the outer ``tx()``
                rolls the racer's row back -> ``_submit_inquiry`` re-probes and
                returns the winner's subject_id from the existing change_log row.

                Queued fetchrows (cost UPDATEs are auto-synthesized):
                  1. pre-probe ``_lookup_existing_by_change``: no row.
                  2. inside ``emit_change``'s catch: SELECT actor/subject_id/kind
                     of the colliding change_log row.
                  3. post-rollback re-probe via ``_lookup_existing_by_change``.
        """
        winner_subject_id = new_uuid()
        idempotency_key = new_uuid()
        conn = make_conn()
        queue_field_rows(
            conn,
            None,  # 1: pre-probe -- key is free at this snapshot.
            {  # 2: change_log re-read inside emit_change catch.
                "actor": "system",
                "subject_id": winner_subject_id,
                "kind": "created",
                "subscribers_snapshot": None,
            },
            {  # 3: post-rollback re-probe surfaces winner.
                "subject_id": winner_subject_id,
                "change_kind": "created",
                "subject_kind": "Issue",
            },
        )

        async def execute(sql: str, *args: object) -> str:
            del args
            if "INSERT INTO change_log" in sql:
                exc = asyncpg.UniqueViolationError(
                    "duplicate key value violates unique constraint",
                )
                # The recovery path classifies by constraint: this simulates a
                # change_log PK collision (the idempotency-replay case).
                exc.constraint_name = "change_log_pkey"
                raise exc
            return "OK"

        conn.execute.side_effect = execute
        store, _engine = make_store(conn)
        issue_id = await store.submit_issue(
            SubmitIssue(
                title="t",
                idempotency_key=idempotency_key,
                account="tester@example.com",
            ),
        )
        assert issue_id == winner_subject_id

    @pytest.mark.asyncio
    async def test_a_change_log_collision_with_no_row_behind_it_reraises(self) -> None:
        """A collision whose winner the re-probe cannot find is no replay to return."""
        conn = make_conn()
        queue_field_rows(
            conn,
            None,
            {
                "actor": "system",
                "subject_id": new_uuid(),
                "kind": "created",
                "subscribers_snapshot": None,
            },
            None,
        )
        conn.execute.side_effect = _collide_on_change_log
        store, _engine = make_store(conn)

        with pytest.raises(asyncpg.UniqueViolationError):
            await store.submit_issue(
                SubmitIssue(
                    title="t",
                    idempotency_key=new_uuid(),
                    account="tester@example.com",
                ),
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("found", "message"),
        [
            (
                {
                    "subject_id": UUID(int=1),
                    "change_kind": "edited",
                    "subject_kind": "Issue",
                },
                "already names a edited event, not a submit",
            ),
            (
                {
                    "subject_id": UUID(int=1),
                    "change_kind": "created",
                    "subject_kind": "Paper",
                },
                "already created a Paper, not Issue",
            ),
        ],
        ids=["another-event", "another-kind"],
    )
    async def test_a_key_already_spent_on_something_else_is_a_conflict(
        self,
        found: dict[str, object],
        message: str,
    ) -> None:
        conn = make_conn()
        queue_field_rows(conn, found)
        store, _engine = make_store(conn)

        with pytest.raises(ConflictError, match=message):
            await store.submit_issue(
                SubmitIssue(
                    title="t",
                    idempotency_key=new_uuid(),
                    account="tester@example.com",
                ),
            )

        assert not [s for s in executed_sql(conn) if "INSERT INTO inquiries" in s]

    @pytest.mark.asyncio
    async def test_a_backdated_row_is_restamped_after_its_audit(self) -> None:
        """The created change bumps ``modified`` to now; the submit's time is set back."""
        store, engine = make_store()
        modified = datetime(2024, 3, 4, 5, 6, tzinfo=UTC)

        issue_id = await store.submit_issue(
            SubmitIssue(
                title="t",
                account="tester@example.com",
                created=modified,
                modified=modified,
            ),
        )

        restamp = "UPDATE inquiries SET modified = $2 WHERE id = $1"
        restamps = [
            call.args[1:]
            for call in engine.conn.execute.call_args_list
            if call.args and call.args[0] == restamp
        ]
        assert restamps == [(issue_id, modified)]
        statements = executed_sql(engine.conn)
        audit = next(
            i for i, s in enumerate(statements) if "INSERT INTO change_log" in s
        )
        assert statements.index(restamp) > audit

    @pytest.mark.asyncio
    async def test_live_owner_violation_reraises_not_replay(self) -> None:
        """A live-owner unique violation is re-raised, not masqueraded as replay.

        The recovery path classifies by ``constraint_name``: only a
        ``change_log_pkey`` collision is an idempotency replay. A
        ``uq_inquiries_live_session_owner`` violation (two live sessions for one
        routing name) must propagate so ``start_session`` re-reserves -- not be
        swallowed by a re-probe that happens to find no change_log row.
        """
        idempotency_key = new_uuid()
        conn = make_conn()
        queue_field_rows(conn, None)  # pre-probe: key is free.

        async def execute(sql: str, *args: object) -> str:
            del args
            if "INSERT INTO inquiries" in sql:
                exc = asyncpg.UniqueViolationError(
                    "duplicate key value violates unique constraint",
                )
                # A live routing-name collision, NOT a change_log PK replay.
                exc.constraint_name = "uq_inquiries_live_session_owner"
                raise exc
            return "OK"

        conn.execute.side_effect = execute
        store, _engine = make_store(conn)
        with pytest.raises(asyncpg.UniqueViolationError) as caught:
            await store.submit_agentsession(
                SubmitAgentSession(
                    title="s",
                    cli="codex",
                    owner="alice",
                    idempotency_key=idempotency_key,
                    account="tester@example.com",
                ),
                audience="open",
            )
        assert caught.value.constraint_name == "uq_inquiries_live_session_owner"

    @pytest.mark.asyncio
    async def test_submit_issue_inserts_requires_edges(self) -> None:
        prerequisite_id = new_uuid()
        conn = make_conn()
        # insert_edge looks up the prerequisite's kind before inserting.
        # It then checks cycles and uses RETURNING for insertion. The edge is the
        # only one between the pair (the mock's ``fetch`` returns no other edge
        # kinds), so no ``produced_by`` is inferred -- this test isolates the
        # requires edge (this issue -> its prerequisite), not provenance.
        conn.fetchval.side_effect = ["Issue", False, new_uuid()]
        store, _engine = make_store(conn)
        await store.submit_issue(
            SubmitIssue(
                title="t",
                requires=[prerequisite_id],
                account="tester@example.com",
            ),
        )
        # Edge INSERT now uses fetchval (RETURNING); covered via fetchval calls.
        assert any(
            isinstance(c.args[0], str) and "INSERT INTO edges" in c.args[0]
            for c in conn.fetchval.call_args_list
        )

    @pytest.mark.asyncio
    async def test_submit_belief_wires_citations_without_recomputing(self) -> None:
        evidence_id = new_uuid()
        conn = make_conn()
        # cite_peer_as_from citations look up the cited artifact's kind first
        # (peer lookup -> "Experiment"), then insert_edge looks up the stored
        # to-side (the belief -> "Belief"), runs the cycle check (False), and
        # INSERTs RETURNING from_id.
        conn.fetchval.side_effect = ["Experiment", "Belief", False, new_uuid()]
        store, _engine = make_store(conn)
        await store.submit_belief(
            SubmitBelief(
                title="c",
                proved_by=[
                    Citation(
                        artifact_id=evidence_id,
                        artifact_kind="Experiment",
                        valence=0.8,
                    ),
                ],
                account="tester@example.com",
            ),
        )
        sqls = executed_sql(conn)
        edge_inserts = [
            c
            for c in conn.fetchval.call_args_list
            if isinstance(c.args[0], str) and "INSERT INTO edges" in c.args[0]
        ]
        assert edge_inserts
        # Belief citations now store as Artifact -> Belief (cite_peer_as_from):
        # the citing artifact is the `from_id`, the belief it bears on is the
        # `to_id`, edge_kind is `proves`. For-vs-against is the sign of valence.
        # primitives.insert_edge SQL parameter order:
        # (from_id, from_kind, to_id, to_kind, edge_kind, priority,
        #  note, valence, labels). call.args is (sql, $1, $2, ...).
        insert_args = edge_inserts[0].args
        assert insert_args[1] == evidence_id  # $1 = from_id (the citing artifact)
        assert insert_args[2] == "Experiment"  # $2 = from_kind.
        assert insert_args[5] == "proves"  # $5 = edge_kind.
        assert insert_args[8] == 0.8  # $8 = valence (signed citation weight)
        assert not any("UPDATE inquiries SET judgement" in sql for sql in sqls)

    @pytest.mark.asyncio
    async def test_submit_experiment_validates_codechanges_before_insert(self) -> None:
        # An invalid codechange ref must fail BEFORE the row is inserted:
        # validation is a pre_insert gate, so a bad ref writes no inquiries row.
        bad_ref = new_uuid()
        conn = make_conn()
        conn.fetch = AsyncMock(return_value=[])  # lookup_kinds: ref not found.
        store, _engine = make_store(conn)
        with pytest.raises(NotFoundError, match="not found"):
            await store.submit_experiment(
                SubmitExperiment(title="e", codechanges=[bad_ref]),
            )
        sqls = executed_sql(conn)
        assert not any("INSERT INTO inquiries" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_submit_belief_inserts_and_logs(self) -> None:
        store, engine = make_store()
        await store.submit_belief(SubmitBelief(title="C", account="tester@example.com"))
        sqls = executed_sql(engine.conn)
        assert any("INSERT INTO inquiries" in s for s in sqls)
        assert any("INSERT INTO change_log" in s for s in sqls)

    @pytest.mark.asyncio
    async def test_submit_without_account_raises(self) -> None:
        """The Store requires a route-resolved account; it invents no fallback.

        An absent account is a caller that skipped resolution, not a state to
        paper over with the audit ``actor`` -- so the submit raises rather than
        silently stamping an unvalidated (or spoofable) value.
        """
        store, engine = make_store()
        with pytest.raises(ValueError, match="requires a resolved account"):
            await store.submit_issue(SubmitIssue(title="t"))
        # No row was written: the guard fires before the insert.
        assert not any("INSERT INTO inquiries" in s for s in executed_sql(engine.conn))

    @pytest.mark.asyncio
    async def test_submit_paper_authors_preserve_dups_matching_edit(self) -> None:
        # Submit and edit must share one author contract: strip per element,
        # drop blanks, preserve order + duplicates. The submit path used
        # canonical_strs (which dedups), disagreeing with set_authors.
        conn = make_conn()
        store, _engine = make_store(conn)
        await store.submit_paper(
            SubmitPaper(
                title="p",
                authors=[" Ada ", "Ada", "", "Grace"],
                account="tester@example.com",
            ),
        )
        insert = next(
            c
            for c in conn.execute.call_args_list
            if c.args
            and isinstance(c.args[0], str)
            and "INSERT INTO inquiries" in c.args[0]
        )
        # Locate the paper_authors bind by its column position rather than a
        # hardcoded index: insert_inquiry derives the column order from
        # COLUMN_SPECS, so the offset is (args[0]=SQL, then row_id, kind, status,
        # *derived) -- find paper_authors within the SQL's derived column list.
        sql = "".join(a for a in insert.args if isinstance(a, str))
        cols = sql.split("(", 1)[1].split(")", 1)[0].split(", ")
        derived = cols[cols.index("status") + 1 :]  # Columns after status.
        # Binds: args[0]=SQL, [1]=row_id, [2]=kind, [3]=status, [4:]=derived.
        authors = insert.args[4 + derived.index("paper_authors")]
        # byline_strs preserves order + duplicates (unlike canonical_strs dedup),
        # matching set_authors. Stored as tuple/list -- both bind to TEXT[].
        assert list(cast(list[str], authors)) == ["Ada", "Ada", "Grace"]


class TestIdempotentShortCircuitConsumesChangeId:
    """Idempotent submit short-circuit must consume the Idempotency-Key slot.

    Failure mode: a batch retry shares one ``Idempotency-Key`` across
    multiple submits. Item A's idempotent short-circuit returns the
    cached row without entering ``emit_change``; the contextvar slot
    still holds the client UUID. Item B then calls ``emit_change``,
    consumes the leftover UUID, and either collides on
    ``change_log.id`` (UniqueViolation) or quietly mis-attributes the
    second mutation to A's logical change id.
    """

    @pytest.mark.asyncio
    async def test_pre_probe_replay_does_not_leak_key_forward(self) -> None:
        """A submit whose pre-probe replays must not leak its idempotency_key into.

        The next submit's ``emit_change``.

                Walk: submit_issue replays via the pre-probe (no emit_change
                runs); a follow-up submit_artifact with no key inherits a fresh
                server-minted change_log.id, not the prior submit's key.
        """
        conn = make_conn()
        winner_subject_id = new_uuid()
        prior_key = new_uuid()
        queue_field_rows(
            conn,
            # 1: pre-probe for submit_issue: key already used; replay.
            {
                "subject_id": winner_subject_id,
                "change_kind": "created",
                "subject_kind": "Issue",
            },
        )
        store, _engine = make_store(conn)
        returned = await store.submit_issue(
            SubmitIssue(title="a", idempotency_key=prior_key),
        )
        assert returned == winner_subject_id
        await store.submit_artifact(
            SubmitArtifact(title="b", account="tester@example.com"),
        )
        change_ids = [
            call.args[1]  # ``id`` is the first column in ``emit_change``.
            for call in conn.execute.call_args_list
            if isinstance(call.args[0], str)
            and "INSERT INTO change_log" in call.args[0]
        ]
        # Only the artifact's ``created`` emit_change ran; its
        # change_log.id must NOT be the prior submit's key.
        assert len(change_ids) == 1
        assert change_ids[0] != prior_key, (
            f"submit_artifact reused the prior submit's idempotency_key "
            f"{prior_key}; pre-probe replay failed to clear the contextvar slot"
        )

    @pytest.mark.asyncio
    async def test_pre_probe_replay_clears_externally_set_slot(self) -> None:
        """A pre-probe replay must clear any slot the *caller* set.

        The route layer's ``Idempotency-Key`` middleware can set the slot
        before the submit body's ``idempotency_key`` is parsed. A
        pre-probe early-return must not leak that external value to
        the next ``emit_change`` in the same task. Reproduces the
        leak: pre-probe replay; follow-up submit_artifact (no key)
        must NOT pick up the externally-set UUID.
        """
        conn = make_conn()
        winner_subject_id = new_uuid()
        external_key = new_uuid()  # Whatever was set before the submit ran.
        replay_key = new_uuid()
        queue_field_rows(
            conn,
            # 1: pre-probe for submit_issue: key already used; replay.
            {
                "subject_id": winner_subject_id,
                "change_kind": "created",
                "subject_kind": "Issue",
            },
        )
        store, _engine = make_store(conn)
        set_client_change_id(external_key)
        returned = await store.submit_issue(
            SubmitIssue(title="a", idempotency_key=replay_key),
        )
        assert returned == winner_subject_id
        await store.submit_artifact(
            SubmitArtifact(title="b", account="tester@example.com"),
        )
        change_ids = [
            call.args[1]
            for call in conn.execute.call_args_list
            if isinstance(call.args[0], str)
            and "INSERT INTO change_log" in call.args[0]
        ]
        assert len(change_ids) == 1
        assert change_ids[0] != external_key, (
            f"submit_artifact inherited the externally-set slot value "
            f"{external_key}; pre-probe early-return failed to clear it"
        )

    @pytest.mark.asyncio
    async def test_change_log_race_replay_does_not_leak_key_forward(self) -> None:
        """The change_log-collision recovery path must also clear the slot.

        Walk: submit_issue's pre-probe misses, insert runs, change_log
        INSERT collides on the racer's idempotency_key,
        ``_submit_inquiry`` re-probes and returns the winner;
        a follow-up submit_artifact must get a fresh change_log.id.
        """
        conn = make_conn()
        winner_subject_id = new_uuid()
        racer_key = new_uuid()
        queue_field_rows(
            conn,
            None,  # pre-probe: key looks free.
            {  # emit_change re-reads change_log on UniqueViolation.
                "actor": "system",
                "subject_id": winner_subject_id,
                "kind": "created",
                "subscribers_snapshot": None,
            },
            {  # post-rollback re-probe surfaces winner.
                "subject_id": winner_subject_id,
                "change_kind": "created",
                "subject_kind": "Issue",
            },
        )

        raised: list[bool] = []

        async def execute(sql: str, *args: object) -> str:
            del args
            if "INSERT INTO change_log" in sql and not raised:
                raised.append(True)
                exc = asyncpg.UniqueViolationError(
                    "duplicate key value violates unique constraint",
                )
                # Classified by constraint: a change_log PK collision (replay).
                exc.constraint_name = "change_log_pkey"
                raise exc
            return "OK"

        conn.execute.side_effect = execute
        store, _engine = make_store(conn)
        returned = await store.submit_issue(
            SubmitIssue(
                title="a",
                idempotency_key=racer_key,
                account="tester@example.com",
            ),
        )
        assert returned == winner_subject_id
        await store.submit_artifact(
            SubmitArtifact(title="b", account="tester@example.com"),
        )
        change_ids = [
            call.args[1]
            for call in conn.execute.call_args_list
            if isinstance(call.args[0], str)
            and "INSERT INTO change_log" in call.args[0]
        ]
        # First INSERT raised; second (the artifact's) succeeded. Its
        # change_log.id must NOT be the racer's key.
        assert len(change_ids) == 2
        assert change_ids[1] != racer_key, (
            f"submit_artifact reused the racer's idempotency_key "
            f"{racer_key}; race-recovery path failed to clear the contextvar slot"
        )


class TestSubmitExceptionDrainsHeaderSlot:
    """A submit that raises must drain any externally-set Idempotency-Key slot.

    Failure mode (F30): the route layer's ``Idempotency-Key`` middleware
    sets the slot before the submit body is parsed, so on the header-only
    path ``req.idempotency_key`` is ``None``. If ``insert_inquiry`` raises
    before ``emit_change`` consumes the slot, the old ``finally`` only
    cleared when ``req.idempotency_key is not None`` -- so the externally
    set UUID leaks. The next submit in the same task picks it up via the
    peek/consume, conflating two submits' logical change identity.
    """

    @pytest.mark.asyncio
    async def test_header_only_slot_drained_on_insert_failure(self) -> None:
        """An exception on the header-only path must leave the slot empty.

        Walk: route middleware set the slot (body key ``None``);
        ``insert_inquiry`` raises before ``emit_change`` consumes it; the
        submit propagates the error and the slot must read ``None``
        afterward (it currently leaks the externally-set key).
        """
        header_key = new_uuid()
        conn = make_conn()
        queue_field_rows(conn, None)  # pre-probe: header key looks free.

        async def execute(sql: str, *args: object) -> str:
            del args
            if "INSERT INTO inquiries" in sql:
                raise RuntimeError("boom")
            return "OK"

        conn.execute.side_effect = execute
        store, _engine = make_store(conn)
        set_client_change_id(header_key)
        with pytest.raises(RuntimeError, match="boom"):
            await store.submit_issue(
                SubmitIssue(title="t", account="tester@example.com"),
            )
        assert _peek_client_change_id() is None, (
            f"submit left the externally-set Idempotency-Key {header_key} in "
            f"the slot after raising; it will leak into the next submit's "
            f"emit_change"
        )


# Sourced from :func:`executed_sql`, which spans both ``execute`` and ``fetch``:
# ``tx()`` issues the error-path ``ROLLBACK`` over the extended protocol (``fetch``) to
# dodge a pglite 0.5 simple-query mis-frame.
async def _collide_on_change_log(sql: str, *args: object) -> str:
    """Fail the ``created`` audit as a concurrent winner's change_log row would."""
    del args
    if "INSERT INTO change_log" in sql:
        exc = asyncpg.UniqueViolationError(
            "duplicate key value violates unique constraint",
        )
        exc.constraint_name = "change_log_pkey"
        raise exc
    return "OK"


def _tx_verbs(conn: AsyncMock) -> list[str]:
    """Return the BEGIN/COMMIT/ROLLBACK verbs issued on ``conn``, in order."""
    return [s for s in executed_sql(conn) if s in ("BEGIN", "COMMIT", "ROLLBACK")]


class TestSubmitDispatch:
    """``Store.submit`` routes a body to its own kind's ``submit_X``."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "method"),
        [
            (SubmitIssue(title="i", account="a@example.com"), "submit_issue"),
            (SubmitArtifact(title="a", account="a@example.com"), "submit_artifact"),
            (SubmitPaper(title="p", account="a@example.com"), "submit_paper"),
            (SubmitExperiment(title="e", account="a@example.com"), "submit_experiment"),
            (SubmitBelief(title="b", account="a@example.com"), "submit_belief"),
            (SubmitCodeChange(title="c", account="a@example.com"), "submit_codechange"),
            (SubmitWebResult(title="w", account="a@example.com"), "submit_webresult"),
            (SubmitWebSearch(title="s", account="a@example.com"), "submit_websearch"),
            (
                SubmitAccessGroup(title="g", account="a@example.com"),
                "submit_accessgroup",
            ),
        ],
        ids=[
            "issue",
            "artifact",
            "paper",
            "experiment",
            "belief",
            "codechange",
            "webresult",
            "websearch",
            "accessgroup",
        ],
    )
    async def test_routes_each_body_to_its_kind(
        self,
        monkeypatch: pytest.MonkeyPatch,
        body: SubmitBase,
        method: str,
    ) -> None:
        store, _engine = make_store()
        expected = new_uuid()
        called = AsyncMock(return_value=expected)
        monkeypatch.setattr(store, method, called)
        assert await store.submit(body, api_key_id=None, actor="me") == expected
        called.assert_awaited_once_with(
            body,
            api_key_id=None,
            actor="me",
            principal=None,
            conn=None,
        )

    @pytest.mark.asyncio
    async def test_rejects_the_abstract_base(self) -> None:
        store, _engine = make_store()
        with pytest.raises(TypeError, match="SubmitBase"):
            await store.submit(SubmitBase(title="base"), api_key_id=None, actor="me")

    @pytest.mark.asyncio
    async def test_a_session_is_opened_into_the_audience_it_is_given(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        expected = new_uuid()
        called = AsyncMock(return_value=expected)
        monkeypatch.setattr(store, "submit_agentsession", called)
        body = SubmitAgentSession(title="s", account="a@example.com")

        opened = await store.submit(
            body,
            api_key_id=None,
            actor="me",
            session_audience="staff",
        )

        assert opened == expected
        called.assert_awaited_once_with(
            body,
            audience="staff",
            api_key_id=None,
            actor="me",
            principal=None,
            conn=None,
        )

    @pytest.mark.asyncio
    async def test_a_session_given_no_audience_is_refused_not_opened_to_everyone(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        called = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "submit_agentsession", called)

        with pytest.raises(TypeError, match="session_audience"):
            await store.submit(
                SubmitAgentSession(title="s", account="a@example.com"),
                api_key_id=None,
                actor="me",
            )

        called.assert_not_awaited()


class TestSubmitArtifact:
    @pytest.mark.asyncio
    async def test_forwards_its_key_actor_and_connection_to_the_generic_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        generic = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_generic", generic)
        body = SubmitArtifact(title="a", account="a@example.com")
        key = new_uuid()

        await store.submit_artifact(body, api_key_id=key, actor="alice")

        generic.assert_awaited_once_with(
            body,
            kind="Artifact",
            api_key_id=key,
            actor="alice",
            principal=None,
            conn=None,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "method", "kind", "extras"),
        [
            (
                SubmitWebResult(title="w", url="https://x", account="a@example.com"),
                "submit_webresult",
                "WebResult",
                {"webresult_url": "https://x"},
            ),
            (
                SubmitWebSearch(
                    title="s",
                    query="q",
                    provider="exa",
                    account="a@example.com",
                ),
                "submit_websearch",
                "WebSearch",
                {"websearch_query": "q", "websearch_provider": "exa"},
            ),
        ],
        ids=["webresult", "websearch"],
    )
    async def test_a_web_row_stores_its_own_columns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        body: SubmitBase,
        method: str,
        kind: str,
        extras: dict[str, object],
    ) -> None:
        store, _engine = make_store()
        generic = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_generic", generic)

        await cast("Callable[..., Awaitable[UUID]]", getattr(store, method))(
            body,
            actor="alice",
        )

        generic.assert_awaited_once_with(
            body,
            kind=kind,
            api_key_id=None,
            actor="alice",
            extras=extras,
            principal=None,
            conn=None,
        )

    @pytest.mark.asyncio
    async def test_an_issue_narrows_each_broader_issue_with_its_priority(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``narrows`` is stored narrower -> broader: the new issue is the from-side."""
        store, _engine = make_store()
        edges = AsyncMock()
        monkeypatch.setattr(store, "insert_edge_and_audit", edges)
        broader, other = new_uuid(), new_uuid()

        issue_id = await store.submit_issue(
            SubmitIssue(
                title="part",
                narrows=[(broader, 2), (other, None)],
                account="tester@example.com",
            ),
            actor="alice",
        )

        assert [
            (
                call.kwargs["subject_id"],
                call.kwargs["to_id"],
                call.kwargs["edge_kind"],
                call.kwargs["priority"],
                call.kwargs["actor"],
            )
            for call in edges.await_args_list
        ] == [
            (issue_id, broader, "narrows", 2, "alice"),
            (issue_id, other, "narrows", None, "alice"),
        ]

    @pytest.mark.asyncio
    async def test_a_new_access_group_reads_and_writes_itself(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        generic = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_generic", generic)
        body = SubmitAccessGroup(title="g", account="a@example.com")

        await store.submit_accessgroup(body, actor="alice")

        call = generic.await_args
        assert call is not None
        row_id = cast(object, call.kwargs["row_id"])
        assert isinstance(row_id, UUID)
        assert call.kwargs["kind"] == "AccessGroup"
        assert call.kwargs["extras"] == {
            "accessgroup_read_group": row_id,
            "accessgroup_write_group": row_id,
            "accessgroup_system": False,
        }

    @pytest.mark.asyncio
    async def test_a_submit_naming_no_actor_is_the_systems(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        generic = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_generic", generic)
        body = SubmitArtifact(title="a", account="a@example.com")

        await store.submit_artifact(body)

        generic.assert_awaited_once_with(
            body,
            kind="Artifact",
            api_key_id=None,
            actor="system",
            principal=None,
            conn=None,
        )


_NOW = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
_SUBMIT_CALLS = [
    pytest.param(
        "submit_issue",
        SubmitIssue(title="i", account="a@e.com", validation="v", priority=2),
        "Issue",
        {"issue_kind": None, "issue_validation": "v", "issue_priority": 2},
        {},
        id="issue",
    ),
    pytest.param(
        "submit_artifact",
        SubmitArtifact(title="a", account="a@e.com"),
        "Artifact",
        None,
        {},
        id="artifact",
    ),
    pytest.param(
        "submit_experiment",
        SubmitExperiment(
            title="e",
            account="a@e.com",
            codechanges=[UUID(int=3)],
            outcome="ok",
            config={"k": 1},
        ),
        "Experiment",
        {
            "experiment_codechanges": [UUID(int=3)],
            "experiment_outcome": "ok",
            "experiment_config": {"k": 1},
        },
        {},
        id="experiment",
    ),
    pytest.param(
        "submit_paper",
        SubmitPaper(
            title="p",
            account="a@e.com",
            abstract="ab",
            authors=["x"],
            venue="v",
            subvenue="s",
            publish_date=_NOW,
            source="doi:10.1/x",
            google_scholar_cluster_id="gc",
            google_scholar_cites_id="gt",
        ),
        "Paper",
        {
            "paper_abstract": "ab",
            "paper_authors": ["x"],
            "paper_publication_type": None,
            "paper_venue": "v",
            "paper_subvenue": "s",
            "paper_publish_date": _NOW,
            "paper_source": "doi:10.1/x",
            "paper_google_scholar_cluster_id": "gc",
            "paper_google_scholar_cites_id": "gt",
        },
        {},
        id="paper",
    ),
    pytest.param(
        "submit_belief",
        SubmitBelief(title="b", account="a@e.com", judgement="proven", confidence=0.5),
        "Belief",
        {"belief_judgement": "proven", "belief_confidence": 0.5},
        {},
        id="belief",
    ),
    pytest.param(
        "submit_codechange",
        SubmitCodeChange(title="c", account="a@e.com", sha="a" * 40),
        "CodeChange",
        {"codechange_sha": "a" * 40},
        {},
        id="codechange",
    ),
    pytest.param(
        "submit_webresult",
        SubmitWebResult(title="w", account="a@e.com", url="https://x"),
        "WebResult",
        {"webresult_url": "https://x"},
        {},
        id="webresult",
    ),
    pytest.param(
        "submit_websearch",
        SubmitWebSearch(title="s", account="a@e.com", query="q", provider="exa"),
        "WebSearch",
        {"websearch_query": "q", "websearch_provider": "exa"},
        {},
        id="websearch",
    ),
    pytest.param(
        "submit_agentsession",
        SubmitAgentSession(title="s", account="a@e.com", cli="claude"),
        "AgentSession",
        None,
        {"audience": "open"},
        id="agentsession",
    ),
    pytest.param(
        "submit_accessgroup",
        SubmitAccessGroup(title="g", account="a@e.com"),
        "AccessGroup",
        None,
        {},
        id="accessgroup",
    ),
]


class TestSubmitForwardsItsArguments:
    """Each ``submit_X`` hands its kind, arguments and extras to the generic path."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "body", "kind", "extras", "call"),
        _SUBMIT_CALLS,
    )
    async def test_hands_kind_key_actor_principal_and_connection_on(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        method: str,
        body: SubmitBase,
        kind: str,
        extras: dict[str, object] | None,
        call: dict[str, object],
    ) -> None:
        store, _engine = make_store()
        generic = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_generic", generic)
        key, conn = new_uuid(), make_conn()
        principal = Principal(email="p@e.com", role="viewer")

        await cast("Callable[..., Awaitable[UUID]]", getattr(store, method))(
            body,
            api_key_id=key,
            actor="alice",
            principal=principal,
            conn=conn,
            **call,
        )

        sent = generic.await_args
        assert sent is not None
        assert sent.args == (body,)
        assert sent.kwargs["kind"] == kind
        assert sent.kwargs["api_key_id"] == key
        assert sent.kwargs["actor"] == "alice"
        assert sent.kwargs["principal"] is principal
        assert sent.kwargs["conn"] is conn
        if extras is not None:
            assert sent.kwargs["extras"] == extras

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "body", "kind", "extras", "call"),
        _SUBMIT_CALLS,
    )
    async def test_names_the_system_as_actor_when_none_is_given(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        method: str,
        body: SubmitBase,
        kind: str,
        extras: dict[str, object] | None,
        call: dict[str, object],
    ) -> None:
        del kind, extras
        store, _engine = make_store()
        generic = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_generic", generic)

        await cast("Callable[..., Awaitable[UUID]]", getattr(store, method))(
            body,
            **call,
        )

        sent = generic.await_args
        assert sent is not None
        assert sent.kwargs["actor"] == "system"


class TestSubmitDispatchForwardsItsArguments:
    """``Store.submit`` hands every argument it was given to the kind's method."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "body", "kind", "extras", "call"),
        _SUBMIT_CALLS,
    )
    async def test_passes_key_actor_principal_and_connection_to_the_kind(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        method: str,
        body: SubmitBase,
        kind: str,
        extras: dict[str, object] | None,
        call: dict[str, object],
    ) -> None:
        del kind, extras, call
        store, _engine = make_store()
        routed = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, method, routed)
        key, conn = new_uuid(), make_conn()
        principal = Principal(email="p@e.com", role="viewer")

        await store.submit(
            body,
            api_key_id=key,
            actor="alice",
            session_audience="open",
            principal=principal,
            conn=conn,
        )

        routed.assert_awaited_once()
        sent = routed.await_args
        assert sent is not None
        assert sent.args == (body,)
        assert sent.kwargs["api_key_id"] == key
        assert sent.kwargs["actor"] == "alice"
        assert sent.kwargs["principal"] is principal
        assert sent.kwargs["conn"] is conn


class TestSubmitEdgeAudits:
    """Edges a submit writes name their kinds, endpoints and the created change."""

    @pytest.mark.asyncio
    async def test_an_issue_audits_its_narrows_and_requires_edges(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, engine = make_store()
        cause, broader, prerequisite = new_uuid(), new_uuid(), new_uuid()
        monkeypatch.setattr(store, "emit_change", AsyncMock(return_value=(cause, ())))
        edge = AsyncMock()
        monkeypatch.setattr(store, "insert_edge_and_audit", edge)
        key = new_uuid()

        issue_id = await store.submit_issue(
            SubmitIssue(
                title="t",
                narrows=[(broader, 2)],
                requires=[prerequisite],
                account="tester@example.com",
            ),
            api_key_id=key,
            actor="alice",
        )

        narrows, requires = edge.await_args_list
        assert narrows.args == (engine.conn,)
        assert narrows.kwargs == {
            "subject_id": issue_id,
            "subject_kind": "Issue",
            "to_id": broader,
            "edge_kind": "narrows",
            "api_key_id": key,
            "actor": "alice",
            "caused_by": cause,
            "priority": 2,
        }
        assert requires.args == (engine.conn,)
        assert requires.kwargs == {
            "subject_id": issue_id,
            "subject_kind": "Issue",
            "to_id": prerequisite,
            "edge_kind": "requires",
            "api_key_id": key,
            "actor": "alice",
            "caused_by": cause,
        }

    @pytest.mark.asyncio
    async def test_a_belief_audits_each_citation_as_an_edge_into_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, engine = make_store()
        cause, supporting, opposing = new_uuid(), new_uuid(), new_uuid()
        monkeypatch.setattr(store, "emit_change", AsyncMock(return_value=(cause, ())))
        edge = AsyncMock()
        monkeypatch.setattr(store, "insert_edge_and_audit", edge)
        key = new_uuid()

        belief_id = await store.submit_belief(
            SubmitBelief(
                title="b",
                proved_by=[
                    Citation(
                        artifact_id=supporting,
                        artifact_kind="Experiment",
                        valence=0.8,
                    ),
                ],
                favored_by=[
                    Citation(
                        artifact_id=opposing,
                        artifact_kind="Experiment",
                        valence=-0.5,
                    ),
                ],
                account="tester@example.com",
            ),
            api_key_id=key,
            actor="alice",
        )

        proves, favors = edge.await_args_list
        assert proves.args == (engine.conn,)
        assert proves.kwargs == {
            "subject_id": belief_id,
            "subject_kind": "Belief",
            "to_id": supporting,
            "edge_kind": "proves",
            "api_key_id": key,
            "actor": "alice",
            "caused_by": cause,
            "require_to_kind": "Experiment",
            "cite_peer_as_from": True,
            "valence": 0.8,
        }
        assert favors.kwargs == {
            "subject_id": belief_id,
            "subject_kind": "Belief",
            "to_id": opposing,
            "edge_kind": "favors",
            "api_key_id": key,
            "actor": "alice",
            "caused_by": cause,
            "require_to_kind": "Experiment",
            "cite_peer_as_from": True,
            "valence": -0.5,
        }

    @pytest.mark.asyncio
    async def test_the_replay_probe_looks_up_the_submitted_key(self) -> None:
        conn = make_conn()
        winner, key = new_uuid(), new_uuid()
        queue_field_rows(
            conn,
            {"subject_id": winner, "change_kind": "created", "subject_kind": "Issue"},
        )
        store, _engine = make_store(conn)

        assert (
            await store.submit_issue(SubmitIssue(title="t", idempotency_key=key))
            == winner
        )
        assert conn.fetchrow.await_args_list[0].args[1:] == (key,)


class TestSubmitGenericAndOnConnContract:
    """``_submit_generic`` routes its arguments; ``_submit_on_conn`` writes them."""

    @pytest.mark.asyncio
    async def test_routes_every_argument_to_on_conn_on_a_shared_connection(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        on_conn = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_on_conn", on_conn)
        conn, key, row_id = make_conn(), new_uuid(), new_uuid()
        principal = Principal(email="p@e.com", role="viewer")
        req = SubmitIssue(title="t", account="a@e.com")
        pre, post = AsyncMock(), AsyncMock()

        await store._submit_generic(
            req,
            kind="Issue",
            api_key_id=key,
            actor="alice",
            extras={"x": 1},
            pre_insert=pre,
            post_insert=post,
            principal=principal,
            conn=conn,
            row_id=row_id,
        )

        on_conn.assert_awaited_once_with(
            conn,
            req,
            kind="Issue",
            api_key_id=key,
            actor="alice",
            extras={"x": 1},
            pre_insert=pre,
            post_insert=post,
            principal=principal,
            row_id=row_id,
        )

    @pytest.mark.asyncio
    async def test_opens_its_own_transaction_on_the_engine_connection(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, engine = make_store()
        on_conn = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_on_conn", on_conn)
        key = new_uuid()
        principal = Principal(email="p@e.com", role="viewer")
        req = SubmitIssue(title="t", account="a@e.com")
        pre, post = AsyncMock(), AsyncMock()

        await store._submit_generic(
            req,
            kind="Issue",
            api_key_id=key,
            actor="alice",
            extras={"x": 1},
            pre_insert=pre,
            post_insert=post,
            principal=principal,
            conn=None,
            row_id=UUID(int=9),
        )

        on_conn.assert_awaited_once_with(
            engine.conn,
            req,
            kind="Issue",
            api_key_id=key,
            actor="alice",
            extras={"x": 1},
            pre_insert=pre,
            post_insert=post,
            principal=principal,
            row_id=UUID(int=9),
        )

    @pytest.mark.asyncio
    async def test_a_collision_on_another_constraint_is_raised_not_replayed(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        violation = asyncpg.UniqueViolationError("duplicate key")
        violation.constraint_name = "uq_other"
        monkeypatch.setattr(store, "_submit_on_conn", AsyncMock(side_effect=violation))
        lookup = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_lookup_existing_by_change", lookup)
        req = SubmitIssue(title="t", idempotency_key=new_uuid(), account="a@e.com")

        with pytest.raises(asyncpg.UniqueViolationError):
            await store._submit_generic(
                req,
                kind="Issue",
                api_key_id=None,
                actor="system",
                extras=None,
                pre_insert=None,
                post_insert=None,
                principal=None,
                conn=None,
                row_id=None,
            )

        lookup.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_replay_probe_after_a_collision_uses_the_submitted_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        violation = asyncpg.UniqueViolationError("duplicate key")
        violation.constraint_name = "change_log_pkey"
        monkeypatch.setattr(store, "_submit_on_conn", AsyncMock(side_effect=violation))
        winner, key = new_uuid(), new_uuid()
        lookup = AsyncMock(return_value=winner)
        monkeypatch.setattr(store, "_lookup_existing_by_change", lookup)
        req = SubmitIssue(title="t", idempotency_key=key, account="a@e.com")

        assert (
            await store._submit_generic(
                req,
                kind="Issue",
                api_key_id=None,
                actor="system",
                extras=None,
                pre_insert=None,
                post_insert=None,
                principal=None,
                conn=None,
                row_id=None,
            )
            == winner
        )
        assert lookup.await_args is not None
        assert lookup.await_args.args[0] == key

    @pytest.mark.asyncio
    async def test_on_conn_writes_the_row_it_was_given_and_audits_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, engine = make_store()
        conn = engine.conn
        insert = AsyncMock()
        monkeypatch.setattr(submit, "insert_inquiry", insert)
        cause = new_uuid()
        emit = AsyncMock(return_value=(cause, ()))
        monkeypatch.setattr(store, "emit_change", emit)
        on_create = AsyncMock()
        monkeypatch.setattr(type(store.access_policy), "on_create", on_create)
        key = new_uuid()
        principal = Principal(email="p@e.com", role="viewer")
        req = SubmitIssue(
            title="t",
            account="a@e.com",
            status="complete",
            marginal_cost=Cost(agent_usd=0.25),
        )

        row_id = await store._submit_on_conn(
            conn,
            req,
            kind="Issue",
            api_key_id=key,
            actor="alice",
            extras=None,
            pre_insert=None,
            post_insert=None,
            principal=principal,
            row_id=None,
        )

        insert.assert_awaited_once()
        assert insert.await_args is not None
        assert insert.await_args.args[:3] == (conn, row_id, "Issue")
        assert insert.await_args.kwargs["status"] == "complete"
        on_create.assert_awaited_once_with(
            conn,
            principal=principal,
            resource=Resource(kind="inquiry", id=str(row_id), account="a@e.com"),
        )
        emit.assert_awaited_once_with(
            conn,
            api_key_id=key,
            actor="alice",
            subject_id=row_id,
            subject_kind="Issue",
            kind="created",
            reason="",
            marginal_cost=req.marginal_cost,
        )


class TestSubmitReplayAndDefaults:
    """Replay bookkeeping, the batch's default actor and an issue's kinds."""

    @pytest.mark.asyncio
    async def test_an_item_with_a_key_but_no_backdate_is_not_looked_up_for_replay(
        self,
    ) -> None:
        conn = make_conn()
        store, _engine = make_store(conn)

        await store.submit_batch(
            [SubmitIssue(title="a", idempotency_key=new_uuid(), account="a@e.com")],
        )

        assert not any("SELECT id FROM change_log" in sql for sql in executed_sql(conn))

    @pytest.mark.asyncio
    async def test_a_replayed_row_id_that_arrives_as_text_is_recognised(self) -> None:
        conn = make_conn()
        spent, modified = new_uuid(), datetime(2024, 3, 4, tzinfo=UTC)
        conn.fetch.return_value = [{"id": str(spent)}]
        store, _engine = make_store(conn)

        ids = await store.submit_batch(
            [
                SubmitIssue(
                    title="a",
                    idempotency_key=spent,
                    account="a@e.com",
                    created=modified,
                    modified=modified,
                ),
            ],
        )

        restamps = [
            call.args[1:]
            for call in conn.execute.call_args_list
            if call.args
            and call.args[0] == "UPDATE inquiries SET modified = $2 WHERE id = $1"
        ]
        assert restamps == [(ids[0], modified)]

    @pytest.mark.asyncio
    async def test_a_batch_item_without_an_actor_is_submitted_as_the_system(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        submitted = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "submit", submitted)

        await store.submit_batch([SubmitIssue(title="a", account="a@e.com")])

        assert submitted.await_args is not None
        assert submitted.await_args.kwargs["actor"] == "system"

    @pytest.mark.asyncio
    async def test_an_issue_stores_its_kinds_in_canonical_form(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        generic = AsyncMock(return_value=new_uuid())
        monkeypatch.setattr(store, "_submit_generic", generic)

        await store.submit_issue(
            SubmitIssue(
                title="i",
                issue_kind=["bug", "task", "bug"],
                account="a@e.com",
            ),
        )

        assert generic.await_args is not None
        assert generic.await_args.kwargs["extras"]["issue_kind"] == ("bug", "task")


class TestSubmitBatch:
    """``submit_batch`` is all-or-nothing in one shared transaction."""

    @pytest.mark.asyncio
    async def test_each_item_gets_its_own_actor_or_the_batch_actor_and_the_callers_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, engine = make_store()
        ids = [new_uuid(), new_uuid()]
        submitted = AsyncMock(side_effect=ids)
        monkeypatch.setattr(store, "submit", submitted)
        key, principal = new_uuid(), Principal(email="p@e.com", role="viewer")

        assert (
            await store.submit_batch(
                [
                    SubmitIssue(title="a", actor="bob", account="a@e.com"),
                    SubmitIssue(title="b", account="a@e.com"),
                ],
                api_key_id=key,
                actor="alice",
                session_audience="open",
                principal=principal,
            )
            == ids
        )

        first, second = submitted.await_args_list
        assert first.kwargs == {
            "api_key_id": key,
            "actor": "bob",
            "session_audience": "open",
            "principal": principal,
            "conn": engine.conn,
        }
        assert second.kwargs["actor"] == "alice"

    @pytest.mark.asyncio
    async def test_an_edge_is_written_with_its_valence_and_the_callers_key(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        source, target, key = new_uuid(), new_uuid(), new_uuid()
        monkeypatch.setattr(store, "submit", AsyncMock(side_effect=[source, target]))
        edge_write = AsyncMock()
        monkeypatch.setattr(store, "_add_edge_on_conn", edge_write)

        await store.submit_batch(
            [SubmitIssue(title="a"), SubmitIssue(title="b")],
            edges=[
                BatchEdge(from_index=0, to_index=1, edge_kind="proves", valence=0.4),
            ],
            api_key_id=key,
            actor="alice",
        )

        edge_write.assert_awaited_once()
        assert edge_write.await_args is not None
        assert edge_write.await_args.kwargs["valence"] == 0.4
        assert edge_write.await_args.kwargs["api_key_id"] == key
        assert edge_write.await_args.kwargs["from_id"] == source
        assert edge_write.await_args.kwargs["to_id"] == target

    @pytest.mark.asyncio
    async def test_commits_all_items_in_one_transaction(self) -> None:
        """A successful batch opens one tx, commits once, returns ids in order."""
        conn = make_conn()
        store, _engine = make_store(conn)
        ids = await store.submit_batch(
            [
                SubmitIssue(
                    title="i1",
                    idempotency_key=new_uuid(),
                    account="tester@example.com",
                ),
                SubmitArtifact(
                    title="a1",
                    idempotency_key=new_uuid(),
                    account="tester@example.com",
                ),
            ],
        )
        assert len(ids) == 2
        verbs = _tx_verbs(conn)
        assert verbs.count("BEGIN") == 1
        assert verbs.count("COMMIT") == 1
        assert "ROLLBACK" not in verbs

    @pytest.mark.asyncio
    async def test_failure_rolls_back_whole_batch(self) -> None:
        """An item failure rolls the single shared transaction back entirely."""
        conn = make_conn()
        inserts = {"n": 0}
        base = conn.execute.side_effect

        async def execute(sql: str, *args: object) -> object:
            if "INSERT INTO inquiries" in sql:
                inserts["n"] += 1
                if inserts["n"] == 2:
                    raise RuntimeError("boom")
            if base is None:
                return "OK"
            assert callable(base)
            result = base(sql, *args)
            assert inspect.isawaitable(result)
            return await cast(Awaitable[object], result)

        conn.execute.side_effect = execute
        store, _engine = make_store(conn)
        with pytest.raises(RuntimeError, match="boom"):
            await store.submit_batch(
                [
                    SubmitIssue(
                        title="i1",
                        idempotency_key=new_uuid(),
                        account="tester@example.com",
                    ),
                    SubmitArtifact(
                        title="a1",
                        idempotency_key=new_uuid(),
                        account="tester@example.com",
                    ),
                ],
            )
        verbs = _tx_verbs(conn)
        assert verbs.count("BEGIN") == 1
        assert verbs.count("ROLLBACK") == 1
        assert "COMMIT" not in verbs

    @pytest.mark.asyncio
    async def test_probes_reuse_held_connection_without_reentrant_acquire(self) -> None:
        """Per-item idempotency probes run on the held conn, never re-acquire.

        ``FakeEngine.acquire`` rejects a reentrant acquire (modeling the
        single-connection PGlite substrate). A batch whose per-item probes
        run inside the shared transaction therefore completes only if those
        probes reuse the held connection -- the regression that 500'd a
        live create when the probe re-acquired.
        """
        conn = make_conn()
        store, _engine = make_store(conn)
        # Completing at all is the assertion: a reentrant acquire would have
        # raised inside the batch. Confirm the whole batch ran under exactly
        # one acquire by counting its single BEGIN/COMMIT pair.
        ids = await store.submit_batch(
            [
                SubmitIssue(
                    title="i1",
                    idempotency_key=new_uuid(),
                    account="tester@example.com",
                ),
                SubmitArtifact(
                    title="a1",
                    idempotency_key=new_uuid(),
                    account="tester@example.com",
                ),
            ],
        )
        assert len(ids) == 2
        verbs = _tx_verbs(conn)
        assert verbs == ["BEGIN", "COMMIT"]

    @pytest.mark.asyncio
    async def test_every_item_is_given_the_audience_sessions_open_into(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store, _engine = make_store()
        submitted = cast(AsyncMockProtocol[UUID], AsyncMock(return_value=new_uuid()))
        monkeypatch.setattr(store, "submit", submitted)

        await store.submit_batch(
            [
                SubmitIssue(title="i1", account="tester@example.com"),
                SubmitAgentSession(title="s1", account="tester@example.com"),
            ],
            session_audience="staff",
        )

        audiences = [
            call.kwargs["session_audience"] for call in submitted.await_args_list
        ]
        assert audiences == ["staff", "staff"]

    @pytest.mark.asyncio
    async def test_a_session_in_a_batch_given_no_audience_rolls_the_batch_back(
        self,
    ) -> None:
        conn = make_conn()
        store, _engine = make_store(conn)

        with pytest.raises(TypeError, match="session_audience"):
            await store.submit_batch(
                [
                    SubmitIssue(
                        title="i1",
                        idempotency_key=new_uuid(),
                        account="tester@example.com",
                    ),
                    SubmitAgentSession(
                        title="s1",
                        idempotency_key=new_uuid(),
                        account="tester@example.com",
                    ),
                ],
            )

        verbs = _tx_verbs(conn)
        assert verbs.count("ROLLBACK") == 1
        assert "COMMIT" not in verbs

    # Edge wiring (index/UUID resolution + atomicity with rows) is proven
    # against real Postgres in submit_integration_test.py
    # ``test_submit_batch_creates_rows_and_edge_atomically`` -- the mock conn
    # cannot faithfully drive insert_edge's cycle-check / ON CONFLICT path.

    @pytest.mark.asyncio
    async def test_a_backdated_item_is_restamped_unless_its_key_was_spent(self) -> None:
        """A replayed row keeps the ``modified`` it has now; it may have been edited."""
        conn = make_conn()
        modified = datetime(2024, 3, 4, tzinfo=UTC)
        fresh, spent = new_uuid(), new_uuid()
        conn.fetch.return_value = [{"id": spent}]
        store, _engine = make_store(conn)

        ids = await store.submit_batch(
            [
                SubmitIssue(
                    title=title,
                    idempotency_key=key,
                    account="tester@example.com",
                    created=modified,
                    modified=modified,
                )
                for title, key in (("fresh", fresh), ("spent", spent))
            ],
        )

        probe = next(
            call.args
            for call in conn.fetch.call_args_list
            if call.args
            and call.args[0] == "SELECT id FROM change_log WHERE id = ANY($1)"
        )
        assert probe[1] == [fresh, spent]
        restamped = [
            call.args[1:]
            for call in conn.execute.call_args_list
            if call.args
            and call.args[0] == "UPDATE inquiries SET modified = $2 WHERE id = $1"
        ]
        # Each submit stamps its own row; after the edges, the batch stamps again
        # only the rows whose key no earlier submit spent.
        assert restamped == [(ids[0], modified), (ids[1], modified), (ids[0], modified)]

    @pytest.mark.asyncio
    async def test_retried_item_short_circuits_without_reinsert(self) -> None:
        """An item whose key already exists returns the prior id, no insert."""
        conn = make_conn()
        winner = new_uuid()
        key = new_uuid()
        queue_field_rows(
            conn,
            {"subject_id": winner, "change_kind": "created", "subject_kind": "Issue"},
        )
        store, _engine = make_store(conn)
        ids = await store.submit_batch([SubmitIssue(title="i1", idempotency_key=key)])
        assert ids == [winner]
        assert not any(
            isinstance(call.args[0], str) and "INSERT INTO inquiries" in call.args[0]
            for call in conn.execute.call_args_list
            if call.args
        )


@pytest.mark.asyncio
async def test_codechange_carries_its_sha_to_the_insert_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _engine = make_store()
    row_id = new_uuid()
    generic = AsyncMock(return_value=row_id)
    monkeypatch.setattr(store, "_submit_generic", generic)
    body = SubmitCodeChange(title="change", sha="a" * 40, account="t@e")

    assert await store.submit_codechange(body, actor="author") == row_id

    generic.assert_awaited_once_with(
        body,
        kind="CodeChange",
        api_key_id=None,
        actor="author",
        extras={"codechange_sha": "a" * 40},
        principal=None,
        conn=None,
    )


@pytest.mark.asyncio
async def test_a_batch_stamps_the_producer_as_part_of_creating_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, engine = make_store()
    session, key = new_uuid(), new_uuid()
    edge_write = AsyncMock(return_value=(None, True))
    monkeypatch.setattr(store, "_add_edge_on_conn", edge_write)

    (made,) = await store.submit_batch(
        [SubmitIssue(title="new", account="tester@example.com")],
        api_key_id=key,
        actor="author",
        producer_session=session,
    )
    await store.submit_issue(
        SubmitIssue(title="unrelated", account="tester@example.com"),
    )

    (edge,) = edge_write.await_args_list
    assert edge.args == (engine.conn,)
    assert edge.kwargs["from_id"] == made
    assert edge.kwargs["to_id"] == session
    assert edge.kwargs["edge_kind"] == "produced_by"
    assert edge.kwargs["api_key_id"] == key
    assert edge.kwargs["actor"] == "author"


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed", [False, True])
async def test_batch_edges_resolve_ids_and_forward_edge_metadata(
    monkeypatch: pytest.MonkeyPatch,
    indexed: bool,
) -> None:
    store, engine = make_store()
    source, target = new_uuid(), new_uuid()
    submitted = AsyncMock(side_effect=[source, target])
    edge_write = AsyncMock()
    monkeypatch.setattr(store, "submit", submitted)
    monkeypatch.setattr(store, "_add_edge_on_conn", edge_write)
    edge = BatchEdge(
        from_index=0 if indexed else None,
        to_index=1 if indexed else None,
        from_id=None if indexed else source,
        to_id=None if indexed else target,
        edge_kind="requires",
        priority=2,
        note="dependency",
        labels=["ready"],
    )

    assert await store.submit_batch(
        [SubmitIssue(title="a"), SubmitIssue(title="b")],
        edges=[edge],
        actor="author",
    ) == [source, target]

    edge_write.assert_awaited_once_with(
        engine.conn,
        from_id=source,
        to_id=target,
        edge_kind="requires",
        priority=2,
        note="dependency",
        valence=edge.valence,
        labels=edge.labels,
        api_key_id=None,
        actor="author",
    )


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
