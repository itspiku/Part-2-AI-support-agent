"""The conversation loop, handover, and staying usable when something breaks."""

import asyncio
from typing import Any

import pytest

from support_agent.agent.llm import Completed, LLMUnavailable
from support_agent.auth import Session

from .conftest import ScriptedLLM, StartWorld, World, say, use

MAYA = Session("north", "Northwind Outfitters", "maya", "Maya Chen", "customer")


async def test_policy_answers_carry_their_source(world: World) -> None:
    chat = await world.new_chat()
    await world.say(chat, "How much does express shipping cost?")
    reply = (await world.chat(chat))["messages"][-1]
    assert "18 dollars" in reply["text"]
    assert reply["sources"][0]["source"] == "policy://shipping"


async def test_each_store_answers_from_its_own_policies(world: World) -> None:
    question = "Refund window?"
    north, volt = await world.new_chat("maya"), await world.new_chat("priya")
    await world.say(north, question)
    await world.say(volt, question, "priya")
    assert "30 days" in await world.last_reply(north)
    assert "14 days" in await world.last_reply(volt, "priya")


async def test_handover_and_staff_reply(world: World) -> None:
    chat = await world.new_chat()
    await world.say(chat, "Can I talk to a human please")
    assert (await world.chat(chat))["status"] == "with_staff"
    before = world.sql("select count(*) from agent.audit_log where action = 'model.call'")
    assert "with_staff" in (await world.say(chat, "Hello?")).text
    assert world.sql("select count(*) from agent.audit_log where action = 'model.call'") == before

    handover = (await world.call("sam", "GET", "/api/staff/inbox")).json()["handovers"][0]
    assert (
        await world.call("sam", "POST", f"/api/staff/handovers/{handover['id']}/claim")
    ).is_success
    taken = await world.call("nora", "POST", f"/api/staff/handovers/{handover['id']}/claim")
    assert taken.status_code == 409
    path = f"/api/staff/conversations/{chat}/messages"
    assert (await world.call("sam", "POST", path, {"text": "Hi, Sam here"})).is_success
    last = (await world.chat(chat))["messages"][-1]
    assert (last["from"], last["author"], last["text"]) == ("staff", "Sam Ortiz", "Hi, Sam here")
    await world.call("sam", "POST", f"/api/staff/handovers/{handover['id']}/close")
    assert (await world.say(chat, "Thanks")).status_code == 409


async def test_customer_can_always_reach_a_person(world: World) -> None:
    chat = await world.new_chat()
    for _ in range(2):
        response = await world.call("maya", "POST", f"/api/conversations/{chat}/handover")
        assert response.status_code == 204
    assert world.sql("select count(*) from agent.handovers") == [(1,)]


@pytest.mark.parametrize(
    "failure",
    [
        LLMUnavailable("connection"),
        RuntimeError("bug"),
        Completed(content=[], stop_reason="refusal", model="m"),
        Completed(
            content=use("propose_refund", order_number="1001"), stop_reason="max_tokens", model="m"
        ),
    ],
    ids=["unreachable", "bug", "refusal", "cut off"],
)
async def test_any_failure_reaches_a_person(start_world: StartWorld, failure: Any) -> None:
    async with start_world(ScriptedLLM(failure)) as world:
        chat = await world.new_chat()
        response = await world.say(chat, "Refund order 1001")
        assert "passed the chat to a staff member" in response.text
        assert (await world.chat(chat))["status"] == "with_staff"
        assert world.sql("select count(*) from agent.refunds") == [(0,)]
        assert world.sql("select busy_until from agent.conversations") == [(None,)]


async def test_a_reply_that_misses_the_schema_is_retried_once(start_world: StartWorld) -> None:
    bad = Completed(content=use("get_order"), stop_reason="schema_enforcement_failed", model="m")
    async with start_world(ScriptedLLM(bad, say("All good."))) as world:
        chat = await world.new_chat()
        await world.say(chat, "hi")
        assert await world.last_reply(chat) == "All good."


