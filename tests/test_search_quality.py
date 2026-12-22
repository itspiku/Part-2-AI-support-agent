"""Does policy search find the right clause? Uses the real local embedding model."""

import os

import pytest

from standin_store.demo import publish_demo_policies
from support_agent.auth import Session
from support_agent.embeddings import LocalEmbedder
from support_agent.policies import PolicyStore

from .conftest import World

QUESTIONS = [
    ("north", "Can I get my money back after three weeks?", "refund-window"),
    ("north", "How long do I have to send something back?", "refund-window"),
    ("north", "My tent showed up with a hole in it", "faulty-items"),
    ("north", "I bought clearance boots, can I return them?", "final-sale"),
    ("north", "When will the money be back on my card?", "refund-method"),
    ("north", "How fast is express delivery and what does it cost?", "shipping"),
    ("north", "Can you swap this for a medium?", "exchanges"),
    ("north", "Who pays the postage when I send it back?", "return-shipping"),
    ("volt", "Can I return a licence key?", "software"),
    ("volt", "What is the return period for headphones?", "refund-window"),
    ("volt", "My device stopped working after a month", "faulty-items"),
    ("volt", "How long is the warranty?", "warranty"),
]


@pytest.mark.skipif(os.environ.get("SKIP_LOCAL_MODEL") == "1", reason="model download disabled")
async def test_right_clause_is_found(world: World) -> None:
    policies = PolicyStore(world.services.db, LocalEmbedder())
    await publish_demo_policies(policies)
    ranks = {}
    for store, question, expected in QUESTIONS:
        session = Session(store, "x", "maya", "x", "customer")
        found = [clause.id for clause in await policies.search(session, question)]
        ranks[question] = found.index(expected) + 1 if expected in found else None
    print("\n".join(f"{rank}  {question}" for question, rank in ranks.items()))
    assert None not in ranks.values(), ranks
    assert sum(rank == 1 for rank in ranks.values()) >= 9, ranks
