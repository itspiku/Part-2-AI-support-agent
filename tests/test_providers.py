"""Requests to Claude and Stripe, checked against fake servers. No network or account needed."""

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
import stripe

from support_agent.agent.llm import ClaudeLLM, Completed, LLMUnavailable, TextDelta
from support_agent.agent.tools import TOOLS
from support_agent.config import Settings
from support_agent.payments import PaymentUnknown, StripePayments

from .conftest import StartWorld


def claude(handler: Any) -> ClaudeLLM:
    http = anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler))
    client = anthropic.AsyncAnthropic(api_key="test", http_client=http, max_retries=0)
    return ClaudeLLM("claude-opus-5-6", "medium", client)


def sse(*events: dict[str, Any]) -> httpx2.Response:
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx2.Response(
        200, text=body, headers={"content-type": "text/event-stream", "request-id": "req_1"}
    )


async def ask(llm: ClaudeLLM) -> list[Any]:
    messages = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    return [item async for item in llm.stream(system="s", tools=TOOLS, messages=messages)]


async def test_claude_request_and_reply() -> None:
    sent: dict[str, Any] = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.update(json.loads(request.content), beta=request.headers["anthropic-beta"])
        usage = {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 7}
        return sse(
            {
                "type": "message_start",
                "message": {
                    "id": "m",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-opus-5-6",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "text_delta", "text": "Let me look."},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {"type": "tool_use", "id": "t1", "name": "get_order", "input": {}},
            },
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "input_json_delta", "partial_json": '{"order_number": "1001"}'},
            },
            {"type": "content_block_stop", "index": 2},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 25},
            },
            {"type": "message_stop"},
        )

    *deltas, done = await ask(claude(handler))
    assert deltas == [TextDelta(text="Let me look.")]
    assert isinstance(done, Completed)
    assert done.stop_reason == "tool_use"
    assert done.usage == {"input": 10, "cache_write": 0, "cache_read": 7, "output": 25}
    # Reasoning must be kept exactly as it came, or the next request is rejected.
    assert done.content[0] == {"type": "thinking", "thinking": "", "signature": "sig"}
    assert done.content[2]["input"] == {"order_number": "1001"}

    assert sent["model"] == "claude-opus-5-6"
    assert sent["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in sent["beta"]
    assert sent["output_config"] == {"effort": "medium"}
    assert all(tool["strict"] for tool in sent["tools"])
    assert not {"temperature", "top_p", "tool_choice", "thinking"} & sent.keys()


@pytest.mark.parametrize("status", [400, 401, 429, 500, 529])
async def test_claude_errors_become_one_kind(status: int) -> None:
    error = {"type": "error", "error": {"type": "x", "message": "no"}}
    with pytest.raises(LLMUnavailable):
        await ask(claude(lambda _: httpx2.Response(status, json=error)))


class FakeStripe:
    def __init__(self, existing: list[Any] = (), error: Exception | None = None) -> None:  # type: ignore[assignment]
        self.created: list[tuple[Any, Any]] = []
        self.error = error
        refunds = SimpleNamespace(
            list=lambda _: SimpleNamespace(auto_paging_iter=lambda: iter(existing)),
            create=self._create,
        )
        self.v1 = SimpleNamespace(refunds=refunds)

    def _create(self, params: Any, options: Any) -> stripe.Refund:
        self.created.append((params, options))
        if self.error:
            raise self.error
        return stripe_refund("succeeded", params["metadata"]["refund_id"])


def stripe_refund(status: str, refund_id: str, **extra: Any) -> stripe.Refund:
    values = {
        "id": "re_1",
        "object": "refund",
        "status": status,
        "metadata": {"refund_id": refund_id, "store_id": "north"},
        **extra,
    }
    return stripe.Refund.construct_from(values, "key")


async def stripe_pay(fake: FakeStripe) -> Any:
    gateway = StripePayments("sk_test_x")
    gateway._client = fake  # type: ignore[assignment]
    return await gateway.refund(
        refund_id="r1", store_id="north", payment_ref="pi_1", amount_cents=500
    )


async def test_stripe_refund_is_sent_once() -> None:
    fake = FakeStripe()
    assert (await stripe_pay(fake)).status == "succeeded"
    params, options = fake.created[0]
    assert (params["amount"], params["payment_intent"]) == (500, "pi_1")
    assert options == {"idempotency_key": "refund-r1"}

    # Found by its label even after Stripe has forgotten the idempotency key.
    again = FakeStripe([stripe_refund("pending", "other"), stripe_refund("succeeded", "r1")])
    assert (await stripe_pay(again)).status == "succeeded"
    assert again.created == []


async def test_stripe_errors() -> None:
    refused = FakeStripe(error=stripe.InvalidRequestError("no", None, "charge_already_refunded"))
    result = await stripe_pay(refused)
    assert (result.status, result.failure) == ("failed", "charge_already_refunded")
    with pytest.raises(PaymentUnknown):
        await stripe_pay(FakeStripe(error=stripe.APIConnectionError("timeout")))


@pytest.mark.parametrize("key", ["sk_live_abc", "", "anything"])
def test_live_stripe_keys_are_refused(key: str) -> None:
    with pytest.raises(ValueError, match="test-mode"):
        Settings(_env_file=None, demo_mode=True, payment_mode="stripe", stripe_secret_key=key)


def test_default_secrets_are_refused_outside_the_demo() -> None:
    with pytest.raises(ValueError, match="must be set"):
        Settings(_env_file=None)


async def test_stripe_webhook_reports_a_late_failure(start_world: StartWorld) -> None:
    secret = "whsec_test"
    async with start_world(stripe_webhook_secret=secret) as world:
        _, refund = await world.confirmed_refund()
        await world.call("nora", "POST", f"/api/staff/refunds/{refund}/approve", {})
        failed = {
            "id": "re_1",
            "object": "refund",
            "status": "failed",
            "failure_reason": "lost_or_stolen_card",
            "metadata": {"refund_id": refund, "store_id": "north"},
        }
        body = json.dumps(
            {"id": "evt_1", "object": "event", "type": "refund.failed", "data": {"object": failed}}
        )
        now = int(time.time())
        signature = hmac.new(secret.encode(), f"{now}.{body}".encode(), hashlib.sha256).hexdigest()

        async def send(header: str) -> int:
            return (
                await world.http.post(
                    "/webhooks/stripe", content=body, headers={"stripe-signature": header}
                )
            ).status_code

        assert await send(f"t={now},v1={'0' * 64}") == 400
        assert world.sql("select status from agent.refunds") == [("succeeded",)]
        assert await send(f"t={now},v1={signature}") == 204
        assert world.sql("select status, failure from agent.refunds") == [
            ("failed", "lost_or_stolen_card")
        ]
