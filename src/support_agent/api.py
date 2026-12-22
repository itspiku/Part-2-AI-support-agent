"""HTTP API for the customer chat, the staff inbox and Stripe's webhooks."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

import stripe
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from .agent.llm import LLM, ClaudeLLM, OfflineLLM
from .agent.loop import Agent, TurnRefused
from .agent.tools import Toolbox, open_handover
from .auth import Session, read_session
from .config import Settings
from .db import Conn, Database, write_audit
from .embeddings import Embedder, make_embedder
from .payments import PaymentGateway, SimulatedPayments, StripePayments, from_stripe
from .policies import PolicyBundle, PolicyMismatch, PolicyStore
from .refunds import RefundConflict, RefundNotFound, RefundService
from .store_client import StoreClient, StoreError

log = logging.getLogger(__name__)
WEB = Path(__file__).parents[2] / "web" / "dist"


class SendMessage(BaseModel):
    text: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class Approve(BaseModel):
    note: str = Field(default="", max_length=500)


class Reject(BaseModel):
    note: str = Field(min_length=1, max_length=500, pattern=r"\S")


class Services:
    """Everything the API needs, built once at startup."""

    def __init__(
        self,
        settings: Settings,
        *,
        store: StoreClient | None = None,
        llm: LLM | None = None,
        payments: PaymentGateway | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        self.settings = settings
        self.db = Database(settings.database_url)
        self.store = store or StoreClient.connect(
            settings.store_api_url.rstrip("/") + "/", settings.store_api_token.get_secret_value()
        )
        if payments is None:
            if settings.payment_mode == "stripe" and settings.stripe_secret_key:
                payments = StripePayments(settings.stripe_secret_key.get_secret_value())
            else:
                payments = SimulatedPayments(self.store)
        if llm is None:
            llm = (
                ClaudeLLM(settings.model, settings.effort)
                if settings.llm_mode == "claude"
                else OfflineLLM()
            )
        self.llm = llm
        self.policies = PolicyStore(self.db, embedder or make_embedder(settings.embedder))
        self.refunds = RefundService(self.db, self.store, payments)
        self.agent = Agent(
            self.db, llm, Toolbox(self.db, self.store, self.policies, self.refunds), settings
        )
        self.tasks: set[asyncio.Task[None]] = set()

    def in_background(self, work: Awaitable[None]) -> None:
        task: asyncio.Task[None] = asyncio.ensure_future(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)


async def _recover_forever(services: Services) -> None:
    while True:
        try:
            await services.refunds.recover()
        except Exception:
            log.exception("Refund recovery failed")
        await asyncio.sleep(60)


def create_app(
    services: Services,
    *,
    alongside: Callable[[], AbstractAsyncContextManager[None]] = nullcontext,
    recover: bool = True,
) -> FastAPI:
    settings = services.settings
    db = services.db

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await db.open()
        async with alongside():
            recovery = asyncio.create_task(_recover_forever(services)) if recover else None
            yield
            if recovery:
                recovery.cancel()
            if services.tasks:
                await asyncio.wait(services.tasks, timeout=20)
            await services.store.close()
        await db.close()

    app = FastAPI(title="Support agent", lifespan=lifespan)

    # --- Who is asking -------------------------------------------------------------------------

    async def session(authorization: Annotated[str, Header()] = "") -> Session:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "Please sign in")
        return read_session(token, settings.jwt_secret.get_secret_value())

    async def customer(who: Annotated[Session, Depends(session)]) -> Session:
        if who.is_staff:
            raise HTTPException(403, "Customers only")
        return who

    async def staff(who: Annotated[Session, Depends(session)]) -> Session:
        if not who.is_staff:
            raise HTTPException(403, "Staff only")
        return who

    Customer = Annotated[Session, Depends(customer)]
    Staff = Annotated[Session, Depends(staff)]

    # --- Errors that are safe to show ----------------------------------------------------------

    def shows(status: int) -> Callable[[Request, Exception], Awaitable[Response]]:
        async def handler(_: Request, error: Exception) -> Response:
            return JSONResponse({"detail": str(error) or "Not found"}, status)

        return handler

    app.add_exception_handler(RefundConflict, shows(409))
    app.add_exception_handler(RefundNotFound, shows(404))
    app.add_exception_handler(PermissionError, shows(403))
    app.add_exception_handler(PolicyMismatch, shows(422))
    app.add_exception_handler(StoreError, shows(503))

    # --- Customer chat -------------------------------------------------------------------------

    @app.post("/api/conversations", status_code=201)
    async def start_chat(who: Customer) -> dict[str, Any]:
        async with db.as_customer(who.store_id, who.person_id) as conn:
            row = await (
                await conn.execute(
                    "insert into agent.conversations (store_id, customer_id, customer_name)"
                    " values (%s, %s, %s) returning id",
                    (who.store_id, who.person_id, who.name),
                )
            ).fetchone()
        assert row is not None  # noqa: S101
        return {"id": row["id"]}

    @app.get("/api/conversations/{chat_id}")
    async def read_chat(chat_id: UUID, who: Customer) -> dict[str, Any]:
        async with db.as_customer(who.store_id, who.person_id) as conn:
            return await _chat_view(conn, chat_id, for_staff=False)

    @app.post("/api/conversations/{chat_id}/messages")
    async def send(chat_id: UUID, body: SendMessage, who: Customer) -> StreamingResponse:
        try:
            answering = await services.agent.begin(who, chat_id, body.text.strip())
        except TurnRefused as refusal:
            raise HTTPException(refusal.status, str(refusal)) from refusal

        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def answer() -> None:
            try:
                if answering:
                    await services.agent.run(who, chat_id, queue.put)
                else:
                    await queue.put({"type": "with_staff"})
            finally:
                await queue.put(None)

        # Runs on its own, so closing the browser mid-reply can't leave the chat half done.
        services.in_background(answer())

        async def events() -> AsyncIterator[str]:
            while (event := await queue.get()) is not None:
                yield f"data: {json.dumps(event)}\n\n"
            yield 'data: {"type": "done"}\n\n'

        return StreamingResponse(
            events(), media_type="text/event-stream", headers={"Cache-Control": "no-store"}
        )

    @app.post("/api/conversations/{chat_id}/handover", status_code=204)
    async def ask_for_person(chat_id: UUID, who: Customer) -> None:
        async with db.as_customer(who.store_id, who.person_id) as conn:
            chat = await _find_chat(conn, chat_id)
            if chat["status"] == "closed":
                raise HTTPException(409, "This chat is closed")
            await open_handover(
                conn,
                who,
                chat_id,
                "customer_asked",
                "The customer pressed the button to talk to a person.",
                by_assistant=False,
            )

    @app.post("/api/refunds/{refund_id}/confirm", status_code=204)
    async def confirm(refund_id: UUID, who: Customer) -> None:
        await services.refunds.confirm(who, refund_id)

    @app.post("/api/refunds/{refund_id}/cancel", status_code=204)
    async def cancel(refund_id: UUID, who: Customer) -> None:
        await services.refunds.cancel(who, refund_id)

    # --- Staff inbox ---------------------------------------------------------------------------

    @app.get("/api/staff/inbox")
    async def inbox(who: Staff) -> dict[str, Any]:
        async with db.as_staff(who.store_id) as conn:
            refunds = await (
                await conn.execute(
                    "select r.id, r.conversation_id, r.order_number, r.amount_cents, r.currency,"
                    " r.lines, r.reason, r.customer_note, r.status, r.confirmed_at, r.decided_by,"
                    " r.decision_note, r.failure, r.provider_refund_id, r.updated_at,"
                    " c.customer_name from agent.refunds r"
                    " join agent.conversations c on c.id = r.conversation_id"
                    " where r.status not in ('awaiting_customer', 'cancelled')"
                    " order by r.status = 'awaiting_approval' desc, r.updated_at desc limit 100"
                )
            ).fetchall()
            handovers = await (
                await conn.execute(
                    "select h.id, h.conversation_id, h.reason, h.summary, h.status, h.claimed_by,"
                    " h.created_at, c.customer_name from agent.handovers h"
                    " join agent.conversations c on c.id = h.conversation_id"
                    " where h.status <> 'closed' order by h.created_at limit 100"
                )
            ).fetchall()
        return {"refunds": refunds, "handovers": handovers, "can_approve": who.can_approve}

    @app.get("/api/staff/conversations/{chat_id}")
    async def staff_chat(chat_id: UUID, who: Staff) -> dict[str, Any]:
        async with db.as_staff(who.store_id) as conn:
            return await _chat_view(conn, chat_id, for_staff=True)

    @app.post("/api/staff/refunds/{refund_id}/approve")
    async def approve(refund_id: UUID, body: Approve, who: Staff) -> dict[str, str]:
        return {"status": await services.refunds.approve(who, refund_id, body.note)}

    @app.post("/api/staff/refunds/{refund_id}/reject", status_code=204)
    async def reject(refund_id: UUID, body: Reject, who: Staff) -> None:
        await services.refunds.reject(who, refund_id, body.note.strip())

    @app.post("/api/staff/handovers/{handover_id}/{step}", status_code=204)
    async def handover_step(handover_id: UUID, step: Literal["claim", "close"], who: Staff) -> None:
        async with db.as_staff(who.store_id) as conn:
            handover = await (
                await conn.execute(
                    "select * from agent.handovers where id = %s for update", (handover_id,)
                )
            ).fetchone()
            if handover is None:
                raise HTTPException(404, "Not found")
            if handover["status"] == "closed":
                raise HTTPException(409, "This chat is already closed")
            if step == "claim":
                if handover["claimed_by"] not in (None, who.person_id):
                    raise HTTPException(409, f"{handover['claimed_by']} already has this chat")
                await conn.execute(
                    "update agent.handovers set status = 'claimed', claimed_by = %s where id = %s",
                    (who.person_id, handover_id),
                )
            else:
                await conn.execute(
                    "update agent.handovers set status = 'closed', closed_at = now() where id = %s",
                    (handover_id,),
                )
                await conn.execute(
                    "update agent.conversations set status = 'closed' where id = %s",
                    (handover["conversation_id"],),
                )
            await write_audit(
                conn,
                store_id=who.store_id,
                customer_id=handover["customer_id"],
                conversation_id=handover["conversation_id"],
                actor_type="staff",
                actor_id=who.person_id,
                action=f"handover.{step}",
            )

    @app.post("/api/staff/conversations/{chat_id}/messages", status_code=204)
    async def staff_reply(chat_id: UUID, body: SendMessage, who: Staff) -> None:
        async with db.as_staff(who.store_id) as conn:
            chat = await _find_chat(conn, chat_id)
            if chat["status"] != "with_staff":
                raise HTTPException(409, "This chat is not with staff")
            await conn.execute(
                "insert into agent.messages"
                " (store_id, customer_id, conversation_id, kind, content, author)"
                " values (%s, %s, %s, 'staff', %s, %s)",
                (
                    who.store_id,
                    chat["customer_id"],
                    chat_id,
                    Jsonb({"text": body.text.strip()}),
                    who.name,
                ),
            )
            await write_audit(
                conn,
                store_id=who.store_id,
                customer_id=chat["customer_id"],
                conversation_id=chat_id,
                actor_type="staff",
                actor_id=who.person_id,
                action="staff.message",
                detail={"length": len(body.text)},
            )

    @app.get("/api/staff/audit")
    async def audit(
        who: Staff, conversation_id: UUID | None = None, before: int | None = None
    ) -> list[dict[str, Any]]:
        async with db.as_staff(who.store_id) as conn:
            return await (
                await conn.execute(
                    "select id, created_at, actor_type, actor_id, action, conversation_id,"
                    " refund_id, detail from agent.audit_log"
                    " where (%(chat)s::uuid is null or conversation_id = %(chat)s)"
                    " and (%(before)s::bigint is null or id < %(before)s)"
                    " order by id desc limit 200",
                    {"chat": conversation_id, "before": before},
                )
            ).fetchall()

    @app.get("/api/staff/policies")
    async def read_policies(who: Staff) -> PolicyBundle:
        bundle = await services.policies.load(who.store_id)
        if bundle is None:
            raise HTTPException(404, "No policies published yet")
        return bundle

    @app.put("/api/staff/policies")
    async def publish_policies(body: PolicyBundle, who: Staff) -> dict[str, UUID]:
        if not who.can_approve:
            raise PermissionError("Only an owner or manager can change policies.")
        return {"version_id": await services.policies.publish(who.store_id, who.person_id, body)}

    # --- Payment provider and health -----------------------------------------------------------

    @app.post("/webhooks/stripe", status_code=204)
    async def stripe_webhook(
        request: Request, stripe_signature: Annotated[str, Header()] = ""
    ) -> None:
        if settings.stripe_webhook_secret is None:
            raise HTTPException(404)
        try:
            event = stripe.Webhook.construct_event(
                await request.body(),
                stripe_signature,
                settings.stripe_webhook_secret.get_secret_value(),
            )
        except (ValueError, stripe.SignatureVerificationError) as error:
            raise HTTPException(400, "Invalid signature") from error
        if event.type not in ("refund.created", "refund.updated", "refund.failed"):
            return
        refund = event.data.object
        metadata = refund.to_dict().get("metadata") or {}
        if not metadata.get("refund_id") or not metadata.get("store_id"):
            return  # Not one of ours.
        try:
            refund_id = UUID(metadata["refund_id"])
            await services.refunds.apply_result(
                metadata["store_id"],
                refund_id,
                from_stripe(refund),
            )
            await services.refunds.execute(metadata["store_id"], refund_id)
        except (RefundNotFound, ValueError):
            log.warning("Stripe event for an unknown refund")

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        async with db.unscoped() as conn:
            await conn.execute("select 1")
        return {"status": "ok", "assistant": services.llm.model, "payments": settings.payment_mode}

    return app


def serve_web(app: FastAPI) -> None:
    """Serve the built screens. Call last: it answers every path nothing else handles."""
    if WEB.is_dir():
        app.mount("/", StaticFiles(directory=WEB, html=True), name="web")


async def _find_chat(conn: Conn, chat_id: UUID) -> dict[str, Any]:
    chat = await (
        await conn.execute("select * from agent.conversations where id = %s", (chat_id,))
    ).fetchone()
    if chat is None:
        raise HTTPException(404, "Chat not found")
    return chat


async def _chat_view(conn: Conn, chat_id: UUID, *, for_staff: bool) -> dict[str, Any]:
    chat = await _find_chat(conn, chat_id)
    rows = await (
        await conn.execute(
            "select id, kind, content, author, created_at from agent.messages"
            " where conversation_id = %s and kind in ('customer', 'assistant', 'event', 'staff')"
            " order by id",
            (chat_id,),
        )
    ).fetchall()
    messages = []
    for row in rows:
        content = row["content"]
        view = {"id": row["id"], "from": row["kind"], "at": row["created_at"], "sources": []}
        if row["kind"] in ("event", "staff"):
            view |= {"text": content["text"], "author": row["author"]}
        else:
            text = [b for b in content if b["type"] == "text"]
            view["text"] = "".join(b["text"] for b in text).strip()
            view["sources"] = _sources(text)
        if view["text"]:
            messages.append(view)
    refunds = await (
        await conn.execute(
            "select id, order_number, amount_cents, currency, lines, status, failure, created_at,"
            " reason, customer_note, decided_by, decision_note"
            " from agent.refunds where conversation_id = %s order by created_at",
            (chat_id,),
        )
    ).fetchall()
    if not for_staff:
        for refund in refunds:
            for private in ("customer_note", "decided_by", "failure"):
                del refund[private]
    return {
        "id": chat["id"],
        "status": chat["status"],
        "customer_name": chat["customer_name"],
        "messages": messages,
        "refunds": refunds,
    }


def _sources(blocks: list[dict[str, Any]]) -> list[dict[str, str]]:
    found = {
        citation["source"]: {
            "source": citation["source"],
            "title": citation.get("title") or "Store policy",
            "text": citation["cited_text"],
        }
        for block in blocks
        for citation in block.get("citations") or []
        if citation.get("type") == "search_result_location"
    }
    return list(found.values())
