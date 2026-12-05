"""Search: ColBERT MaxSim ranking (no reranker model), metadata boosts, oversampling before OPA."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from qdrant_client.http import models as q

import server
from server import SearchIndexMigrating, _apply_heuristic_boosts, _search_limit, rank_results, vector_search
from shared.multivector import MultiVector


def _query_vector() -> MultiVector:
    return MultiVector(tokens=[[0.1] * 128] * 32, muvera=[0.0] * 10240,
                       sparse=q.SparseVector(indices=[1], values=[1.0]), input_type="query")


@pytest.fixture
def mv_provider(monkeypatch):
    provider = MagicMock()
    provider.embed = AsyncMock(return_value=[_query_vector()])
    monkeypatch.setattr(server, "multivector_provider", provider)
    cache = MagicMock()
    cache.get.return_value = None
    monkeypatch.setattr(server, "multivector_query_cache", cache)
    return provider


@pytest.fixture
def docs():
    return [
        {"id": "a", "content": "A", "score": 20.0, "metadata": {"project": "x"}},
        {"id": "b", "content": "B", "score": 19.0, "metadata": {"project": "y", "isCorrection": True}},
        {"id": "c", "content": "C", "score": 10.0, "metadata": {}},
    ]


class TestRankResults:
    def test_relative_scores_and_order(self, docs):
        result = rank_results(docs, top_n=2)
        assert [r["id"] for r in result] == ["a", "b"]
        assert result[0]["rerank_score"] == 1.0
        assert result[1]["rerank_score"] == 0.95
        assert result[0]["score"] == 20.0  # raw MaxSim kept
        assert [r["rank"] for r in result] == [1, 2]
        assert set(result[0]) == {"id", "content", "score", "rerank_score", "rank", "metadata"}

    def test_boost_corrections_relative_to_best(self, docs):
        result = rank_results(docs, top_n=3, rerank_options={"boost_corrections": 0.1})
        assert result[0]["id"] == "b"
        assert result[0]["rerank_score"] == pytest.approx(1.05)

    def test_project_boost_reorders(self, docs):
        result = rank_results(docs, top_n=3,
                              rerank_options={"match_project": "y", "boost_same_project": 0.1})
        assert [r["id"] for r in result][:2] == ["b", "a"]

    def test_empty(self):
        assert rank_results([], top_n=5) == []

    def test_zero_scores_do_not_divide_by_zero(self):
        result = rank_results([{"id": "a", "content": "A", "score": 0.0}], top_n=1)
        assert result[0]["rerank_score"] == 0.0


class TestHeuristicBoosts:
    @pytest.fixture
    def ranked(self):
        return [
            {"id": "a", "rerank_score": 0.80, "metadata": {"project": "PROJ-1", "userName": "alice"}},
            {"id": "b", "rerank_score": 0.85, "metadata": {
                "project": "PROJ-2", "userName": "bob",
                "files": ["src/api/users.ts", "src/models/user.ts"]}},
        ]

    def test_same_project(self, ranked):
        r = _apply_heuristic_boosts(ranked, {"match_project": "PROJ-1", "boost_same_project": 0.1})
        assert [d["rerank_score"] for d in r] == pytest.approx([0.90, 0.85])

    def test_same_author(self, ranked):
        r = _apply_heuristic_boosts(ranked, {"match_author": "bob", "boost_same_author": 0.05})
        assert [d["rerank_score"] for d in r] == pytest.approx([0.80, 0.90])

    def test_file_overlap_partial(self, ranked):
        r = _apply_heuristic_boosts(ranked, {
            "match_files": ["src/api/users.ts", "src/api/orders.ts"], "boost_file_overlap": 0.10})
        assert [d["rerank_score"] for d in r] == pytest.approx([0.80, 0.90])

    def test_corrections_only_with_flag_and_weight(self, ranked):
        ranked[0]["metadata"]["isCorrection"] = True
        assert _apply_heuristic_boosts([dict(ranked[0])], {})[0]["rerank_score"] == pytest.approx(0.80)
        r = _apply_heuristic_boosts(ranked, {"boost_corrections": 0.15})
        assert [d["rerank_score"] for d in r] == pytest.approx([0.95, 0.85])


def test_search_limit_oversamples():
    assert _search_limit(10) == 10 * server.OVERSAMPLE_FACTOR


class TestVectorSearch:
    async def test_query_encoding_and_prefetch(self, mv_provider, monkeypatch):
        qdrant = AsyncMock()
        qdrant.query_points.return_value = MagicMock(points=["hit"])
        monkeypatch.setattr(server, "qdrant", qdrant)
        flt = q.Filter(must=[q.FieldCondition(key="layer", match=q.MatchValue(value="L2"))])

        points = await vector_search("pb_general", "Reisekosten", flt, 50)

        assert points == ["hit"]
        assert mv_provider.embed.call_args.args[1:] == (["Reisekosten"], "query")
        kwargs = qdrant.query_points.call_args.kwargs
        assert kwargs["collection_name"] == "pb_general"
        assert kwargs["using"] == "colbert"
        assert kwargs["limit"] == 50
        assert kwargs["query_filter"] is flt

    async def test_query_cache_hit_skips_embedding(self, mv_provider, monkeypatch):
        server.multivector_query_cache.get.return_value = _query_vector()
        qdrant = AsyncMock()
        qdrant.query_points.return_value = MagicMock(points=[])
        monkeypatch.setattr(server, "qdrant", qdrant)
        await vector_search("pb_code", "frage", None, 5)
        mv_provider.embed.assert_not_awaited()

    async def test_legacy_dense_collection_reports_migration(self, mv_provider, monkeypatch):
        qdrant = AsyncMock()
        qdrant.query_points.side_effect = Exception("Wrong input: Not existing vector name error: colbert")
        monkeypatch.setattr(server, "qdrant", qdrant)
        with pytest.raises(SearchIndexMigrating, match="being migrated"):
            await vector_search("pb_general", "q", None, 10)

    async def test_other_errors_pass_through(self, mv_provider, monkeypatch):
        qdrant = AsyncMock()
        qdrant.query_points.side_effect = ConnectionError("qdrant down")
        monkeypatch.setattr(server, "qdrant", qdrant)
        with pytest.raises(ConnectionError):
            await vector_search("pb_general", "q", None, 10)
