"""The refund process. Every step that leads to money moving is ordinary, tested code.

awaiting_customer -> awaiting_approval -> executing -> succeeded | processing | failed
        |                    |
    cancelled            rejected
"""

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from .auth import Session
from .db import Conn, Database, write_audit
from .payments import PaymentGateway, PaymentResult, PaymentUnknown
from .rules import (
    Decision,
    Finding,
    Order,
    Reason,
    RefundLine,
    RefundRules,
    RequestedLine,
    decide,
)
from .store_client import StoreClient, StoreError

log = logging.getLogger(__name__)
Row = dict[str, Any]


class RefundConflict(Exception):
    """The request doesn't fit the refund's current state. The message is safe to show."""


class RefundNotFound(Exception):
    pass


def money(cents: int, currency: str) -> str:
    return f"{cents // 100}.{cents % 100:02d} {currency.upper()}"


class RefundService:
    def __init__(self, db: Database, store: StoreClient, payments: PaymentGateway) -> None:
        self._db = db
        self._store = store
        self._payments = payments

    async def check(
        self, session: Session, order_number: str, lines: list[RequestedLine], reason: Reason
    ) -> Decision | None:
        """What would the rules say? Changes nothing. None means the customer has no such order."""
        order = await self._store.get_order(session.store_id, session.person_id, order_number)
        if order is None:
            return None
        async with self._db.as_customer(session.store_id, session.person_id) as conn:
            _, rules = await active_rules(conn)
        return decide(order, lines, reason, rules, datetime.now(UTC))

    async def propose(
        self,
        session: Session,
        conversation_id: UUID,
        order_number: str,
        lines: list[RequestedLine],
        reason: Reason,
        note: str,
    ) -> tuple[Decision, UUID | None] | None:
        """Prepare a refund for the customer to confirm. Only eligible requests are saved."""
        order = await self._store.get_order(session.store_id, session.person_id, order_number)
        if order is None:
            return None
        try:
            async with self._db.as_customer(session.store_id, session.person_id) as conn:
                version_id, rules = await active_rules(conn)
                decision = decide(order, lines, reason, rules, datetime.now(UTC))
                if decision.outcome != "eligible":
                    return decision, None
                # A newer proposal replaces one the customer never confirmed.
                await conn.execute(
                    "update agent.refunds set status = 'cancelled', updated_at = now(),"
                    " decision_note = 'Replaced by a newer request'"
                    " where order_id = %s and status = 'awaiting_customer'",
                    (order.id,),
                )
                refund_id = await self._insert(
                    conn, session, conversation_id, order, version_id, decision, reason, note
                )
                return decision, refund_id
        except UniqueViolation:
            finding = Finding(
                code="refund_already_open", message="A refund for this order is already open."
            )
            return Decision(
                outcome="not_eligible", currency=order.currency, findings=[finding]
            ), None

    async def _insert(
        self,
        conn: Conn,
        session: Session,
        conversation_id: UUID,
        order: Order,
        version_id: UUID,
        decision: Decision,
        reason: Reason,
        note: str,
    ) -> UUID:
        row = await (
            await conn.execute(
                "insert into agent.refunds (store_id, customer_id, conversation_id, order_id,"
                " order_number, payment_ref, lines, amount_cents, currency, reason, customer_note,"
                " policy_version_id, decision, status)"
                " values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'awaiting_customer') returning id",
                (
                    session.store_id,
                    session.person_id,
                    conversation_id,
                    order.id,
                    order.number,
                    order.payment_ref,
                    Jsonb([x.model_dump() for x in decision.lines]),
                    decision.amount_cents,
                    decision.currency,
                    reason.value,
                    note,
                    version_id,
                    Jsonb(decision.model_dump()),
                ),
            )
        ).fetchone()
        assert row is not None  # noqa: S101
        refund_id: UUID = row["id"]
        await write_audit(
            conn,
            store_id=session.store_id,
            customer_id=session.person_id,
            conversation_id=conversation_id,
            refund_id=refund_id,
            actor_type="assistant",
            actor_id="assistant",
            action="refund.proposed",
            detail={
                "order": order.number,
                "amount_cents": decision.amount_cents,
                "lines": [x.model_dump() for x in decision.lines],
            },
        )
        return refund_id

    async def confirm(self, session: Session, refund_id: UUID) -> None:
        async with self._db.as_customer(session.store_id, session.person_id) as conn:
            refund = await _lock(conn, refund_id)
            if refund["status"] == "awaiting_approval":
                return  # A double click.
            _require(refund, "awaiting_customer", "This refund can no longer be confirmed.")
            await conn.execute(
                "update agent.refunds set status = 'awaiting_approval', confirmed_at = now(),"
                " updated_at = now() where id = %s",
                (refund_id,),
            )
            await _record(conn, refund, "customer", session.person_id, "refund.confirmed")
            await _tell_customer(
                conn,
                refund,
                f"You confirmed the {_amount(refund)} refund request for order"
                f" {refund['order_number']}. A staff member will review it.",
            )

    async def cancel(self, session: Session, refund_id: UUID) -> None:
        async with self._db.as_customer(session.store_id, session.person_id) as conn:
            refund = await _lock(conn, refund_id)
            if refund["status"] not in ("awaiting_customer", "awaiting_approval"):
                raise RefundConflict("This refund can no longer be cancelled.")
            await conn.execute(
                "update agent.refunds set status = 'cancelled', updated_at = now() where id = %s",
                (refund_id,),
            )
            await _record(conn, refund, "customer", session.person_id, "refund.cancelled")
            await _tell_customer(
                conn,
                refund,
                f"You cancelled the refund request for order {refund['order_number']}.",
            )

    async def reject(self, staff: Session, refund_id: UUID, note: str) -> None:
        _require_approver(staff)
        async with self._db.as_staff(staff.store_id) as conn:
            refund = await _lock(conn, refund_id)
            _require(refund, "awaiting_approval", "This refund is no longer waiting for approval.")
            await conn.execute(
                "update agent.refunds set status = 'rejected', decided_by = %s, decided_at = now(),"
                " decision_note = %s, updated_at = now() where id = %s",
                (staff.person_id, note, refund_id),
            )
            await _record(conn, refund, "staff", staff.person_id, "refund.rejected", note=note)
            await _tell_customer(
                conn,
                refund,
                f"The refund request for order {refund['order_number']} was not approved."
                f" Reason from the store: {note}",
            )

    async def approve(self, staff: Session, refund_id: UUID, note: str = "") -> str:
        """Recheck the rules, then pay. Returns the refund's new status."""
        _require_approver(staff)
        async with self._db.as_staff(staff.store_id) as conn:
            refund = await _lock(conn, refund_id)
            _require(refund, "awaiting_approval", "This refund is no longer waiting for approval.")
            await self._recheck(conn, refund)
            await conn.execute(
                "update agent.refunds set status = 'executing', decided_by = %s,"
                " decided_at = now(), decision_note = %s, updated_at = now() where id = %s",
                (staff.person_id, note, refund_id),
            )
            await _record(conn, refund, "staff", staff.person_id, "refund.approved", note=note)
        # The approval is committed before any money moves, so a crash here is recoverable.
        return await self.execute(staff.store_id, refund_id)

    async def _recheck(self, conn: Conn, refund: Row) -> None:
        """The order may have changed since the customer asked. Dates count from when they asked."""
        order = await self._store.get_order(
            refund["store_id"], refund["customer_id"], refund["order_number"]
        )
        if order is None:
            raise RefundConflict("The order can't be found any more.")
        row = await (
            await conn.execute(
                "select rules from agent.policy_versions where id = %s",
                (refund["policy_version_id"],),
            )
        ).fetchone()
        assert row is not None  # noqa: S101
        decision = decide(
            order,
            [RequestedLine(line_id=x["line_id"], quantity=x["quantity"]) for x in refund["lines"]],
            Reason(refund["reason"]),
            RefundRules.model_validate(row["rules"]),
            refund["confirmed_at"],
        )
        if decision.outcome != "eligible":
            raise RefundConflict(f"The order has changed: {decision.findings[0].message}")
        if decision.amount_cents != refund["amount_cents"]:
            raise RefundConflict("The order has changed and the amount is no longer correct.")

    async def execute(self, store_id: str, refund_id: UUID) -> str:
        """Send an approved refund. Safe to repeat: the provider returns the same refund."""
        async with self._db.as_staff(store_id) as conn:
            refund = await _get(conn, refund_id)
        if refund["status"] in ("executing", "processing"):
            try:
                result = await self._payments.refund(
                    refund_id=str(refund_id),
                    store_id=store_id,
                    payment_ref=refund["payment_ref"],
                    amount_cents=refund["amount_cents"],
                )
            except PaymentUnknown as error:
                # Leave it as it is. recover() asks the provider again.
                async with self._db.as_staff(store_id) as conn:
                    await _record(
                        conn,
                        refund,
                        "system",
                        "payments",
                        "refund.payment_unknown",
                        error=str(error),
                    )
                return str(refund["status"])
            await self.apply_result(store_id, refund_id, result)
        await self._record_in_store(store_id, refund_id)
        async with self._db.as_staff(store_id) as conn:
            return str((await _get(conn, refund_id))["status"])

    async def apply_result(self, store_id: str, refund_id: UUID, result: PaymentResult) -> None:
        new_status = "processing" if result.status == "pending" else result.status
        async with self._db.as_staff(store_id) as conn:
            refund = await _lock(conn, refund_id)
            # Stripe can report a failure weeks after a success; anything else is final.
            late_failure = refund["status"] == "succeeded" and new_status == "failed"
            if refund["status"] not in ("executing", "processing") and not late_failure:
                return
            if refund["status"] == new_status:
                return
            await conn.execute(
                "update agent.refunds set status = %s, failure = %s, updated_at = now(),"
                " provider_refund_id = coalesce(%s, provider_refund_id) where id = %s",
                (new_status, result.failure, result.provider_refund_id, refund_id),
            )
            await _record(
                conn,
                refund,
                "system",
                "payments",
                f"refund.{new_status}",
                provider_refund_id=result.provider_refund_id,
                failure=result.failure,
            )
            text = {
                "succeeded": f"Your {_amount(refund)} refund for order {refund['order_number']}"
                " was approved and sent to your original payment method.",
                "processing": f"Your {_amount(refund)} refund for order {refund['order_number']}"
                " was approved and is being processed.",
                "failed": f"Your refund for order {refund['order_number']} was approved, but the"
                " payment provider could not complete it. A staff member will follow up.",
            }[new_status]
            await _tell_customer(conn, refund, text)

    async def _record_in_store(self, store_id: str, refund_id: UUID) -> None:
        async with self._db.as_staff(store_id) as conn:
            refund = await _get(conn, refund_id)
        if refund["status"] != "succeeded" or refund["recorded_in_store"]:
            return
        try:
            await self._store.record_refund(
                store_id,
                refund["order_id"],
                refund_id=str(refund_id),
                provider_refund_id=refund["provider_refund_id"],
                amount_cents=refund["amount_cents"],
                lines=[RefundLine.model_validate(x) for x in refund["lines"]],
            )
        except StoreError:
            log.warning("Refund %s was paid but not yet recorded in the store", refund_id)
            return
        async with self._db.as_staff(store_id) as conn:
            await conn.execute(
                "update agent.refunds set recorded_in_store = true, updated_at = now()"
                " where id = %s",
                (refund_id,),
            )

    async def recover(self, older_than_seconds: int = 60) -> int:
        """Finish refunds interrupted by a crash or an unclear answer from the provider."""
        async with self._db.unscoped() as conn:
            rows = await (
                await conn.execute(
                    "select store_id, refund_id from agent.unfinished_refunds("
                    "make_interval(secs => %s))",
                    (older_than_seconds,),
                )
            ).fetchall()
        for row in rows:
            try:
                await self.execute(row["store_id"], row["refund_id"])
            except Exception:
                log.exception("Could not recover refund %s", row["refund_id"])
        return len(rows)


