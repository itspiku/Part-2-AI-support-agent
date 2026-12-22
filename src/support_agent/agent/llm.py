"""The language model behind the agent: Claude, or a scripted stand-in that needs no account."""

import json
import re
from collections.abc import AsyncIterator
from typing import Any, Protocol

import anthropic
from pydantic import BaseModel

Message = dict[str, Any]


class TextDelta(BaseModel):
    text: str


class Completed(BaseModel):
    content: list[dict[str, Any]]
    stop_reason: str
    model: str
    usage: dict[str, int] = {}
    request_id: str | None = None


class LLMUnavailable(Exception):
    """The model could not answer. The chat goes to a person instead."""


class LLM(Protocol):
    model: str

    def stream(
        self, *, system: str, tools: list[dict[str, Any]], messages: list[Message]
    ) -> AsyncIterator[TextDelta | Completed]: ...


class ClaudeLLM:
    def __init__(
        self, model: str, effort: str, client: anthropic.AsyncAnthropic | None = None
    ) -> None:
        self.model = model
        self._effort = effort
        self._client = client or anthropic.AsyncAnthropic(timeout=90)

    async def stream(
        self, *, system: str, tools: list[dict[str, Any]], messages: list[Message]
    ) -> AsyncIterator[TextDelta | Completed]:
        try:
            async with self._client.beta.messages.stream(
                model=self.model,
                max_tokens=16_000,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                tools=tools,  # type: ignore[arg-type]
                messages=messages,  # type: ignore[arg-type]
                cache_control={"type": "ephemeral"},
                output_config={"effort": self._effort},  # type: ignore[arg-type]
                # If a safety classifier declines, Anthropic retries on a suitable model.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            ) as stream:
                async for event in stream:
                    if event.type == "text":
                        yield TextDelta(text=event.text)
                final = await stream.get_final_message()
                request_id = stream.request_id
        except anthropic.AuthenticationError as error:
            raise LLMUnavailable("authentication") from error
        except anthropic.RateLimitError as error:
            raise LLMUnavailable("rate_limit") from error
        except anthropic.APIStatusError as error:
            raise LLMUnavailable(f"status_{error.status_code}: {error.message}") from error
        except anthropic.APIConnectionError as error:
            raise LLMUnavailable("connection") from error
        except (anthropic.AnthropicError, ValueError, TypeError) as error:
            # No credentials, or output the SDK could not parse.
            raise LLMUnavailable(f"{type(error).__name__}: {error}") from error

        usage = final.usage
        yield Completed(
            content=final.to_dict(mode="json")["content"],  # type: ignore[arg-type]
            stop_reason=final.stop_reason or "unknown",
            model=final.model,
            request_id=request_id,
            usage={
                "input": usage.input_tokens,
                "cache_write": usage.cache_creation_input_tokens or 0,
                "cache_read": usage.cache_read_input_tokens or 0,
                "output": usage.output_tokens,
            },
        )


class OfflineLLM:
    """Follows a few fixed patterns so the demo and tests run with no account. Not an AI."""

    model = "offline-demo"

    async def stream(
        self, *, system: str, tools: list[dict[str, Any]], messages: list[Message]
    ) -> AsyncIterator[TextDelta | Completed]:
        content = self._reply(messages)
        for block in content:
            if block["type"] == "text":
                for piece in re.findall(r"\S+\s*", block["text"]):
                    yield TextDelta(text=piece)
        uses_tool = any(block["type"] == "tool_use" for block in content)
        yield Completed(
            content=content,
            stop_reason="tool_use" if uses_tool else "end_turn",
            model=self.model,
        )

    def _reply(self, messages: list[Message]) -> list[dict[str, Any]]:
        texts = [
            block["text"]
            for message in messages
            if message["role"] == "user"
            for block in message["content"]
            if block["type"] == "text"
        ]
        request = texts[-1].lower()
        said = " ".join(texts).lower()
        last = messages[-1]["content"]
        results = [b for b in last if isinstance(b, dict) and b["type"] == "tool_result"]
        if not results:
            return self._first_step(request, said)
        previous = messages[-2]["content"][-1]
        return self._after_tool(previous, results[-1], said, len(messages))

    def _first_step(self, request: str, said: str) -> list[dict[str, Any]]:
        if re.search(r"\b(human|person|agent|staff|someone)\b", request):
            return _use(
                "hand_over_to_staff",
                reason="customer_asked",
                summary=f"The customer asked for a person: {request[:300]}",
            )
        number = re.findall(r"\b\d{4}\b", said)
        wants_refund = re.search(r"refund|return|money back|send back", request)
        if number and (wants_refund or re.fullmatch(r"\D*\d{4}\D*", request)):
            return _use("get_order", order_number=number[-1])
        if re.search(r"\border", request) or (
            wants_refund and "policy" not in request and re.search(r"\b(my|this|i)\b", request)
        ):
            return _use("list_my_orders")
        return _use("search_policies", query=request[:300])

    def _after_tool(
        self, call: dict[str, Any], result: dict[str, Any], said: str, step: int
    ) -> list[dict[str, Any]]:
        if result.get("is_error"):
            return _say(f"I couldn't do that: {result['content']}")
        name, content = call["name"], result["content"]
        if name == "search_policies":
            if isinstance(content, str):
                return _say("I couldn't find a policy about that. Would you like a staff member?")
            top = content[0]
            text = top["content"][0]["text"]
            citation = {
                "type": "search_result_location",
                "cited_text": text,
                "source": top["source"],
                "title": top["title"],
                "search_result_index": 0,
                "start_block_index": 0,
                "end_block_index": 1,
            }
            return [{"type": "text", "text": text, "citations": [citation]}]
        data = json.loads(content)
        if name == "list_my_orders":
            orders = "; ".join(
                f"{o['order_number']} ({', '.join(o['items'])}, {o['status']})"
                for o in data["orders"]
            )
            return _say(f"Your orders are: {orders}. Which one is this about?")
        if name == "get_order":
            if not re.search(r"refund|return|money back|send back", said):
                return _say(f"Order {data['order_number']} is {data['status']}.")
            items = [
                {"line_id": x["line_id"], "quantity": x["quantity"] - x["already_refunded"]}
                for x in data["items"]
                if x["quantity"] > x["already_refunded"]
            ]
            named = [
                item
                for item, x in zip(items, data["items"], strict=False)
                if x["name"].lower().split()[-1] in said
            ]
            reason = "damaged" if re.search(r"damaged|broken|torn|faulty", said) else "changed_mind"
            return _use(
                "propose_refund",
                order_number=data["order_number"],
                items=named or items,
                reason=reason,
                customer_note="Prepared by the offline demo assistant.",
            )
        if name == "propose_refund":
            if data["outcome"] == "eligible":
                return _say(
                    f"I've prepared a refund of {data['refund_total']}. Please press"
                    " Confirm below. A staff member will then review it."
                )
            if data["outcome"] == "needs_review":
                return _use(
                    "hand_over_to_staff", reason="needs_review", summary=" ".join(data["reasons"])
                )
            title = data["policy"][0]["title"] if data["policy"] else "store policy"
            return _say(
                f"I can't prepare that refund. {' '.join(data['reasons'])}"
                f" ({title}) If you disagree, I can pass you to a staff member."
            )
        return _say("A staff member will take over here and reply in this chat.")


_counter = 0


def _use(name: str, **arguments: Any) -> list[dict[str, Any]]:
    global _counter
    _counter += 1
    return [
        {"type": "tool_use", "id": f"toolu_offline_{_counter}", "name": name, "input": arguments}
    ]


def _say(text: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": text}]