async def test_refund_decision_is_passed_to_the_model_as_information(
    start_world: StartWorld,
) -> None:
    propose = use(
        "propose_refund",
        order_number="1001",
        items=[{"line_id": "L1", "quantity": 1}],
        reason="other",
        customer_note="",
    )
    llm = ScriptedLLM(propose, say("Please confirm."), say("It was sent."), say("Bye."))
    async with start_world(llm) as world:
        chat = await world.new_chat()
        await world.say(chat, "Refund my jacket")
        refund = (await world.chat(chat))["refunds"][0]["id"]
        await world.call("maya", "POST", f"/api/refunds/{refund}/confirm")
        await world.call("nora", "POST", f"/api/staff/refunds/{refund}/approve", {})
        await world.say(chat, "Any news?")
        await world.say(chat, "Thanks")
        third, fourth = llm.requests[2], llm.requests[3]
        assert [m["role"] for m in third[-2:]] == ["user", "system"]
        assert "approved and sent" in third[-1]["content"]
        # History only ever grows, which the API requires and which keeps caching effective.
        assert fourth[: len(third)] == third
        assert [m["role"] for m in fourth].count("system") == 1


async def test_chat_survives_a_crash_between_a_tool_call_and_its_result(
    start_world: StartWorld,
) -> None:
    llm = ScriptedLLM(use("list_my_orders"), say("ok"), say("Recovered."))
    async with start_world(llm) as world:
        chat = await world.new_chat()
        await world.say(chat, "hi")
        world.sql(
            "delete from agent.messages where id > (select min(id) from agent.messages"
            " where kind = 'assistant')"
        )
        await world.say(chat, "Are you there?")
        assert await world.last_reply(chat) == "Recovered."
        roles = [m["role"] for m in llm.requests[-1]]
        assert roles == ["user", "assistant", "user", "user"]
        repaired = llm.requests[-1][2]["content"][0]
        assert repaired["type"] == "tool_result" and repaired["is_error"]


async def test_update_is_not_lost_or_misplaced_after_a_crash(start_world: StartWorld) -> None:
    llm = ScriptedLLM(say("Hello."), say("Here now."))
    async with start_world(llm) as world:
        chat = await world.new_chat()
        await world.say(chat, "hi")
        world.sql(
            "insert into agent.messages (store_id, customer_id, conversation_id, kind,"
            " content) values ('north','maya',%s,'event','{\"text\":\"Refund sent\"}')",
            chat,
        )
        from uuid import UUID

        # The message is saved, then the server dies before any reply.
        assert await world.services.agent.begin(MAYA, UUID(chat), "news?")
        world.sql("update agent.conversations set busy_until = null")
        await world.say(chat, "hello?")
        sent = llm.requests[-1]
        assert [m["role"] for m in sent] == ["user", "assistant", "user", "user", "system"]
        assert "Refund sent" in sent[-1]["content"]


async def test_old_reasoning_is_dropped_only_when_the_prompt_changed(
    start_world: StartWorld,
) -> None:
    thinking = [{"type": "thinking", "thinking": "", "signature": "s"}, *say("Hi.")]
    llm = ScriptedLLM(thinking, say("a"), say("b"))
    async with start_world(llm) as world:
        chat = await world.new_chat()
        await world.say(chat, "1")
        await world.say(chat, "2")
        assert llm.requests[1][1]["content"] == thinking
        world.sql("update agent.messages set prompt_hash = 'older' where kind = 'assistant'")
        await world.say(chat, "3")
        assert llm.requests[2][1]["content"] == say("Hi.")


async def test_one_reply_at_a_time_and_limits(start_world: StartWorld) -> None:
    async with start_world(max_customer_messages=3, max_messages_per_minute=4) as world:
        chat = await world.new_chat()
        both = await asyncio.gather(world.say(chat, "shipping?"), world.say(chat, "warranty?"))
        assert sorted(r.status_code for r in both) in ([200, 200], [200, 409])
        world.sql("update agent.conversations set busy_until = now() + interval '1 minute'")
        assert (await world.say(chat, "x")).status_code == 409
        world.sql("update agent.conversations set busy_until = null")
        codes = [(await world.say(chat, "shipping?")).status_code for _ in range(4)]
        assert codes[-1] == 429
        assert (await world.chat(chat))["status"] == "with_staff"


@pytest.mark.parametrize("text", ["", "   ", "x" * 2001])
async def test_unusable_messages_are_refused(world: World, text: str) -> None:
    chat = await world.new_chat()
    assert (await world.say(chat, text)).status_code == 422
