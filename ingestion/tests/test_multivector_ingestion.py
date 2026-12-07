"""Ingestion writes named ColBERT/MUVERA/BM25 vectors; writes wait for the migration."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from qdrant_client.http import models as q

import ingestion_api
from ingestion_api import get_embedding, ingest_text_chunks
from shared.multivector import MultiVector


def _doc_vector() -> MultiVector:
    return MultiVector(tokens=[[0.1] * 128] * 2, muvera=[0.0] * 10240,
                       sparse=q.SparseVector(indices=[1], values=[1.0]), input_type="document")


@pytest.fixture
def mv_provider(monkeypatch):
    provider = MagicMock()
    provider.embed = AsyncMock(side_effect=lambda http, texts, input_type: [_doc_vector() for _ in texts])
    provider.health_check = AsyncMock(return_value=True)
    monkeypatch.setattr(ingestion_api, "multivector_provider", provider)
    return provider


@pytest.fixture(autouse=True)
def _patch_pipeline(monkeypatch):
    monkeypatch.setattr(ingestion_api, "http_client", AsyncMock())
    monkeypatch.setattr(ingestion_api, "qdrant", AsyncMock())
    monkeypatch.setattr(ingestion_api, "pg_pool", AsyncMock())
    scanner = MagicMock()
    scanner.scan_text.return_value = MagicMock(contains_pii=False, entity_counts={}, anonymized_text=None)
    monkeypatch.setattr(ingestion_api, "get_scanner", lambda: scanner)
    monkeypatch.setattr(ingestion_api, "check_opa_privacy", AsyncMock(return_value={
        "pii_action": "allow", "dual_storage_enabled": False, "retention_days": 365}))
    monkeypatch.setattr(ingestion_api, "check_opa_quality_gate",
                        AsyncMock(return_value={"allowed": True, "min_score": 0.0, "reason": ""}))


async def test_l2_points_carry_named_vectors(monkeypatch, mv_provider):
    monkeypatch.setattr(ingestion_api, "LAYER_GENERATION_ENABLED", False)
    await ingest_text_chunks(chunks=["erster Abschnitt", "zweiter Abschnitt"], collection="pb_general",
                             source="t.md", classification="internal", project="p", metadata={})

    mv_provider.embed.assert_awaited_once()
    assert mv_provider.embed.call_args.args[2] == "document"
    points = ingestion_api.qdrant.upsert.call_args_list[0].kwargs["points"]
    assert len(points) == 2
    for point in points:
        assert set(point.vector) == {"colbert", "muvera", "bm25"}
        assert point.payload["layer"] == "L2"


async def test_l0_l1_use_document_encoding(monkeypatch, mv_provider):
    monkeypatch.setattr(ingestion_api, "LAYER_GENERATION_ENABLED", True)
    completion = AsyncMock()
    completion.generate = AsyncMock(side_effect=["L0 Abstract", "# L1 Überblick"])
    monkeypatch.setattr(ingestion_api, "completion_provider", completion)

    await ingest_text_chunks(chunks=["Inhalt"], collection="pb_general", source="t.md",
                             classification="internal", project="p", metadata={})

    assert ingestion_api.qdrant.upsert.call_count == 3
    for call in ingestion_api.qdrant.upsert.call_args_list[1:]:
        assert set(call.kwargs["points"][0].vector) == {"colbert", "muvera", "bm25"}


async def test_get_embedding_returns_named_vectors(mv_provider):
    vectors = await get_embedding("Text")
    assert set(vectors) == {"colbert", "muvera", "bm25"}


async def test_writes_refused_while_migrating(monkeypatch, mv_provider):
    from fastapi import HTTPException
    monkeypatch.setattr(ingestion_api.migration_state, "status", "running")
    with pytest.raises(HTTPException) as exc:
        await ingest_text_chunks(chunks=["x"], collection="pb_general", source="t.md",
                                 classification="internal", project="p", metadata={})
    assert exc.value.status_code == 503
    assert exc.value.headers["Retry-After"] == "60"
    mv_provider.embed.assert_not_awaited()
    ingestion_api.qdrant.upsert.assert_not_awaited()
