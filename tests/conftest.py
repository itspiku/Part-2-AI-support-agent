import asyncio
import os
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import psycopg
import pytest

from standin_store import demo
from standin_store.app import create_standin
from support_agent.agent.llm import LLM, Completed, TextDelta
from support_agent.api import Services, create_app
from support_agent.config import Settings
from support_agent.db import Database, new_event_loop
from support_agent.dev import as_role, empty_database, local_postgres, prepare
from support_agent.embeddings import HashEmbedder
from support_agent.payments import PaymentGateway, PaymentResult, PaymentUnknown
from support_agent.store_client import StoreClient


def pytest_asyncio_loop_factories(config: pytest.Config, item: pytest.Item):
    return {"default": new_event_loop}


@pytest.fixture(scope="session")
def admin_url(tmp_path_factory: pytest.TempPathFactory) -> str:
    url = os.environ.get("TEST_ADMIN_DATABASE_URL") or local_postgres(
        tmp_path_factory.mktemp("postgres")
    )
    prepare(url)
    with psycopg.connect(url, autocommit=True) as conn:
        # Throwaway data, so skip waiting for the disk.
        conn.execute("alter system set fsync = off")
        conn.execute("alter system set synchronous_commit = off")
        conn.execute("select pg_reload_conf()")
    return url


@pytest.fixture
def clean_database(admin_url: str) -> Iterator[str]:
    empty_database(admin_url)
    demo.seed_store(admin_url)
    yield admin_url


class CountingPayments:
    """Remembers every refund, like a real provider, and can be told to misbehave."""

    def __init__(self) -> None:
        self.paid: dict[str, int] = {}
        self.calls = 0
        self.lose_answers = 0
        self.next_status = "succeeded"

    async def refund(
        self, *, refund_id: str, store_id: str, payment_ref: str, amount_cents: int
    ) -> PaymentResult:
        self.calls += 1
        await asyncio.sleep(0)
        self.paid.setdefault(refund_id, amount_cents)
        if self.lose_answers:
            self.lose_answers -= 1
            raise PaymentUnknown("timeout")
        return PaymentResult(status=self.next_status, provider_refund_id=f"re_{refund_id[:8]}")


class ScriptedLLM:
    """Plays back fixed replies and keeps what it was sent."""

    model = "scripted"

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[list[dict[str, Any]]] = []

    async def stream(self, *, system: str, tools: Any, messages: Any) -> AsyncIterator[Any]:
        self.requests.append([dict(m) for m in messages])
        reply = self.replies.pop(0) if self.replies else say("Done.")
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, Completed):
            yield reply
            return
        for block in reply:
            if block["type"] == "text":
                yield TextDelta(text=block["text"])
        stop = "tool_use" if any(b["type"] == "tool_use" for b in reply) else "end_turn"
        yield Completed(content=reply, stop_reason=stop, model=self.model)


def say(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text}]


def use(name: str, **arguments: Any) -> list[dict[str, Any]]:
    use.count += 1  # type: ignore[attr-defined]
    return [{"type": "tool_use", "id": f"t{use.count}", "name": name, "input": arguments}]  # type: ignore[attr-defined]


use.count = 0  # type: ignore[attr-defined]


class World:
    """The running app plus shortcuts for acting as the demo people."""

    def __init__(self, http: httpx.AsyncClient, services: Services, payments: Any, admin: str):
        self.http = http
        self.services = services
        self.payments = payments
        self.admin = admin
        self._tokens: dict[tuple[str, str], str] = {}

    async def call(
        self, person: str, method: str, path: str, body: Any = None, store: str | None = None
    ) -> httpx.Response:
        store = store or next(s for p, s, *_ in demo.PEOPLE if p == person)
        if (store, person) not in self._tokens:
            login = await self.http.post(
                "/standin/demo/login", json={"store_id": store, "person_id": person}
            )
            self._tokens[store, person] = login.json()["token"]
        headers = {"Authorization": f"Bearer {self._tokens[store, person]}"}
        return await self.http.request(method, path, json=body, headers=headers)

    async def new_chat(self, person: str = "maya") -> str:
        return str((await self.call(person, "POST", "/api/conversations")).json()["id"])

    async def say(self, chat: str, text: str, person: str = "maya") -> httpx.Response:
        return await self.call(
            person, "POST", f"/api/conversations/{chat}/messages", {"text": text}
        )

    async def chat(self, chat: str, person: str = "maya") -> dict[str, Any]:
        response = await self.call(person, "GET", f"/api/conversations/{chat}")
        assert response.status_code == 200, response.text
        return dict(response.json())

    async def last_reply(self, chat: str, person: str = "maya") -> str:
        messages = (await self.chat(chat, person))["messages"]
        return str([m for m in messages if m["from"] == "assistant"][-1]["text"])

    async def confirmed_refund(self, text: str = "I want a refund for the jacket, order 1001"):
        """A refund the customer has confirmed, waiting for staff. Returns (chat, refund id)."""
        chat = await self.new_chat()
        await self.say(chat, text)
        refund = (await self.chat(chat))["refunds"][-1]
        response = await self.call("maya", "POST", f"/api/refunds/{refund['id']}/confirm")
        assert response.status_code == 204, response.text
        return chat, refund["id"]

    def sql(self, query: str, *params: Any) -> list[tuple[Any, ...]]:
        """Look at the database directly, as its owner."""
        with psycopg.connect(self.admin, autocommit=True) as conn:
            cursor = conn.execute(query.encode(), params)
            return cursor.fetchall() if cursor.description else []


StartWorld = Callable[..., Any]


@pytest.fixture
def start_world(clean_database: str) -> StartWorld:
    @asynccontextmanager
    async def start(
        llm: LLM | None = None, payments: PaymentGateway | None = None, **overrides: Any
    ) -> AsyncIterator[World]:
        settings = Settings(
            _env_file=None,
            demo_mode=True,
            database_url=as_role(clean_database, "support_app"),
            max_messages_per_minute=overrides.pop("max_messages_per_minute", 1000),
            **overrides,
        )
        standin_db = Database(as_role(clean_database, "standin_app"))
        standin = create_standin(
            standin_db,
            api_token=settings.store_api_token.get_secret_value(),
            jwt_secret=settings.jwt_secret.get_secret_value(),
        )
        store = StoreClient(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(standin),
                base_url="http://store/",
                headers={"Authorization": f"Bearer {settings.store_api_token.get_secret_value()}"},
            )
        )
        gateway = payments or CountingPayments()
        services = Services(
            settings, store=store, llm=llm, payments=gateway, embedder=HashEmbedder()
        )

        @asynccontextmanager
        async def alongside() -> AsyncIterator[None]:
            await standin_db.open()
            await demo.publish_demo_policies(services.policies)
            yield
            await standin_db.close()

        app = create_app(services, alongside=alongside, recover=False)
        app.mount("/standin", standin)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://app", timeout=30
            ) as http,
        ):
            yield World(http, services, gateway, clean_database)

    return start


@pytest.fixture
async def world(start_world: StartWorld) -> AsyncIterator[World]:
    async with start_world() as running:
        yield running
