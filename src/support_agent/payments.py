"""Sending refunds to the payment provider. Only RefundService calls this, after approval."""

import asyncio
from typing import Literal, Protocol

import stripe
from pydantic import BaseModel

from .store_client import StoreClient, StoreError


class PaymentResult(BaseModel):
    status: Literal["succeeded", "pending", "failed"]
    provider_refund_id: str | None = None
    failure: str | None = None


class PaymentUnknown(Exception):
    """We can't tell whether the refund went through. It must be checked, never assumed failed."""


class PaymentGateway(Protocol):
    async def refund(
        self, *, refund_id: str, store_id: str, payment_ref: str, amount_cents: int
    ) -> PaymentResult:
        """Send a refund, or return the existing one. Safe to repeat for the same refund_id."""
        ...


class SimulatedPayments:
    """Used without a Stripe key. The stand-in store remembers refunds, so repeats are safe."""

    def __init__(self, store: StoreClient) -> None:
        self._store = store

    async def refund(
        self, *, refund_id: str, store_id: str, payment_ref: str, amount_cents: int
    ) -> PaymentResult:
        try:
            ref = await self._store.simulate_payment_refund(refund_id, payment_ref, amount_cents)
        except StoreError as error:
            raise PaymentUnknown(str(error)) from error
        return PaymentResult(status="succeeded", provider_refund_id=ref)


class StripePayments:
    """Stripe in test mode (config refuses live keys)."""

    def __init__(self, secret_key: str) -> None:
        self._client = stripe.StripeClient(secret_key, max_network_retries=2)

    async def refund(
        self, *, refund_id: str, store_id: str, payment_ref: str, amount_cents: int
    ) -> PaymentResult:
        return await asyncio.to_thread(self._refund, refund_id, store_id, payment_ref, amount_cents)

    def _refund(
        self, refund_id: str, store_id: str, payment_ref: str, amount_cents: int
    ) -> PaymentResult:
        try:
            # Stripe may forget idempotency keys after 24 hours, so look for our refund first.
            existing = self._client.v1.refunds.list({"payment_intent": payment_ref, "limit": 100})
            for refund in existing.auto_paging_iter():
                if (refund.to_dict().get("metadata") or {}).get("refund_id") == refund_id:
                    return from_stripe(refund)
            created = self._client.v1.refunds.create(
                {
                    "payment_intent": payment_ref,
                    "amount": amount_cents,
                    "reason": "requested_by_customer",
                    "metadata": {"refund_id": refund_id, "store_id": store_id},
                },
                {"idempotency_key": f"refund-{refund_id}"},
            )
            return from_stripe(created)
        except stripe.InvalidRequestError as error:
            # Stripe definitely refused it, for example because the charge is already refunded.
            return PaymentResult(status="failed", failure=error.code or "invalid_request")
        except stripe.StripeError as error:
            raise PaymentUnknown(type(error).__name__) from error


def from_stripe(refund: stripe.Refund) -> PaymentResult:
    # As a dict, because fields Stripe leaves out would otherwise raise.
    data = refund.to_dict()
    status = data.get("status")
    if status == "succeeded":
        return PaymentResult(status="succeeded", provider_refund_id=refund.id)
    if status in ("failed", "canceled"):
        return PaymentResult(
            status="failed",
            provider_refund_id=refund.id,
            failure=data.get("failure_reason") or status,
        )
    return PaymentResult(status="pending", provider_refund_id=refund.id)
