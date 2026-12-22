"""Database access. All app queries run inside a transaction scoped to one store."""

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from pgvector.psycopg import register_vector_async
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

Conn = AsyncConnection[DictRow]
MIGRATIONS = Path(__file__).parent / "migrations"


def new_event_loop() -> asyncio.AbstractEventLoop:
    """psycopg's async mode does not support Windows' default (proactor) event loop."""
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()


class Database:
    def __init__(self, url: str, max_size: int = 10) -> None:
        self._pool: AsyncConnectionPool[Conn] = AsyncConnectionPool(
            url,
            open=False,
            min_size=1,
            max_size=max_size,
            kwargs={"row_factory": dict_row},
            configure=_configure,
        )

    async def open(self) -> None:
        await self._pool.open(wait=True, timeout=15)
        async with self._pool.connection() as conn:
            row = await (
                await conn.execute(
                    "select rolsuper or rolbypassrls as unsafe from pg_roles"
                    " where rolname = current_user"
                )
            ).fetchone()
        if row is None or row["unsafe"]:
            await self._pool.close()
            raise RuntimeError("The app's database role can bypass row-level security")

    async def close(self) -> None:
        await self._pool.close()

    @asynccontextmanager
    async def as_staff(self, store_id: str) -> AsyncIterator[Conn]:
        """Staff and system work: every row of one store."""
        async with self._scoped(store_id, "staff", "") as conn:
            yield conn

    @asynccontextmanager
    async def as_customer(self, store_id: str, customer_id: str) -> AsyncIterator[Conn]:
        """Customer work: only this customer's rows in one store."""
        async with self._scoped(store_id, "customer", customer_id) as conn:
            yield conn

    @asynccontextmanager
    async def unscoped(self) -> AsyncIterator[Conn]:
        """No store selected, so RLS hides every row. Only for cross-store id lookups and health."""
        async with self._pool.connection() as conn, conn.transaction():
            yield conn

    @asynccontextmanager
    async def _scoped(self, store_id: str, actor: str, customer_id: str) -> AsyncIterator[Conn]:
        if not store_id:
            raise ValueError("store_id is required")
        async with self._pool.connection() as conn, conn.transaction():
            # "true" makes the settings local to this transaction, so nothing leaks via the pool.
            await conn.execute(
                "select set_config('app.store_id', %s, true), set_config('app.actor', %s, true),"
                " set_config('app.customer_id', %s, true)",
                (store_id, actor, customer_id),
            )
            yield conn


async def _configure(conn: Conn) -> None:
    await register_vector_async(conn)
    await conn.commit()


async def write_audit(
    conn: Conn,
    *,
    store_id: str,
    actor_type: str,
    actor_id: str,
    action: str,
    customer_id: str | None = None,
    conversation_id: UUID | None = None,
    refund_id: UUID | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    await conn.execute(
        "insert into agent.audit_log (store_id, customer_id, conversation_id, refund_id,"
        " actor_type, actor_id, action, detail) values (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            store_id,
            customer_id,
            conversation_id,
            refund_id,
            actor_type,
            actor_id,
            action,
            Jsonb(detail or {}),
        ),
    )


def migrate(admin_url: str, directories: list[Path], roles: list[str]) -> None:
    """Apply pending .sql files as the owner. Safe to run repeatedly and from several processes."""
    with psycopg.connect(admin_url) as conn:
        conn.execute("select pg_advisory_xact_lock(727274)")
        for role in roles:
            exists = conn.execute("select 1 from pg_roles where rolname = %s", (role,)).fetchone()
            if not exists:
                conn.execute(
                    psycopg.sql.SQL("create role {} login").format(psycopg.sql.Identifier(role))
                )
        conn.execute(
            "create table if not exists public.applied_migrations"
            " (name text primary key, applied_at timestamptz not null default now())"
        )
        for directory in directories:
            for path in sorted(directory.glob("*.sql")):
                name = f"{directory.parent.name}/{path.name}"
                done = conn.execute(
                    "select 1 from public.applied_migrations where name = %s", (name,)
                ).fetchone()
                if done:
                    continue
                conn.execute(path.read_text(encoding="utf-8").encode())
                conn.execute("insert into public.applied_migrations (name) values (%s)", (name,))
