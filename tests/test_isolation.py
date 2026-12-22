"""One store must never see another's data, and one customer never another's."""

import psycopg
import pytest

from support_agent.db import Database
from support_agent.dev import as_role

from .conftest import World


async def test_every_table_with_a_store_is_protected(world: World) -> None:
    unprotected = world.sql(
        "select c.oid::regclass::text from pg_class c join pg_namespace n on n.oid = c.relnamespace"
        " join pg_attribute a on a.attrelid = c.oid and a.attname = 'store_id'"
        " where n.nspname in ('agent', 'standin') and c.relkind = 'r'"
        " and not (c.relrowsecurity and c.relforcerowsecurity)"
    )
    assert unprotected == []


async def test_database_hides_other_stores_and_customers(world: World) -> None:
    chat, _ = await world.confirmed_refund()
    db = world.services.db
    tables = ["conversations", "messages", "refunds", "audit_log"]

    async def visible(conn: psycopg.AsyncConnection) -> list[int]:
        counts = []
        for table in tables:
            row = await (await conn.execute(f"select count(*) as n from agent.{table}")).fetchone()  # noqa: S608
            counts.append(row["n"])
        return counts

    async with db.as_customer("north", "maya") as conn:
        assert all(n > 0 for n in await visible(conn))
    async with db.as_customer("north", "tom") as conn:
        assert await visible(conn) == [0, 0, 0, 0]
    async with db.unscoped() as conn:
        assert await visible(conn) == [0, 0, 0, 0]
    async with db.as_staff("volt") as conn:
        assert (await visible(conn))[:3] == [0, 0, 0]
        changed = await conn.execute(
            "update agent.conversations set status = 'closed' where id = %s", (chat,)
        )
        assert changed.rowcount == 0


async def test_a_store_cannot_write_into_another(world: World) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        async with world.services.db.as_staff("volt") as conn:
            await conn.execute(
                "insert into agent.conversations (store_id, customer_id, customer_name)"
                " values ('north', 'maya', 'x')"
            )


@pytest.mark.parametrize(
    "change",
    [
        "update agent.audit_log set action = 'x'",
        "delete from agent.audit_log",
        "truncate agent.audit_log",
        "delete from agent.messages",
        "alter table agent.refunds disable row level security",
    ],
)
async def test_the_action_log_and_protections_cannot_be_changed(world: World, change: str) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        async with world.services.db.as_staff("north") as conn:
            await conn.execute(change)


async def test_app_refuses_to_start_with_a_role_that_skips_protection(admin_url: str) -> None:
    db = Database(admin_url)
    with pytest.raises(RuntimeError, match="bypass"):
        await db.open()


async def test_scope_does_not_leak_through_the_connection_pool(admin_url: str) -> None:
    db = Database(as_role(admin_url, "support_app"), max_size=1)
    await db.open()
    async with db.as_staff("north"):
        pass
    async with db.unscoped() as conn:
        row = await (await conn.execute("select agent.current_store() as store")).fetchone()
    await db.close()
    assert row["store"] is None


async def test_api_hides_other_peoples_chats_and_refunds(world: World) -> None:
    chat, refund = await world.confirmed_refund()
    for person in ("tom", "priya"):
        assert (await world.call(person, "GET", f"/api/conversations/{chat}")).status_code == 404
        assert (await world.say(chat, "hello", person)).status_code == 404
        cancel = await world.call(person, "POST", f"/api/refunds/{refund}/cancel")
        assert cancel.status_code == 404
    other_store = await world.call("viktor", "GET", f"/api/staff/conversations/{chat}")
    assert other_store.status_code == 404
    approve = await world.call("viktor", "POST", f"/api/staff/refunds/{refund}/approve", {})
    assert approve.status_code == 404
    assert (await world.call("viktor", "GET", "/api/staff/inbox")).json()["refunds"] == []
    assert world.payments.paid == {}


async def test_roles_and_bad_sessions_are_enforced(world: World) -> None:
    assert (await world.call("maya", "GET", "/api/staff/inbox")).status_code == 403
    assert (await world.call("nora", "POST", "/api/conversations")).status_code == 403
    assert (await world.http.get("/api/staff/inbox")).status_code == 401
    forged = {"Authorization": "Bearer eyJhbGciOiJub25lIn0.eyJyb2xlIjoib3duZXIifQ."}
    assert (await world.http.get("/api/staff/inbox", headers=forged)).status_code == 401


async def test_store_api_needs_the_service_token(world: World) -> None:
    response = await world.http.get("/standin/v1/stores/north/customers/maya/orders")
    assert response.status_code == 401
