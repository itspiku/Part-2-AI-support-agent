"""Store policies: the clauses the agent quotes, published together with the refund rules."""

import re
from uuid import UUID

import numpy as np
from psycopg.types.json import Jsonb
from pydantic import Field

from .auth import Session
from .db import Database, write_audit
from .embeddings import Embedder
from .rules import RefundRules, Strict


class Clause(Strict):
    id: str = Field(pattern=r"^[a-z0-9-]{1,60}$")
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=3000)


class PolicyBundle(Strict):
    clauses: list[Clause] = Field(min_length=1, max_length=200)
    rules: RefundRules


class PolicyMismatch(ValueError):
    """The written policy and the enforced rules disagree."""


def check_bundle(bundle: PolicyBundle) -> None:
    """Refuse to publish text that says one thing while the rules enforce another."""
    clauses = {clause.id: clause for clause in bundle.clauses}
    if len(clauses) != len(bundle.clauses):
        raise PolicyMismatch("Two clauses share the same id")
    missing = bundle.rules.clauses() - clauses.keys()
    if missing:
        raise PolicyMismatch(f"The rules cite clauses that don't exist: {sorted(missing)}")
    if bundle.rules.excluded_categories and not bundle.rules.excluded_clause:
        raise PolicyMismatch("Excluded categories need a clause that explains them")
    for clause_id, days in (
        (bundle.rules.window_clause, bundle.rules.window_days),
        (bundle.rules.fault_clause, bundle.rules.fault_window_days),
    ):
        if not re.search(rf"\b{days}\b", clauses[clause_id].body):
            raise PolicyMismatch(f"Clause {clause_id!r} doesn't mention the {days}-day limit")


class PolicyStore:
    def __init__(self, db: Database, embedder: Embedder) -> None:
        self._db = db
        self._embedder = embedder

    async def publish(self, store_id: str, published_by: str, bundle: PolicyBundle) -> UUID:
        check_bundle(bundle)
        vectors = await self._embedder.documents([f"{c.title}\n{c.body}" for c in bundle.clauses])
        async with self._db.as_staff(store_id) as conn:
            # Two people publishing at once must not end up with the same version number.
            await conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 1))", (store_id,))
            await conn.execute("update agent.policy_versions set active = false where active")
            row = await (
                await conn.execute(
                    "insert into agent.policy_versions"
                    " (store_id, version, rules, embedder, active, published_by)"
                    " select %s, coalesce(max(version), 0) + 1, %s, %s, true, %s"
                    " from agent.policy_versions returning id, version",
                    (store_id, Jsonb(bundle.rules.model_dump()), self._embedder.name, published_by),
                )
            ).fetchone()
            assert row is not None  # noqa: S101
            for clause, vector in zip(bundle.clauses, vectors, strict=True):
                await conn.execute(
                    "insert into agent.policy_chunks"
                    " (store_id, policy_version_id, clause, title, body, embedding)"
                    " values (%s, %s, %s, %s, %s, %s)",
                    (store_id, row["id"], clause.id, clause.title, clause.body, np.array(vector)),
                )
            await write_audit(
                conn,
                store_id=store_id,
                actor_type="staff",
                actor_id=published_by,
                action="policy.published",
                detail={"version": row["version"], "clauses": len(bundle.clauses)},
            )
        version_id: UUID = row["id"]
        return version_id

    async def is_current(self, store_id: str) -> bool:
        """Is there an active policy, indexed with the embedder in use now?"""
        async with self._db.as_staff(store_id) as conn:
            row = await (
                await conn.execute("select embedder from agent.policy_versions where active")
            ).fetchone()
        return row is not None and row["embedder"] == self._embedder.name

    async def load(self, store_id: str) -> PolicyBundle | None:
        async with self._db.as_staff(store_id) as conn:
            version = await (
                await conn.execute("select id, rules from agent.policy_versions where active")
            ).fetchone()
            if version is None:
                return None
            rows = await (
                await conn.execute(
                    "select clause as id, title, body from agent.policy_chunks"
                    " where policy_version_id = %s order by clause",
                    (version["id"],),
                )
            ).fetchall()
        return PolicyBundle(
            clauses=[Clause.model_validate(row) for row in rows],
            rules=RefundRules.model_validate(version["rules"]),
        )

    async def search(self, session: Session, query: str, limit: int = 4) -> list[Clause]:
        """Meaning and keyword search, merged by rank (reciprocal rank fusion)."""
        vector = np.array(await self._embedder.query(query))
        async with self._db.as_customer(session.store_id, session.person_id) as conn:
            rows = await (
                await conn.execute(
                    """
                    with current as (
                        select c.* from agent.policy_chunks c
                        join agent.policy_versions v on v.id = c.policy_version_id
                        where v.active and v.embedder = %(embedder)s
                    ), q as (
                        -- Match any word; plainto_tsquery alone would require all of them.
                        select replace(plainto_tsquery('english', %(query)s)::text, '&', '|')
                               ::tsquery as words
                    ), by_meaning as (
                        select id, rank() over (order by embedding <=> %(vector)s) as rank
                        from current
                    ), by_words as (
                        select id, rank() over (order by ts_rank(tsv, words) desc) as rank
                        from current, q where tsv @@ words
                    )
                    select c.clause as id, c.title, c.body
                    from current c
                    join by_meaning m using (id)
                    left join by_words w using (id)
                    order by 1.0 / (60 + m.rank) + coalesce(1.0 / (60 + w.rank), 0) desc,
                             c.clause
                    limit %(limit)s
                    """,
                    {
                        "embedder": self._embedder.name,
                        "query": query,
                        "vector": vector,
                        "limit": limit,
                    },
                )
            ).fetchall()
        return [Clause.model_validate(row) for row in rows]
