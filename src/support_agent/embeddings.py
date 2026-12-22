"""Turn text into vectors. The local model needs no account; swap in a hosted one here later."""

import asyncio
import hashlib
import math
import re
from typing import Protocol

DIMENSIONS = 384


class Embedder(Protocol):
    name: str

    async def documents(self, texts: list[str]) -> list[list[float]]: ...

    async def query(self, text: str) -> list[float]: ...


class LocalEmbedder:
    """BGE small, run on the CPU. Downloads about 70 MB the first time it is used."""

    name = "BAAI/bge-small-en-v1.5"

    def __init__(self) -> None:
        from fastembed import TextEmbedding

        self._model = TextEmbedding(self.name)

    async def documents(self, texts: list[str]) -> list[list[float]]:
        return await asyncio.to_thread(
            lambda: [vector.tolist() for vector in self._model.embed(texts)]
        )

    async def query(self, text: str) -> list[float]:
        vector: list[float] = await asyncio.to_thread(
            lambda: next(iter(self._model.query_embed(text))).tolist()
        )
        return vector


class HashEmbedder:
    """Word hashing: fast, repeatable and offline. For tests, not for real search quality."""

    name = "hash"

    async def documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    async def query(self, text: str) -> list[float]:
        return self._embed(text)

    @staticmethod
    def _embed(text: str) -> list[float]:
        vector = [0.0] * DIMENSIONS
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            digest = hashlib.sha256(word[:5].encode()).digest()
            vector[int.from_bytes(digest[:4], "big") % DIMENSIONS] += 1.0
        vector[0] += 0.01  # Never all zeros, which cosine distance can't handle.
        norm = math.sqrt(sum(x * x for x in vector))
        return [x / norm for x in vector]


def make_embedder(kind: str) -> Embedder:
    return LocalEmbedder() if kind == "local" else HashEmbedder()
