"""Client for the store app's API (Part 1, or the stand-in until it exists)."""

from typing import Any
from urllib.parse import quote

import httpx

from .rules import Order, RefundLine


class StoreError(Exception):
    """The store app could not be reached or answered unexpectedly."""


class StoreClient:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    @classmethod
    def connect(cls, base_url: str, token: str) -> "StoreClient":
        return cls(
            httpx.AsyncClient(
                base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=10
            )
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        try:
            response = await self._http.request(method, path, json=body)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise StoreError(f"{type(error).__name__} from the store app") from error

    async def list_orders(self, store_id: str, customer_id: str) -> list[Order]:
        rows = await self._call(
            "GET", f"v1/stores/{_q(store_id)}/customers/{_q(customer_id)}/orders"
        )
        return [_owned(Order.model_validate(row), customer_id) for row in rows or []]

    async def get_order(self, store_id: str, customer_id: str, number: str) -> Order | None:
        row = await self._call(
            "GET", f"v1/stores/{_q(store_id)}/customers/{_q(customer_id)}/orders/{_q(number)}"
        )
        return _owned(Order.model_validate(row), customer_id) if row else None

    async def record_refund(
        self,
        store_id: str,
        order_id: str,
        *,
        refund_id: str,
        provider_refund_id: str,
        amount_cents: int,
        lines: list[RefundLine],
    ) -> None:
        body = {
            "refund_id": refund_id,
            "provider_refund_id": provider_refund_id,
            "amount_cents": amount_cents,
            "lines": [{"line_id": line.line_id, "quantity": line.quantity} for line in lines],
        }
        path = f"v1/stores/{_q(store_id)}/orders/{_q(order_id)}/refunds"
        if await self._call("POST", path, body) is None:
            raise StoreError("The store app does not know this order")

    async def simulate_payment_refund(
        self, refund_id: str, payment_ref: str, amount_cents: int
    ) -> str:
        body = {"refund_id": refund_id, "payment_ref": payment_ref, "amount_cents": amount_cents}
        result = await self._call("POST", "v1/simulated-payments/refunds", body)
        if not result:
            raise StoreError("Simulated payments are not available")
        return str(result["id"])


def _q(value: str) -> str:
    return quote(value, safe="")


def _owned(order: Order, customer_id: str) -> Order:
    """Don't rely on the store app alone to return only this customer's orders."""
    if order.customer_id != customer_id:
        raise StoreError("The store app returned another customer's order")
    return order
