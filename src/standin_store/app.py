"""The store API the agent depends on. Part 1 replaces this by offering the same endpoints."""

import secrets
import time
from collections.abc import Callable
from typing import Annotated, Any

import jwt
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from support_agent.db import Conn, Database


class RecordRefund(BaseModel):
    refund_id: str
    provider_refund_id: str
    amount_cents: int = Field(gt=0)
    lines: list["RecordRefundLine"] = Field(min_length=1)


class RecordRefundLine(BaseModel):
    line_id: str
    quantity: int = Field(gt=0)


class SimulatedPayment(BaseModel):
    refund_id: str
    payment_ref: str
    amount_cents: int = Field(gt=0)


class DemoLogin(BaseModel):
    store_id: str
    person_id: str


async def _orders(conn: Conn, where: str, params: tuple[str, ...]) -> list[dict[str, Any]]:
    # `where` is always a literal from this file.
    orders = await (
        await conn.execute(
            f"select id, number, customer_id, status, currency, placed_at, delivered_at,"  # noqa: S608
            f" payment_ref, delivery_note from standin.orders where {where}"
            f" order by placed_at desc",
            params,
        )
    ).fetchall()
    for order in orders:
        order["lines"] = await (
            await conn.execute(
                "select id, name, category, quantity, paid_cents, refunded_quantity, final_sale"
                " from standin.order_lines where order_id = %s order by id",
                (order["id"],),
            )
        ).fetchall()
    return orders


def create_standin(
    db: Database, *, api_token: str, jwt_secret: str, clock: Callable[[], float] = time.time
) -> FastAPI:
    app = FastAPI(title="Stand-in store")

    async def service(authorization: Annotated[str, Header()] = "") -> None:
        if not secrets.compare_digest(authorization.encode(), f"Bearer {api_token}".encode()):
            raise HTTPException(401, "Service token required")

    @app.get(
        "/v1/stores/{store_id}/customers/{customer_id}/orders", dependencies=[Depends(service)]
    )
    async def list_orders(store_id: str, customer_id: str) -> list[dict[str, Any]]:
        async with db.as_staff(store_id) as conn:
            return await _orders(conn, "customer_id = %s", (customer_id,))

    @app.get(
        "/v1/stores/{store_id}/customers/{customer_id}/orders/{number}",
        dependencies=[Depends(service)],
    )
    async def get_order(store_id: str, customer_id: str, number: str) -> dict[str, Any]:
        async with db.as_staff(store_id) as conn:
            found = await _orders(conn, "customer_id = %s and number = %s", (customer_id, number))
        if not found:
            raise HTTPException(404, "No such order")
        return found[0]

    @app.post("/v1/stores/{store_id}/orders/{order_id}/refunds", dependencies=[Depends(service)])
    async def record_refund(store_id: str, order_id: str, body: RecordRefund) -> dict[str, bool]:
        """Safe to repeat: a refund id is only ever counted once."""
        async with db.as_staff(store_id) as conn:
            added = await (
                await conn.execute(
                    "insert into standin.refunds"
                    " (id, store_id, order_id, amount_cents, provider_refund_id)"
                    " values (%s, %s, %s, %s, %s) on conflict (id) do nothing returning id",
                    (
                        body.refund_id,
                        store_id,
                        order_id,
                        body.amount_cents,
                        body.provider_refund_id,
                    ),
                )
            ).fetchone()
            if added:
                for line in body.lines:
                    updated = await conn.execute(
                        "update standin.order_lines set refunded_quantity = refunded_quantity + %s"
                        " where order_id = %s and id = %s",
                        (line.quantity, order_id, line.line_id),
                    )
                    if updated.rowcount != 1:
                        raise HTTPException(404, "No such order line")
        return {"recorded": bool(added)}

    @app.post("/v1/simulated-payments/refunds", dependencies=[Depends(service)])
    async def simulated_refund(body: SimulatedPayment) -> dict[str, str]:
        async with db.unscoped() as conn:
            await conn.execute(
                "insert into standin.simulated_payments values (%s, %s, %s, %s)"
                " on conflict (refund_id) do nothing",
                (
                    body.refund_id,
                    body.payment_ref,
                    body.amount_cents,
                    f"sim_{secrets.token_hex(8)}",
                ),
            )
            row = await (
                await conn.execute(
                    "select provider_refund_id from standin.simulated_payments"
                    " where refund_id = %s",
                    (body.refund_id,),
                )
            ).fetchone()
        assert row is not None  # noqa: S101
        return {"id": row["provider_refund_id"]}

    @app.get("/demo/people")
    async def people() -> list[dict[str, Any]]:
        async with db.unscoped() as conn:
            stores = await (
                await conn.execute("select id, name from standin.stores order by name")
            ).fetchall()
        for store in stores:
            async with db.as_staff(store["id"]) as conn:
                store["people"] = await (
                    await conn.execute(
                        "select id, name, role from standin.people order by role, name"
                    )
                ).fetchall()
        return stores

    @app.post("/demo/login")
    async def login(body: DemoLogin) -> dict[str, str]:
        """Passwordless on purpose: the stand-in only holds made-up people."""
        async with db.as_staff(body.store_id) as conn:
            row = await (
                await conn.execute(
                    "select p.name, p.role, s.name as store_name from standin.people p"
                    " join standin.stores s on s.id = p.store_id where p.id = %s",
                    (body.person_id,),
                )
            ).fetchone()
        if row is None:
            raise HTTPException(404, "No such person")
        now = int(clock())
        claims = {
            "iss": "store-app",
            "aud": "support-agent",
            "sub": body.person_id,
            "store_id": body.store_id,
            "store_name": row["store_name"],
            "name": row["name"],
            "role": row["role"],
            "iat": now,
            "exp": now + 8 * 3600,
        }
        return {"token": jwt.encode(claims, jwt_secret, algorithm="HS256")}

    return app
