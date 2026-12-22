import asyncio

import pytest

from standin_store.demo import POLICIES
from support_agent.auth import Session
from support_agent.policies import PolicyBundle, PolicyMismatch, check_bundle

from .conftest import World

MAYA = Session("north", "Northwind Outfitters", "maya", "Maya Chen", "customer")


@pytest.mark.parametrize("store", list(POLICIES))
def test_demo_policies_match_their_rules(store: str) -> None:
    check_bundle(POLICIES[store])


def changed(**rules: object) -> PolicyBundle:
    bundle = POLICIES["north"].model_copy(deep=True)
    return bundle.model_copy(update={"rules": bundle.rules.model_copy(update=rules)})


@pytest.mark.parametrize(
    "bundle",
    [
        changed(window_days=45),
        changed(window_clause="missing"),
        changed(excluded_categories=["gear"]),
    ],
    ids=["text says 30 days", "clause missing", "exclusion not explained"],
)
def test_text_that_disagrees_with_the_rules_is_refused(bundle: PolicyBundle) -> None:
    with pytest.raises(PolicyMismatch):
        check_bundle(bundle)


async def test_publishing_replaces_the_policy_at_once(world: World) -> None:
    bundle = POLICIES["north"].model_copy(deep=True)
    clause = next(c for c in bundle.clauses if c.id == "refund-window")
    clause.body = "You can ask for a refund within 60 days of delivery."
    bundle.rules.window_days = 60
    body = bundle.model_dump()
    assert (await world.call("sam", "PUT", "/api/staff/policies", body)).status_code == 403
    responses = await asyncio.gather(
        *(world.call("nora", "PUT", "/api/staff/policies", body) for _ in range(3))
    )
    assert all(r.is_success for r in responses)
    chat = await world.new_chat()
    await world.say(chat, "Refund order 1002")
    assert (await world.chat(chat))["refunds"][0]["amount_cents"] == 24900
    assert world.sql(
        "select count(*) from agent.policy_versions where active and store_id = 'north'"
    ) == [(1,)]
    assert (await world.call("viktor", "GET", "/api/staff/policies")).json()["rules"][
        "window_days"
    ] == 14


async def test_search_survives_odd_queries(world: World) -> None:
    for query in ("", "???", "a & b | !c", "'; drop table x; --", "the of and", "é" * 300):
        assert await world.services.policies.search(MAYA, query)