async def active_rules(conn: Conn) -> tuple[UUID, RefundRules]:
    row = await (
        await conn.execute("select id, rules from agent.policy_versions where active")
    ).fetchone()
    if row is None:
        raise RefundConflict("This store has not published its policies yet.")
    return row["id"], RefundRules.model_validate(row["rules"])


async def _get(conn: Conn, refund_id: UUID) -> Row:
    row = await (
        await conn.execute("select * from agent.refunds where id = %s", (refund_id,))
    ).fetchone()
    if row is None:
        raise RefundNotFound
    return row


async def _lock(conn: Conn, refund_id: UUID) -> Row:
    row = await (
        await conn.execute("select * from agent.refunds where id = %s for update", (refund_id,))
    ).fetchone()
    if row is None:
        raise RefundNotFound
    return row


def _require(refund: Row, status: str, message: str) -> None:
    if refund["status"] != status:
        raise RefundConflict(message)


def _require_approver(staff: Session) -> None:
    if not staff.can_approve:
        raise PermissionError("Only an owner or manager can decide refunds.")


def _amount(refund: Row) -> str:
    return money(refund["amount_cents"], refund["currency"])


async def _record(
    conn: Conn, refund: Row, actor_type: str, actor_id: str, action: str, **detail: Any
) -> None:
    await write_audit(
        conn,
        store_id=refund["store_id"],
        customer_id=refund["customer_id"],
        conversation_id=refund["conversation_id"],
        refund_id=refund["id"],
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        detail={"amount_cents": refund["amount_cents"], **detail},
    )


async def _tell_customer(conn: Conn, refund: Row, text: str) -> None:
    await conn.execute(
        "insert into agent.messages (store_id, customer_id, conversation_id, kind, content)"
        " values (%s, %s, %s, 'event', %s)",
        (
            refund["store_id"],
            refund["customer_id"],
            refund["conversation_id"],
            Jsonb({"text": text}),
        ),
    )
