"""Refund rules. Pure code with no I/O: this, and never the AI, decides who gets how much."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrderLine(BaseModel):
    id: str
    name: str
    category: str
    quantity: int = Field(gt=0)
    paid_cents: int = Field(ge=0, description="Total paid for the line, after discounts, with tax")
    refunded_quantity: int = Field(ge=0)
    final_sale: bool = False


class Order(BaseModel):
    id: str
    number: str
    customer_id: str
    status: Literal["placed", "shipped", "delivered", "cancelled"]
    currency: str
    placed_at: datetime
    delivered_at: datetime | None
    payment_ref: str
    delivery_note: str = ""
    lines: list[OrderLine]


class Reason(StrEnum):
    CHANGED_MIND = "changed_mind"
    WRONG_SIZE_OR_FIT = "wrong_size_or_fit"
    DAMAGED = "damaged"
    NOT_AS_DESCRIBED = "not_as_described"
    OTHER = "other"


FAULT_REASONS = {Reason.DAMAGED, Reason.NOT_AS_DESCRIBED}


class RefundRules(Strict):
    """A store's refund rules. Each names the policy clause it comes from, for citing."""

    window_days: int = Field(ge=0)
    window_clause: str
    fault_window_days: int = Field(ge=0)
    fault_clause: str
    final_sale_clause: str
    excluded_categories: list[str] = []
    excluded_clause: str | None = None

    def clauses(self) -> set[str]:
        named = {self.window_clause, self.fault_clause, self.final_sale_clause}
        return named | ({self.excluded_clause} if self.excluded_clause else set())


class RequestedLine(Strict):
    line_id: str
    quantity: int = Field(ge=1)


class RefundLine(BaseModel):
    line_id: str
    name: str
    quantity: int
    amount_cents: int


class Finding(BaseModel):
    code: str
    message: str
    clause: str | None = None


class Decision(BaseModel):
    outcome: Literal["eligible", "not_eligible", "needs_review"]
    amount_cents: int = 0
    currency: str
    lines: list[RefundLine] = []
    findings: list[Finding] = []


def line_amount(line: OrderLine, quantity: int) -> int:
    """Share of the line's price for `quantity` more units.

    Works on running totals, so refunding units one by one adds up to exactly what was paid.
    """
    before = line.paid_cents * line.refunded_quantity // line.quantity
    after = line.paid_cents * (line.refunded_quantity + quantity) // line.quantity
    return after - before


def decide(
    order: Order,
    requested: list[RequestedLine],
    reason: Reason,
    rules: RefundRules,
    as_of: datetime,
) -> Decision:
    def refuse(code: str, message: str, clause: str | None = None) -> Decision:
        finding = Finding(code=code, message=message, clause=clause)
        return Decision(outcome="not_eligible", currency=order.currency, findings=[finding])

    if not requested:
        return refuse("no_items", "No items were selected.")
    if order.status == "cancelled":
        return refuse("order_cancelled", "This order was cancelled.")
    if order.status != "delivered":
        return refuse(
            "not_delivered", "This order has not been delivered yet.", rules.window_clause
        )

    wanted: dict[str, int] = {}
    for item in requested:
        wanted[item.line_id] = wanted.get(item.line_id, 0) + item.quantity
    lines = {line.id: line for line in order.lines}
    for line_id, quantity in wanted.items():
        if line_id not in lines:
            return refuse("unknown_item", f"Item {line_id} is not on this order.")
        line = lines[line_id]
        left = line.quantity - line.refunded_quantity
        if quantity > left:
            return refuse(
                "quantity_unavailable",
                f"{line.name}: {left} of {line.quantity} can still be refunded.",
            )

    if order.delivered_at is None or order.delivered_at > as_of:
        return Decision(
            outcome="needs_review",
            currency=order.currency,
            findings=[Finding(code="delivery_date_unclear", message="Delivery date is unclear.")],
        )

    days = (as_of.astimezone(UTC).date() - order.delivered_at.astimezone(UTC).date()).days
    findings: list[Finding] = []
    if days > rules.window_days:
        findings.append(
            Finding(
                code="outside_window",
                message=f"Delivered {days} days ago; the refund window is"
                f" {rules.window_days} days.",
                clause=rules.window_clause,
            )
        )
    for line_id in wanted:
        line = lines[line_id]
        if line.final_sale:
            findings.append(
                Finding(
                    code="final_sale",
                    message=f"{line.name} was a final-sale item.",
                    clause=rules.final_sale_clause,
                )
            )
        if line.category in rules.excluded_categories:
            findings.append(
                Finding(
                    code="excluded_category",
                    message=f"{line.name} is in a category that can't be refunded.",
                    clause=rules.excluded_clause,
                )
            )

    if findings:
        # A claimed fault can override the normal limits, but only a person may accept the claim.
        if reason in FAULT_REASONS and days <= rules.fault_window_days:
            findings.append(
                Finding(
                    code="fault_claim",
                    message="A reported fault needs a staff member to look at it.",
                    clause=rules.fault_clause,
                )
            )
            return Decision(outcome="needs_review", currency=order.currency, findings=findings)
        return Decision(outcome="not_eligible", currency=order.currency, findings=findings)

    refund_lines = [
        RefundLine(
            line_id=line_id,
            name=lines[line_id].name,
            quantity=quantity,
            amount_cents=line_amount(lines[line_id], quantity),
        )
        for line_id, quantity in wanted.items()
    ]
    amount = sum(line.amount_cents for line in refund_lines)
    if amount <= 0:
        return refuse("nothing_paid", "Nothing was paid for these items.")
    return Decision(
        outcome="eligible", amount_cents=amount, currency=order.currency, lines=refund_lines
    )
