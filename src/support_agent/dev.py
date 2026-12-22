"""Run everything locally with one command: uv run python -m support_agent.dev

Starts a private Postgres in .data/ (no Docker needed), the stand-in store and the agent.
Set AGENT_ADMIN_DATABASE_URL to use your own Postgres instead.
"""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import uvicorn
from fastapi import FastAPI

from standin_store import demo
from standin_store.app import create_standin

from .api import Services, create_app, serve_web
from .config import Settings
from .db import MIGRATIONS, Database, migrate, new_event_loop

ROLES = ["support_app", "standin_app"]


def as_role(url: str, role: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=f"{role}@{host}"))


def local_postgres(directory: Path) -> str:
    import pixeltable_pgserver

    directory.mkdir(parents=True, exist_ok=True)
    server = pixeltable_pgserver.get_server(directory, cleanup_mode="stop")  # type: ignore[attr-defined]
    url: str = server.get_uri()
    return url


def prepare(admin_url: str) -> None:
    migrate(admin_url, [MIGRATIONS, demo.MIGRATIONS], ROLES)


def empty_database(admin_url: str) -> None:
    """Delete every row. Only for throwaway databases in tests and evals."""
    with psycopg.connect(admin_url, autocommit=True) as conn:
        tables = conn.execute(
            "select format('%I.%I', schemaname, tablename) from pg_tables"
            " where schemaname in ('agent', 'standin')"
        ).fetchall()
        # Much faster than truncate on Windows. Skips foreign keys, as everything goes.
        conn.execute("set session_replication_role = replica")
        for (table,) in tables:
            conn.execute(f"delete from {table}".encode())  # noqa: S608


def build_demo(admin_url: str, settings: Settings, services: Services | None = None) -> FastAPI:
    """The agent and the stand-in store on one port, talking to each other over HTTP."""
    services = services or Services(settings)
    standin_db = Database(as_role(admin_url, "standin_app"))

    @asynccontextmanager
    async def standin() -> AsyncIterator[None]:
        await standin_db.open()
        await demo.publish_demo_policies(services.policies)
        yield
        await standin_db.close()

    app = create_app(services, alongside=standin)
    app.mount(
        "/standin",
        create_standin(
            standin_db,
            api_token=settings.store_api_token.get_secret_value(),
            jwt_secret=settings.jwt_secret.get_secret_value(),
        ),
    )
    serve_web(app)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    data = Path(__file__).parents[2] / ".data"
    os.environ.setdefault("FASTEMBED_CACHE_PATH", str(data / "models"))
    port = int(os.environ.get("PORT", "8000"))
    admin_url = os.environ.get("AGENT_ADMIN_DATABASE_URL") or local_postgres(data / "postgres")
    settings = Settings(
        demo_mode=True,
        database_url=as_role(admin_url, "support_app"),
        store_api_url=f"http://127.0.0.1:{port}/standin",
    )
    prepare(admin_url)
    payments = None
    if settings.payment_mode == "stripe" and settings.stripe_secret_key:
        with psycopg.connect(admin_url) as conn:
            empty = not conn.execute("select 1 from standin.stores limit 1").fetchone()
        if empty:
            payments = demo.create_stripe_test_payments(
                settings.stripe_secret_key.get_secret_value()
            )
    demo.seed_store(admin_url, payments)

    app = build_demo(admin_url, settings)
    print(
        f"\n  Open http://localhost:{port}\n  Assistant: {settings.llm_mode}"
        f"   Payments: {settings.payment_mode}\n"
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    loop = new_event_loop()
    try:
        loop.run_until_complete(server.serve())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
