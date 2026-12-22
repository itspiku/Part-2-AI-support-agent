from datetime import UTC, datetime, timedelta

import pytest

from support_agent.rules import (
    Order,
    OrderLine,
    Reason,
    RefundRules,
    RequestedLine,
    decide,
    line_amount,
)

NOW = datetime(2026, 6, 30, 12, tzinfo=UTC)
RULES = RefundRules(
    window_days=30,
    window_clause="window",
    fault_window_days=60,
    fault_clause="fault",
    final_sale_clause="final",
    excluded_categories=["software"],
    excluded_clause="software",
)


def order(days: int | None = 5, status: str = "delivered", **line: object) -> Order:
    values = {
        "id": "L1",
        "name": "Jacket",
        "category": "clothing",
        "quantity": 1,
        "paid_cents": 10000,
        "refunded_quantity": 0,
        **line,
    }
    return Order(
        id="o1",
        number="1001",
        customer_id="c1",
        status=status,
        currency="usd",
        placed_at=NOW - timedelta(days=90),
        payment_ref="pi_1",
        delivered_at=NOW - timedelta(days=days) if days is not None else None,
        lines=[OrderLine(**values)],
    )


def ask(o: Order, quantity: int = 1, reason: Reason = Reason.CHANGED_MIND, line: str = "L1"):
    return decide(o, [RequestedLine(line_id=line, quantity=quantity)], reason, RULES, NOW)


def test_eligible_refund_pays_what_was_paid() -> None:
    decision = ask(order())
    assert (decision.outcome, decision.amount_cents) == ("eligible", 10000)


@pytest.mark.parametrize(
    ("days", "outcome"), [(0, "eligible"), (30, "eligible"), (31, "not_eligible")]
)
def test_window_boundary(days: int, outcome: str) -> None:
    assert ask(order(days)).outcome == outcome


@pytest.mark.parametrize(
    ("the_order", "code"),
    [
        (order(status="shipped", days=None), "not_delivered"),
        (order(status="placed", days=None), "not_delivered"),
        (order(status="cancelled"), "order_cancelled"),
        (order(final_sale=True), "final_sale"),
        (order(category="software"), "excluded_category"),
        (order(days=31), "outside_window"),
        (order(refunded_quantity=1), "quantity_unavailable"),
        (order(paid_cents=0), "nothing_paid"),
    ],
)
def test_refusals_say_why(the_order: Order, code: str) -> None:
    decision = ask(the_order)
    assert decision.outcome == "not_eligible"
    assert decision.amount_cents == 0
    assert code in [finding.code for finding in decision.findings]


def test_unknown_item_and_empty_request_are_refused() -> None:
    assert ask(order(), line="L9").findings[0].code == "unknown_item"
    assert decide(order(), [], Reason.OTHER, RULES, NOW).findings[0].code == "no_items"


@pytest.mark.parametrize(
    ("days", "reason", "outcome"),
    [
        (45, Reason.DAMAGED, "needs_review"),
        (60, Reason.NOT_AS_DESCRIBED, "needs_review"),
        (61, Reason.DAMAGED, "not_eligible"),
        (45, Reason.WRONG_SIZE_OR_FIT, "not_eligible"),
    ],
)
def test_claiming_a_fault_reaches_a_person_but_never_a_refund(
    days: int, reason: Reason, outcome: str
) -> None:
    decision = ask(order(days), reason=reason)
    assert decision.outcome == outcome
    assert decision.amount_cents == 0


def test_splitting_a_line_twice_cannot_exceed_its_quantity() -> None:
    twice = [RequestedLine(line_id="L1", quantity=1)] * 2
    assert decide(order(), twice, Reason.OTHER, RULES, NOW).outcome == "not_eligible"


@pytest.mark.parametrize("paid", [1, 100, 1000, 9999, 2500])
@pytest.mark.parametrize("quantity", [1, 3, 7])
def test_one_by_one_refunds_add_up_to_exactly_what_was_paid(paid: int, quantity: int) -> None:
    total = 0
    for done in range(quantity):
        line = OrderLine(
            id="L",
            name="x",
            category="c",
            quantity=quantity,
            paid_cents=paid,
            refunded_quantity=done,
        )
        total += line_amount(line, 1)
    assert total == paid


def test_future_or_missing_delivery_date_goes_to_a_person() -> None:
    assert ask(order(days=-2)).outcome == "needs_review"
    assert ask(order(days=None)).outcome == "needs_review"
