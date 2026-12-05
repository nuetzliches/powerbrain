"""
Multivector retrieval (Sauerkraut ColBERT + MUVERA + BM25).

Ported from the NEXUS reference implementation (nexus-belegio
``classifier-svc/app/multivector.py``) so Powerbrain uses the same
mechanism as the other int-ai consumers:

1. ``POST /v1/embeddings/multivector`` returns 128-dim token vectors and a
   10240-dim MUVERA vector per text (asymmetric: ``query`` vs ``document``).
2. BM25 sparse vectors are computed client-side (fastembed ``Qdrant/bm25``).
3. Qdrant fetches candidates via MUVERA and BM25 (prefetch) and scores the
   union exactly with ColBERT MaxSim. No separate reranker model is needed.

MaxSim is a sum over query tokens, not a probability: never compare it to
old cosine or cross-encoder thresholds.

Configuration: ``EMBEDDING_PROVIDER_URL`` (gateway serving
``/v1/embeddings/multivector``) and ``EMBEDDING_API_KEY`` (or
``EMBEDDING_API_KEY_FILE``). The model and revision are fixed: a different
profile needs new collections.
"""

from __future__ import annotations

import asyncio
import math
import os
from dataclasses import dataclass
from functools import lru_cache

import httpx
from qdrant_client.http import models as q

PROFILE_ID = "sauerkraut-128-v1"
MODEL = "nutsai-sauerkraut-colbert-115m"
REVISION = "66380d2ade3b5027bba83bdcdba052d0bb86dcdb"
TOKEN_DIM = 128
MUVERA_DIM = 10240
QUERY_TOKENS = 32
DOCUMENT_TOKENS = 512

# BM25 encoder; must be identical at index and query time.
LEXICAL = {"model": "Qdrant/bm25", "language": "german", "k": 1.2, "b": 0.75, "avg_len": 256}

# Gateway limits (nutsAI docker/embeddings/server.py)
MAX_BATCH_TEXTS = 32
MAX_TEXT_LENGTH = 32_768
MAX_BATCH_CHARACTERS = 131_072

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
MAX_ATTEMPTS = 5


@dataclass
class MultiVector:
    tokens: list[list[float]]
    muvera: list[float]
    sparse: q.SparseVector
    input_type: str

    def point_vectors(self) -> dict:
        if self.input_type != "document":
            raise ValueError("Only document encodings may be indexed")
        return {"colbert": self.tokens, "muvera": self.muvera, "bm25": self.sparse}


def request_batches(texts: list[str]) -> list[list[str]]:
    batches: list[list[str]] = []
    batch: list[str] = []
    characters = 0
    for text in texts:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Multivector input must contain text")
        if len(text) > MAX_TEXT_LENGTH:
            raise ValueError("Multivector input exceeds the per-text limit")
        if len(batch) == MAX_BATCH_TEXTS or characters + len(text) > MAX_BATCH_CHARACTERS:
            batches.append(batch)
            batch, characters = [], 0
        batch.append(text)
        characters += len(text)
    if batch:
        batches.append(batch)
    return batches


def _finite(vector, size: int) -> bool:
    return (isinstance(vector, list) and len(vector) == size
            and all(type(n) in (int, float) and math.isfinite(n) for n in vector))


def validate_response(data: dict, count: int, input_type: str) -> list[dict]:
    if (data.get("profile") != PROFILE_ID or data.get("revision") != REVISION
            or data.get("model") != MODEL or data.get("dimensions") != TOKEN_DIM
            or data.get("input_type") != input_type):
        raise ValueError("Multivector response identity mismatch")
    items = data.get("data")
    if (not isinstance(items, list) or len(items) != count
            or sorted(item.get("index", -1) for item in items) != list(range(count))):
        raise ValueError("Multivector response cardinality mismatch")
    max_tokens = QUERY_TOKENS if input_type == "query" else DOCUMENT_TOKENS
    for item in items:
        tokens = item.get("embedding")
        if (not isinstance(tokens, list) or not 1 <= len(tokens) <= max_tokens
                or not all(_finite(t, TOKEN_DIM) for t in tokens)
                or not _finite(item.get("muvera"), MUVERA_DIM)):
            raise ValueError("Invalid token/MUVERA vectors")
    return sorted(items, key=lambda item: item["index"])


@lru_cache(maxsize=1)
def _lexical_encoder():
    from fastembed import SparseTextEmbedding

    return SparseTextEmbedding(
        model_name=LEXICAL["model"], language=LEXICAL["language"],
        k=LEXICAL["k"], b=LEXICAL["b"], avg_len=LEXICAL["avg_len"],
        cache_dir=os.getenv("FASTEMBED_CACHE_PATH") or None,
    )


