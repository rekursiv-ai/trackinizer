"""Unit contracts for access-group writes on the caller's connection."""

from __future__ import annotations

import pytest

from trackinizer.conftest import make_conn, make_store, new_uuid, set_field_row
from trackinizer.server.store.access_group import (
    insert_access_group,
    set_access_group_controls,
)
from trackinizer.types.errors import ConflictError, NotFoundError


@pytest.mark.asyncio
async def test_insert_writes_controls_and_a_created_audit() -> None:
    conn = make_conn()
    store, _ = make_store(conn)
    group, reader, writer, key = (new_uuid() for _ in range(4))
    async with store.engine.acquire() as held:
        await insert_access_group(
            held,
            group,
            title="reviewers",
            account="ada@example.com",
            read_group=reader,
            write_group=writer,
            system=True,
            domain="example.com",
            actor="ada",
            api_key_id=key,
        )
    insert, audit = conn.execute.call_args_list
    columns = str(insert.args[0]).split("(", 1)[1].split(")", 1)[0].split(", ")
    values = dict(zip(columns[4:], insert.args[4:], strict=True))
    assert insert.args[1:4] == (group, "AccessGroup", None)
    assert values["accessgroup_read_group"] == reader
    assert values["accessgroup_write_group"] == writer
    assert values["accessgroup_system"] is True
    assert values["accessgroup_domain"] == "example.com"
    assert audit.args[2:7] == (key, "ada", group, "AccessGroup", "created")


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_controls_refuse_missing_and_wrong_kind(*, missing: bool) -> None:
    conn = make_conn()
    set_field_row(conn, None if missing else {"kind": "Issue"})
    store, _ = make_store(conn)
    group = new_uuid()
    async with store.engine.acquire() as held:
        # Either refusal names the row it is about.
        with pytest.raises(
            NotFoundError if missing else ConflictError,
            match=str(group),
        ):
            await set_access_group_controls(
                held,
                group,
                read_group=new_uuid(),
                write_group=new_uuid(),
                actor="ada",
            )
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [("read",), ("write",), ("read", "write")])
async def test_only_moved_controls_are_written_and_audited_in_read_write_order(
    moved: tuple[str, ...],
) -> None:
    conn = make_conn()
    group, key = new_uuid(), new_uuid()
    before = {"read": new_uuid(), "write": new_uuid()}
    after = {side: new_uuid() if side in moved else before[side] for side in before}
    set_field_row(
        conn,
        {
            "kind": "AccessGroup",
            "accessgroup_read_group": before["read"],
            "accessgroup_write_group": before["write"],
        },
    )
    store, _ = make_store(conn)
    async with store.engine.acquire() as held:
        changed = await set_access_group_controls(
            held,
            group,
            read_group=after["read"],
            write_group=after["write"],
            actor="ada",
            api_key_id=key,
        )
    assert conn.fetchrow.call_args_list[0].args == (
        (
            "SELECT kind, accessgroup_read_group, accessgroup_write_group "
            "FROM inquiries WHERE id = $1 FOR UPDATE"
        ),
        group,
    )
    audits = [c for c in conn.execute.call_args_list if "change_log" in str(c.args[0])]
    statements = {
        "read": (
            "UPDATE inquiries SET accessgroup_read_group = $1, "
            "modified = clock_timestamp() WHERE id = $2"
        ),
        "write": (
            "UPDATE inquiries SET accessgroup_write_group = $1, "
            "modified = clock_timestamp() WHERE id = $2"
        ),
    }
    assert [c.args for c in conn.execute.call_args_list if c not in audits] == [
        (statements[side], after[side], group) for side in moved
    ]
    assert changed == tuple(c.args[1] for c in audits)
    for audit, side in zip(audits, moved, strict=True):
        columns = str(audit.args[0]).split("(", 1)[1].split(")", 1)[0].split(", ")
        logged = dict(zip(columns, audit.args[1:], strict=True))
        audited = {
            "api_key_id": key,
            "actor": "ada",
            "subject_id": group,
            "subject_kind": "AccessGroup",
            "kind": f"accessgroup_{side}_group",
            f"old_accessgroup_{side}_group": before[side],
            f"new_accessgroup_{side}_group": after[side],
        }
        assert {name: logged[name] for name in audited} == audited


@pytest.mark.asyncio
async def test_unchanged_controls_emit_nothing() -> None:
    conn = make_conn()
    reader, writer = new_uuid(), new_uuid()
    set_field_row(
        conn,
        {
            "kind": "AccessGroup",
            "accessgroup_read_group": reader,
            "accessgroup_write_group": writer,
        },
    )
    store, _ = make_store(conn)
    async with store.engine.acquire() as held:
        assert (
            await set_access_group_controls(
                held,
                new_uuid(),
                read_group=reader,
                write_group=writer,
                actor="ada",
            )
            == ()
        )
    conn.execute.assert_not_awaited()


if __name__ == "__main__":
    from trackinizer.lib.testing.runner import test_main

    test_main(__file__)
