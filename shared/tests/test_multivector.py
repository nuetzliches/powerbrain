"""Tests for shared.multivector (Sauerkraut ColBERT + MUVERA + BM25 profile)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from qdrant_client.http import models as q

from shared import multivector as mv


def _response_body(count: int, input_type: str, tokens: int = 3) -> dict:
    return {
        "object": "list", "model": mv.MODEL, "revision": mv.REVISION, "profile": mv.PROFILE_ID,
        "input_type": input_type, "dimensions": mv.TOKEN_DIM,
        "data": [
            {"index": i, "embedding": [[0.1] * mv.TOKEN_DIM] * tokens,
             "token_count": tokens, "muvera": [0.0] * mv.MUVERA_DIM}
            for i in reversed(range(count))  # server order is not guaranteed
        ],
    }


def _resp(status: int, body: dict | None = None, headers: dict | None = None) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status
    resp.headers = headers or {}
    resp.json.return_value = body or {}
    resp.raise_for_status = MagicMock()
    if status >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError("err", request=MagicMock(), response=resp)
    return resp


@pytest.fixture
def fake_bm25():
    async def _bm25(texts, input_type):
        return [q.SparseVector(indices=[i], values=[1.0]) for i, _ in enumerate(texts)]
    with patch.object(mv, "bm25", side_effect=_bm25) as m:
        yield m


@pytest.fixture
def no_sleep():
    with patch.object(mv.asyncio, "sleep", new=AsyncMock()) as m:
        yield m


class TestProviderFromEnv:
    def test_reads_embedding_settings(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_PROVIDER_URL", "https://ai.example")
        monkeypatch.setenv("EMBEDDING_API_KEY", "secret")
        provider = mv.provider_from_env()
        assert provider.base_url == "https://ai.example"
        assert provider.headers == {"Authorization": "Bearer secret"}
        assert provider.model == mv.MODEL

    async def test_missing_url_fails_on_use(self, monkeypatch):
        monkeypatch.delenv("EMBEDDING_PROVIDER_URL", raising=False)
        provider = mv.provider_from_env()
        with pytest.raises(RuntimeError, match="EMBEDDING_PROVIDER_URL"):
            await provider.embed(AsyncMock(), ["x"], "query")


class TestBatches:
    def test_split_by_count(self):
        batches = mv.request_batches(["x"] * 70)
        assert [len(b) for b in batches] == [32, 32, 6]

    def test_split_by_characters(self):
        text = "a" * 30_000
        batches = mv.request_batches([text] * 5)
        assert [len(b) for b in batches] == [4, 1]

    @pytest.mark.parametrize("bad", ["", "   ", "a" * (mv.MAX_TEXT_LENGTH + 1)])
    def test_rejects_invalid_text(self, bad):
        with pytest.raises(ValueError):
            mv.request_batches([bad])


class TestValidateResponse:
    def test_sorted_by_index(self):
        items = mv.validate_response(_response_body(3, "document"), 3, "document")
        assert [i["index"] for i in items] == [0, 1, 2]

    def test_identity_mismatch(self):
        body = _response_body(1, "query")
        body["revision"] = "other"
        with pytest.raises(ValueError, match="identity"):
            mv.validate_response(body, 1, "query")

    def test_input_type_mismatch(self):
        with pytest.raises(ValueError, match="identity"):
            mv.validate_response(_response_body(1, "document"), 1, "query")

    def test_cardinality_mismatch(self):
        with pytest.raises(ValueError, match="cardinality"):
            mv.validate_response(_response_body(2, "query"), 3, "query")

    def test_bad_shape(self):
        body = _response_body(1, "query")
        body["data"][0]["muvera"] = [0.0] * 10
        with pytest.raises(ValueError, match="Invalid"):
            mv.validate_response(body, 1, "query")

    def test_query_token_limit(self):
        with pytest.raises(ValueError, match="Invalid"):
            mv.validate_response(_response_body(1, "query", tokens=mv.QUERY_TOKENS + 1), 1, "query")

    def test_non_finite(self):
        body = _response_body(1, "document")
        body["data"][0]["embedding"][0] = [float("nan")] * mv.TOKEN_DIM
        with pytest.raises(ValueError, match="Invalid"):
            mv.validate_response(body, 1, "document")


class TestProvider:
    async def test_embed_documents(self, fake_bm25):
        http = AsyncMock(spec=httpx.AsyncClient)
        http.post.return_value = _resp(200, _response_body(2, "document"))
        provider = mv.MultivectorProvider("https://ai.example/", api_key="k")
        result = await provider.embed(http, ["a", "b"], "document")
        assert len(result) == 2
        args, kwargs = http.post.call_args
        assert args[0] == "https://ai.example/v1/embeddings/multivector"
        assert kwargs["headers"] == {"Authorization": "Bearer k"}
        assert kwargs["json"]["input_type"] == "document"
        assert kwargs["json"]["include_muvera"] is True
        assert set(result[0].point_vectors()) == {"colbert", "muvera", "bm25"}
        fake_bm25.assert_awaited_once_with(["a", "b"], "document")

    async def test_query_vectors_not_indexable(self, fake_bm25):
        http = AsyncMock(spec=httpx.AsyncClient)
        http.post.return_value = _resp(200, _response_body(1, "query"))
        [vec] = await mv.MultivectorProvider("u").embed(http, ["frage"], "query")
        with pytest.raises(ValueError):
            vec.point_vectors()

    async def test_empty_and_bad_type(self):
        provider = mv.MultivectorProvider("u")
        assert await provider.embed(AsyncMock(), [], "query") == []
        with pytest.raises(ValueError):
            await provider.embed(AsyncMock(), ["x"], "passage")

    async def test_retry_on_429_honours_retry_after(self, fake_bm25, no_sleep):
        http = AsyncMock(spec=httpx.AsyncClient)
        http.post.side_effect = [_resp(429, headers={"Retry-After": "1"}), _resp(200, _response_body(1, "query"))]
        result = await mv.MultivectorProvider("u").embed(http, ["x"], "query")
        assert len(result) == 1
        no_sleep.assert_awaited_once_with(1.0)

    async def test_retry_on_connect_error(self, fake_bm25, no_sleep):
        http = AsyncMock(spec=httpx.AsyncClient)
        http.post.side_effect = [httpx.ConnectError("down"), _resp(200, _response_body(1, "query"))]
        assert len(await mv.MultivectorProvider("u").embed(http, ["x"], "query")) == 1

    async def test_gives_up_after_max_attempts(self, fake_bm25, no_sleep):
        http = AsyncMock(spec=httpx.AsyncClient)
        http.post.return_value = _resp(502)
        with pytest.raises(httpx.HTTPStatusError):
            await mv.MultivectorProvider("u").embed(http, ["x"], "query")
        assert http.post.await_count == mv.MAX_ATTEMPTS

    async def test_connect_error_exhausted(self, fake_bm25, no_sleep):
        http = AsyncMock(spec=httpx.AsyncClient)
        http.post.side_effect = httpx.ConnectError("down")
        with pytest.raises(httpx.ConnectError):
            await mv.MultivectorProvider("u").embed(http, ["x"], "query")

    async def test_client_error_not_retried(self, fake_bm25, no_sleep):
        http = AsyncMock(spec=httpx.AsyncClient)
        http.post.return_value = _resp(401)
        with pytest.raises(httpx.HTTPStatusError):
            await mv.MultivectorProvider("u").embed(http, ["x"], "query")
        assert http.post.await_count == 1

    async def test_health_check_uses_models_endpoint(self):
        http = AsyncMock(spec=httpx.AsyncClient)
        http.get.return_value = _resp(200)
        assert await mv.MultivectorProvider("https://ai.example", "k").health_check(http) is True
        assert http.get.call_args.args[0] == "https://ai.example/v1/models"
        http.get.return_value = _resp(503)
        assert await mv.MultivectorProvider("u").health_check(http) is False
        http.get.side_effect = httpx.ConnectError("down")
        assert await mv.MultivectorProvider("u").health_check(http) is False
        assert await mv.MultivectorProvider("").health_check(http) is False


class TestBm25:
    async def test_uses_query_embed_for_queries(self):
        value = MagicMock()
        value.indices.tolist.return_value = [7]
        value.values.tolist.return_value = [0.5]
        encoder = MagicMock()
        encoder.query_embed.return_value = [value]
        encoder.embed.return_value = [value]
        with patch.object(mv, "_lexical_encoder", return_value=encoder):
            [sq] = await mv.bm25(["frage"], "query")
            await mv.bm25(["dok"], "document")
        assert sq.indices == [7] and sq.values == [0.5]
        encoder.query_embed.assert_called_once_with(["frage"])
        encoder.embed.assert_called_once_with(["dok"])


class TestQdrant:
    def test_vectors_config(self):
        cfg = mv.vectors_config()
        assert cfg["muvera"].size == 10240
        assert cfg["colbert"].multivector_config.comparator == q.MultiVectorComparator.MAX_SIM
        assert cfg["colbert"].hnsw_config.m == 0
        assert mv.sparse_vectors_config()["bm25"].modifier == q.Modifier.IDF

    async def test_create_collection(self):
        client = AsyncMock()
        await mv.create_collection(client, "pb_general_mv1")
        kwargs = client.create_collection.call_args.kwargs
        assert kwargs["collection_name"] == "pb_general_mv1"
        assert "bm25" in kwargs["sparse_vectors_config"]

    async def test_search_prefetch_and_maxsim(self):
        client = AsyncMock()
        client.query_points.return_value = MagicMock(points=["p"])
        vec = mv.MultiVector(tokens=[[0.1] * 128], muvera=[0.0] * 10240,
                             sparse=q.SparseVector(indices=[1], values=[1.0]), input_type="query")
        flt = q.Filter(must=[q.FieldCondition(key="project", match=q.MatchValue(value="x"))])
        points = await mv.search(client, "pb_general", vec, flt, limit=10, candidates=200)
        assert points == ["p"]
        kwargs = client.query_points.call_args.kwargs
        assert kwargs["using"] == "colbert"
        assert kwargs["query_filter"] is flt
        assert [p.using for p in kwargs["prefetch"]] == ["muvera", "bm25"]
        assert all(p.limit == 200 and p.filter is flt for p in kwargs["prefetch"])

    async def test_search_rejects_document_encoding(self):
        vec = mv.MultiVector(tokens=[[0.1] * 128], muvera=[0.0] * 10240,
                             sparse=q.SparseVector(indices=[], values=[]), input_type="document")
        with pytest.raises(ValueError):
            await mv.search(AsyncMock(), "c", vec, None, limit=5)

    async def test_search_candidates_from_env(self, monkeypatch):
        monkeypatch.setenv("MULTIVECTOR_CANDIDATES", "50")
        client = AsyncMock()
        client.query_points.return_value = MagicMock(points=[])
        vec = mv.MultiVector(tokens=[[0.1] * 128], muvera=[0.0] * 10240,
                             sparse=q.SparseVector(indices=[], values=[]), input_type="query")
        await mv.search(client, "c", vec, None, limit=80)
        assert client.query_points.call_args.kwargs["prefetch"][0].limit == 80