async def bm25(texts: list[str], input_type: str) -> list[q.SparseVector]:
    def encode() -> list[q.SparseVector]:
        encoder = _lexical_encoder()
        values = encoder.query_embed(texts) if input_type == "query" else encoder.embed(texts)
        return [q.SparseVector(indices=v.indices.tolist(), values=v.values.tolist()) for v in values]
    return await asyncio.to_thread(encode)


class MultivectorProvider:
    """Client for ``POST /v1/embeddings/multivector`` plus client-side BM25."""

    def __init__(self, base_url: str, api_key: str = "", model: str = MODEL):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    async def _post(self, http: httpx.AsyncClient, batch: list[str], input_type: str) -> dict:
        payload = {"model": self.model, "input": batch,
                   "input_type": input_type, "include_muvera": True}
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = await http.post(f"{self.base_url}/v1/embeddings/multivector",
                                       headers=self.headers, json=payload)
            except (httpx.ConnectError, httpx.TimeoutException):
                if attempt == MAX_ATTEMPTS:
                    raise
                await asyncio.sleep(min(60, 2 ** attempt))
                continue
            if resp.status_code in RETRYABLE_STATUS and attempt < MAX_ATTEMPTS:
                retry_after = resp.headers.get("Retry-After", "")
                delay = float(retry_after) if retry_after.isdigit() else min(60, 2 ** attempt)
                await asyncio.sleep(delay)
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError("unreachable")  # pragma: no cover

    async def embed(self, http: httpx.AsyncClient, texts: list[str],
                    input_type: str) -> list[MultiVector]:
        if not self.base_url:
            raise RuntimeError("EMBEDDING_PROVIDER_URL is not set (multivector gateway)")
        if input_type not in ("query", "document"):
            raise ValueError("input_type must be 'query' or 'document'")
        if not texts:
            return []
        dense: list[dict] = []
        for batch in request_batches(texts):
            data = await self._post(http, batch, input_type)
            dense.extend(validate_response(data, len(batch), input_type))
        sparse = await bm25(texts, input_type)
        return [MultiVector(tokens=d["embedding"], muvera=d["muvera"], sparse=s, input_type=input_type)
                for d, s in zip(dense, sparse)]

    async def health_check(self, http: httpx.AsyncClient) -> bool:
        """Cheap readiness probe (no inference): GET /v1/models."""
        if not self.base_url:
            return False
        try:
            resp = await http.get(f"{self.base_url}/v1/models", headers=self.headers)
            return resp.status_code == 200
        except Exception:
            return False


def provider_from_env() -> MultivectorProvider:
    """Provider configured from ``EMBEDDING_PROVIDER_URL`` / ``EMBEDDING_API_KEY``."""
    from shared.config import read_secret

    return MultivectorProvider(os.getenv("EMBEDDING_PROVIDER_URL", ""),
                               api_key=read_secret("EMBEDDING_API_KEY"))


def vectors_config() -> dict[str, q.VectorParams]:
    return {
        "muvera": q.VectorParams(size=MUVERA_DIM, distance=q.Distance.DOT, on_disk=True),
        "colbert": q.VectorParams(
            size=TOKEN_DIM, distance=q.Distance.DOT, on_disk=True,
            multivector_config=q.MultiVectorConfig(comparator=q.MultiVectorComparator.MAX_SIM),
            hnsw_config=q.HnswConfigDiff(m=0),  # rescoring only, no graph
        ),
    }


def sparse_vectors_config() -> dict[str, q.SparseVectorParams]:
    return {"bm25": q.SparseVectorParams(modifier=q.Modifier.IDF)}


async def create_collection(client, name: str) -> None:
    await client.create_collection(collection_name=name, vectors_config=vectors_config(),
                                   sparse_vectors_config=sparse_vectors_config())


async def search(client, collection: str, vector: MultiVector, query_filter: q.Filter | None,
                 limit: int, candidates: int | None = None):
    """BM25 + MUVERA candidates, exact ColBERT MaxSim scoring. Returns points."""
    if vector.input_type != "query":
        raise ValueError("Search requires the query encoding")
    if candidates is None:
        candidates = int(os.getenv("MULTIVECTOR_CANDIDATES", "200"))
    pool = max(limit, candidates)
    result = await client.query_points(
        collection_name=collection,
        prefetch=[
            q.Prefetch(query=vector.muvera, using="muvera", filter=query_filter, limit=pool),
            q.Prefetch(query=vector.sparse, using="bm25", filter=query_filter, limit=pool),
        ],
        query=vector.tokens, using="colbert", query_filter=query_filter,
        limit=limit, with_payload=True, with_vectors=False,
    )
    return result.points
