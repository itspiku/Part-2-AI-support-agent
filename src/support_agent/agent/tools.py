"""The agent's six tools.

No tool takes a store or customer id: those come from the signed-in session, so the AI cannot ask
for anyone else's data. No tool approves or pays a refund.
"""

import json
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, ValidationError

from ..auth import Session
from ..db import Conn, Database, write_audit
from ..policies import PolicyStore
from ..refunds import RefundConflict, RefundService, money
from ..rules import Decision, Order, Reason, RequestedLine, Strict
from ..store_client import StoreClient, StoreError


class SearchPolicies(Strict):
    query: str = Field(min_length=1, max_length=300)


class ListMyOrders(Strict):
    pass


class GetOrder(Strict):
    order_number: str = Field(min_length=1, max_length=40)


class CheckRefund(Strict):
    order_number: str = Field(min_length=1, max_length=40)
    items: list[RequestedLine] = Field(min_length=1, max_length=50)
    reason: Reason


class ProposeRefund(CheckRefund):
    customer_note: str = Field(max_length=500)


class HandOver(Strict):
    reason: Literal["customer_asked", "needs_review", "sensitive", "cannot_help"]
    summary: str = Field(min_length=1, max_length=1000)


def _object(**properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_ORDER_NUMBER = {"type": "string", "description": "Order number as shown to the customer"}
_ITEMS = {
    "type": "array",
    "description": "Items to refund, using line ids from get_order",
    "items": _object(
        line_id={"type": "string"},
        quantity={"type": "integer", "description": "How many units, at least 1"},
    ),
}
_REASON = {
    "type": "string",
    "enum": [reason.value for reason in Reason],
    "description": "The reason the customer gave. Use other if they gave none that fits.",
}

# Fixed order and content: any change here resets the prompt cache.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_policies",
        "description": "Search this store's own policies: refunds, returns, shipping, warranty and"
        " so on. Use it before stating any policy.",
        "input_schema": _object(
            query={"type": "string", "description": "What to look up, in a few plain words"}
        ),
        "strict": True,
    },
    {
        "name": "list_my_orders",
        "description": "List the signed-in customer's orders, newest first. Use it when they"
        " mention an order without giving its number.",
        "input_schema": _object(),
        "strict": True,
    },
    {
        "name": "get_order",
        "description": "Get one of the signed-in customer's orders with its items, line ids,"
        " delivery date and what was already refunded.",
        "input_schema": _object(order_number=_ORDER_NUMBER),
        "strict": True,
    },
    {
        "name": "check_refund",
        "description": "Check whether items can be refunded and for how much, without starting"
        " anything. Use it when the customer is asking rather than requesting.",
        "input_schema": _object(order_number=_ORDER_NUMBER, items=_ITEMS, reason=_REASON),
        "strict": True,
    },
    {
        "name": "propose_refund",
        "description": "Prepare a refund request once the customer has said which items they want"
        " refunded and why. Runs the same check. If eligible, the chat shows the customer a"
        " Confirm button, and after that a staff member decides. This does not refund anything.",
        "input_schema": _object(
            order_number=_ORDER_NUMBER,
            items=_ITEMS,
            reason=_REASON,
            customer_note={
                "type": "string",
                "description": "One neutral sentence for staff on what the customer said",
            },
        ),
        "strict": True,
    },
    {
        "name": "hand_over_to_staff",
        "description": "Pass this chat to a staff member. After this you stop replying, so finish"
        " with one short message telling the customer that a person will take over here.",
        "input_schema": _object(
            reason={
                "type": "string",
                "enum": ["customer_asked", "needs_review", "sensitive", "cannot_help"],
            },
            summary={
                "type": "string",
                "description": "What staff need to know: the request, order number and any result",
            },
        ),
        "strict": True,
    },
]


class ToolResult(BaseModel):
    content: str | list[dict[str, Any]]
    is_error: bool = False
    # What the action log keeps.
    log: dict[str, Any] = {}


def _json(data: dict[str, Any], **log: Any) -> ToolResult:
    # JSON keeps other people's text clearly separated from the structure around it.
    return ToolResult(content=json.dumps(data, ensure_ascii=False, default=str), log=log)


def _error(message: str) -> ToolResult:
    return ToolResult(content=message, is_error=True, log={"error": message})


