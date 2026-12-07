"""Migration of dense collections to the multivector layout (qdrant-client in-memory mode)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models as q

from shared import multivector_migration as mig
from shared.multivector import MultiVector


def _fake_embed(http, texts, input_type):
    return [MultiVector(tokens=[[0.1] * 128, [0.2] * 128], muvera=[0.0] * 10240,
                        sparse=q.SparseVector(indices=[i + 1], values=[1.0]), input_type=input_type)
            for i, _ in enumerate(texts)]


@pytest.fixture
def provider():
    p = MagicMock()
    p.embed = AsyncMock(side_effect=_fake_embed)
    return p


@pytest.fixture
async def client():
    c = AsyncQdrantClient(location=":memory:")
    yield c
    await c.close()


async def _dense(client, name="pb_general", n=5, with_textless=True):
    await client.create_collection(name, vectors_config=q.VectorParams(size=4, distance=q.Distance.COSINE))
    points = [q.PointStruct(id=i, vector=[0.1, 0.2, 0.3, float(i)],
                            payload={"text": f"Eintrag {i}", "source_type": "timesheet"}) for i in range(1, n + 1)]
    if with_textless:
        points.append(q.PointStruct(id=99, vector=[0.1] * 4, payload={"layer": "L0"}))
    await client.upsert(name, points=points, wait=True)


class TestEnsureCollections:
    async def test_missing_collections_are_created_as_aliases(self, client, provider):
        state = mig.MigrationState()
        await mig.ensure_collections(client, provider, None, state, ["pb_code"])
        assert state.ready
        assert await mig.real_collection(client, "pb_code") == "pb_code_mv1"
        assert await mig.is_multivector(client, "pb_code_mv1")
        provider.embed.assert_not_awaited()

    async def test_dense_collection_is_migrated_and_switched(self, client, provider):
        await _dense(client)
        state = mig.MigrationState()
        await mig.ensure_collections(client, provider, None, state, ["pb_general"])

        assert state.ready and state.error == ""
        assert await mig.real_collection(client, "pb_general") == "pb_general_mv1"
        # payload + ids kept, textless point not migrated
        migrated = await client.retrieve("pb_general", ids=[1, 2, 99], with_payload=True)
        assert {p.id for p in migrated} == {1, 2}
        assert migrated[0].payload["source_type"] == "timesheet"
        # frozen dense copy keeps everything for the rollback
        assert (await client.count("pb_general_dense1")).count == 6

    async def test_already_multivector_is_left_alone(self, client, provider):
        await mig.ensure_collections(client, provider, None, mig.MigrationState(), ["pb_rules"])
        provider.embed.reset_mock()
        state = mig.MigrationState()
        await mig.ensure_collections(client, provider, None, state, ["pb_rules"])
        assert state.ready
        provider.embed.assert_not_awaited()

    async def test_failure_is_reported_in_state(self, client, provider):
        await _dense(client)
        provider.embed.side_effect = RuntimeError("gateway down")
        state = mig.MigrationState()
        await mig.ensure_collections(client, provider, None, state, ["pb_general"])
        assert state.status == "failed"
        assert "gateway down" in state.error
        # old collection untouched, nothing switched
        assert await mig.real_collection(client, "pb_general") == "pb_general"


class TestBuildAndCutover:
    async def test_build_is_resumable(self, client, provider):
        await _dense(client, with_textless=False)
        await mig.build(client, provider, None, "pb_general")
        first_calls = provider.embed.await_count
        state = mig.MigrationState()
        await mig.build(client, provider, None, "pb_general", state)
        assert provider.embed.await_count == first_calls  # nothing re-embedded
        assert state.done == state.total == 5

    async def test_cutover_applies_writes_and_deletes_since_build(self, client, provider):
        await _dense(client, with_textless=False)
        await mig.build(client, provider, None, "pb_general")
        # changes in the old collection while the build was waiting for the deploy
        await client.upsert("pb_general", points=[q.PointStruct(
            id=50, vector=[0.4] * 4, payload={"text": "neu"})], wait=True)
        await client.delete("pb_general", points_selector=q.PointIdsList(points=[1]), wait=True)

        await mig.cutover(client, provider, None, "pb_general")

        ids = {p.id for p in (await client.scroll("pb_general", limit=100))[0]}
        assert ids == {2, 3, 4, 5, 50}

    async def test_build_and_cutover_noop_without_source(self, client, provider):
        await mig.build(client, provider, None, "pb_code")
        await mig.cutover(client, provider, None, "pb_code")
        assert not await client.collection_exists("pb_code_mv1")


class TestRollback:
    async def test_rollback_points_alias_at_dense_copy(self, client, provider):
        await _dense(client)
        await mig.ensure_collections(client, provider, None, mig.MigrationState(), ["pb_general"])
        assert await mig.rollback(client, "pb_general") is True
        assert await mig.real_collection(client, "pb_general") == "pb_general_dense1"

    async def test_rollback_without_copy_is_skipped(self, client, provider):
        await mig.ensure_collections(client, provider, None, mig.MigrationState(), ["pb_code"])
        assert await mig.rollback(client, "pb_code") is False


def test_state_dict_progress():
    state = mig.MigrationState(status="running", collection="pb_general", done=25, total=100)
    assert state.to_dict()["progress"] == 0.25
    assert not state.ready
    assert mig.MigrationState().to_dict()["progress"] is None