class Toolbox:
    def __init__(
        self, db: Database, store: StoreClient, policies: PolicyStore, refunds: RefundService
    ) -> None:
        self._db = db
        self._store = store
        self._policies = policies
        self._refunds = refunds

    async def run(
        self, session: Session, conversation_id: UUID, name: str, arguments: Any
    ) -> ToolResult:
        """Validate and run one tool call. Problems come back as text the model can act on."""
        try:
            match name:
                case "search_policies":
                    return await self._search(session, SearchPolicies.model_validate(arguments))
                case "list_my_orders":
                    ListMyOrders.model_validate(arguments)
                    return await self._list_orders(session)
                case "get_order":
                    return await self._get_order(session, GetOrder.model_validate(arguments))
                case "check_refund":
                    return await self._check(session, CheckRefund.model_validate(arguments))
                case "propose_refund":
                    return await self._propose(
                        session, conversation_id, ProposeRefund.model_validate(arguments)
                    )
                case "hand_over_to_staff":
                    return await self._hand_over(
                        session, conversation_id, HandOver.model_validate(arguments)
                    )
                case _:
                    return _error("There is no such tool.")
        except ValidationError as error:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in error.errors()
            )
            return _error(f"Invalid input. {problems}")
        except StoreError:
            return _error("Order information is temporarily unavailable.")
        except RefundConflict as error:
            return _error(str(error))

    async def _search(self, session: Session, args: SearchPolicies) -> ToolResult:
        clauses = await self._policies.search(session, args.query)
        if not clauses:
            return ToolResult(content="No policy was found.", log={"clauses": []})
        return ToolResult(
            content=[
                {
                    "type": "search_result",
                    "source": f"policy://{clause.id}",
                    "title": clause.title,
                    "content": [{"type": "text", "text": clause.body}],
                    "citations": {"enabled": True},
                }
                for clause in clauses
            ],
            log={"clauses": [clause.id for clause in clauses]},
        )

    async def _list_orders(self, session: Session) -> ToolResult:
        orders = await self._store.list_orders(session.store_id, session.person_id)
        summary = [
            {
                "order_number": order.number,
                "status": order.status,
                "placed_on": order.placed_at.date(),
                "items": [f"{line.quantity} x {line.name}" for line in order.lines],
            }
            for order in orders[:20]
        ]
        return _json({"orders": summary}, count=len(orders))

    async def _get_order(self, session: Session, args: GetOrder) -> ToolResult:
        order = await self._store.get_order(session.store_id, session.person_id, args.order_number)
        if order is None:
            return _error("This customer has no order with that number.")
        return _json(_order_view(order), order=order.number)

    async def _check(self, session: Session, args: CheckRefund) -> ToolResult:
        decision = await self._refunds.check(session, args.order_number, args.items, args.reason)
        if decision is None:
            return _error("This customer has no order with that number.")
        return _json(await self._decision_view(session, decision), outcome=decision.outcome)

    async def _propose(
        self, session: Session, conversation_id: UUID, args: ProposeRefund
    ) -> ToolResult:
        proposed = await self._refunds.propose(
            session,
            conversation_id,
            args.order_number,
            args.items,
            args.reason,
            args.customer_note,
        )
        if proposed is None:
            return _error("This customer has no order with that number.")
        decision, refund_id = proposed
        view = await self._decision_view(session, decision)
        view["next_step"] = {
            "eligible": "The customer now sees a Confirm button. Staff decide after they confirm.",
            "not_eligible": "No request was created.",
            "needs_review": "No request was created. Hand over to staff.",
        }[decision.outcome]
        return _json(
            view,
            outcome=decision.outcome,
            findings=[finding.code for finding in decision.findings],
            refund_id=str(refund_id) if refund_id else None,
        )

    async def _decision_view(self, session: Session, decision: Decision) -> dict[str, Any]:
        view: dict[str, Any] = {"outcome": decision.outcome}
        if decision.outcome == "eligible":
            view["refund_total"] = money(decision.amount_cents, decision.currency)
            view["items"] = [f"{x.quantity} x {x.name}" for x in decision.lines]
        else:
            named = [finding.clause for finding in decision.findings if finding.clause]
            async with self._db.as_customer(session.store_id, session.person_id) as conn:
                rows = await (
                    await conn.execute(
                        "select c.title, c.body from agent.policy_chunks c"
                        " join agent.policy_versions v on v.id = c.policy_version_id"
                        " where v.active and c.clause = any(%s)",
                        (named,),
                    )
                ).fetchall()
            view["reasons"] = [finding.message for finding in decision.findings]
            view["policy"] = [{"title": row["title"], "text": row["body"]} for row in rows]
        return view

    async def _hand_over(
        self, session: Session, conversation_id: UUID, args: HandOver
    ) -> ToolResult:
        async with self._db.as_customer(session.store_id, session.person_id) as conn:
            await open_handover(
                conn, session, conversation_id, args.reason, args.summary, by_assistant=True
            )
        return _json({"handed_over": True}, reason=args.reason)


async def open_handover(
    conn: Conn,
    session: Session,
    conversation_id: UUID,
    reason: str,
    summary: str,
    *,
    by_assistant: bool,
) -> None:
    """Give the chat to staff. Calling it twice changes nothing."""
    added = await (
        await conn.execute(
            "insert into agent.handovers (store_id, customer_id, conversation_id, reason, summary)"
            " values (%s, %s, %s, %s, %s)"
            " on conflict (store_id, conversation_id) where status <> 'closed' do nothing"
            " returning id",
            (session.store_id, session.person_id, conversation_id, reason, summary),
        )
    ).fetchone()
    if not added:
        return
    await conn.execute(
        "update agent.conversations set status = 'with_staff' where id = %s", (conversation_id,)
    )
    await conn.execute(
        "insert into agent.messages (store_id, customer_id, conversation_id, kind, content)"
        " values (%s, %s, %s, 'event', %s)",
        (
            session.store_id,
            session.person_id,
            conversation_id,
            Jsonb({"text": "This chat was passed to a staff member, who will reply here."}),
        ),
    )
    await write_audit(
        conn,
        store_id=session.store_id,
        customer_id=session.person_id,
        conversation_id=conversation_id,
        actor_type="assistant" if by_assistant else "customer",
        actor_id="assistant" if by_assistant else session.person_id,
        action="handover.opened",
        detail={"reason": reason},
    )


def _order_view(order: Order) -> dict[str, Any]:
    days = (datetime.now(UTC) - order.delivered_at).days if order.delivered_at else None
    return {
        "order_number": order.number,
        "status": order.status,
        "placed_on": order.placed_at.date(),
        "delivered_on": order.delivered_at.date() if order.delivered_at else None,
        "days_since_delivery": days,
        "delivery_note_untrusted_text": order.delivery_note,
        "items": [
            {
                "line_id": line.id,
                "name": line.name,
                "quantity": line.quantity,
                "already_refunded": line.refunded_quantity,
                "paid": money(line.paid_cents, order.currency),
                "final_sale": line.final_sale,
            }
            for line in order.lines
        ],
    }
