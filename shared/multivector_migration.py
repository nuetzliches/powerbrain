"""
Migration of Qdrant collections to the multivector layout.

Collection names stay stable for every reader, writer and deleter through
Qdrant aliases: ``pb_general`` is an alias for ``pb_general_mv1``. A legacy
dense collection is re-embedded from its payload ``text`` (already the
pseudonymized/masked chunk the ingestion pipeline stored, so the PII
pipeline is not bypassed) with point IDs and payloads kept 1:1, which keeps
``documents_meta.l0_point_id/l1_point_id`` and vault references valid.

The dense collection is kept as frozen copy ``<name>_dense1`` for a rollback
with the previous release; drop it after acceptance.

Used by the ingestion service on startup (``ensure_collections``) and by
``scripts/reindex_multivector.py`` (pre-build while the old release serves,
status, rollback).
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass

from qdrant_client.http import models as q

from shared import multivector

log = logging.getLogger("pb-migration")

COLLECTIONS = ["pb_general", "pb_code", "pb_rules"]
MV_SUFFIX = "_mv1"
DENSE_SUFFIX = "_dense1"
PAGE = 64


@dataclass
class MigrationState:
    status: str = "pending"   # pending | running | done | failed
    collection: str = ""
    done: int = 0
    total: int = 0
    error: str = ""

    @property
    def ready(self) -> bool:
        return self.status == "done"

    def to_dict(self) -> dict:
        data = asdict(self)
        data["progress"] = round(self.done / self.total, 3) if self.total else None
        return data


async def real_collection(client, name: str) -> str | None:
    """Collection behind ``name`` (follows an alias), or None if absent."""
    for alias in (await client.get_aliases()).aliases:
        if alias.alias_name == name:
            return alias.collection_name
    return name if await client.collection_exists(name) else None


async def is_multivector(client, collection: str) -> bool:
    vectors = (await client.get_collection(collection)).config.params.vectors
    return isinstance(vectors, dict) and "colbert" in vectors


async def _all_ids(client, collection: str) -> set:
    ids, offset = set(), None
    while True:
        points, offset = await client.scroll(collection, limit=1000, offset=offset,
                                             with_payload=False, with_vectors=False)
        ids.update(p.id for p in points)
        if offset is None:
            return ids


async def _embed_points(client, provider, http, target: str, points) -> int:
    usable = [p for p in points
              if isinstance((p.payload or {}).get("text"), str) and p.payload["text"].strip()]
    for p in points:
        if p not in usable:
            log.warning("point %s has no text payload, not migrated", p.id)
    if usable:
        vectors = await provider.embed(http, [p.payload["text"] for p in usable], "document")
        await client.upsert(target, points=[
            q.PointStruct(id=p.id, vector=v.point_vectors(), payload=p.payload)
            for p, v in zip(usable, vectors)
        ], wait=True)
    return len(usable)


def _switch(alias: str, collection: str, alias_exists: bool) -> list:
    ops = []
    if alias_exists:
        ops.append(q.DeleteAliasOperation(delete_alias=q.DeleteAlias(alias_name=alias)))
    ops.append(q.CreateAliasOperation(create_alias=q.CreateAlias(collection_name=collection, alias_name=alias)))
    return ops


async def build(client, provider, http, base: str, state: MigrationState | None = None) -> None:
    """Fill ``<base>_mv1`` from the dense collection behind ``base``.

    Resumable: points already present in the target are skipped.
    """
    state = state or MigrationState()
    source, target = await real_collection(client, base), base + MV_SUFFIX
    if source is None or source == target:
        return
    if not await client.collection_exists(target):
        await multivector.create_collection(client, target)
        log.info("%s: created %s", base, target)
    present = await _all_ids(client, target)
    state.collection = base
    state.total = (await client.count(source, exact=True)).count
    state.done = len(present)
    started, written, offset = time.perf_counter(), 0, None
    while True:
        points, offset = await client.scroll(source, limit=PAGE, offset=offset,
                                             with_payload=True, with_vectors=False)
        todo = [p for p in points if p.id not in present]
        if todo:
            written += await _embed_points(client, provider, http, target, todo)
        state.done += len(todo)
        log.info("%s: %d/%d migrated (%.1f/s)", base, state.done, state.total,
                 written / max(time.perf_counter() - started, 1e-6))
        if offset is None:
            break


async def _copy_dense(client, source: str, frozen: str) -> None:
    if await client.collection_exists(frozen):
        return
    info = await client.get_collection(source)
    await client.create_collection(frozen, vectors_config=info.config.params.vectors,
                                   sparse_vectors_config=info.config.params.sparse_vectors)
    offset = None
    while True:
        points, offset = await client.scroll(source, limit=256, offset=offset,
                                             with_payload=True, with_vectors=True)
        if points:
            await client.upsert(frozen, points=[
                q.PointStruct(id=p.id, vector=p.vector, payload=p.payload) for p in points
            ], wait=True)
        if offset is None:
            break
    src = (await client.count(source, exact=True)).count
    dst = (await client.count(frozen, exact=True)).count
    if src != dst:
        raise RuntimeError(f"dense copy incomplete: {source}={src} {frozen}={dst}")
    log.info("frozen dense copy %s: %d points", frozen, dst)


async def cutover(client, provider, http, base: str) -> None:
    """Delta pass (writes/deletes since ``build``), frozen dense copy, alias switch."""
    source, target = await real_collection(client, base), base + MV_SUFFIX
    if source is None or source == target:
        return
    source_ids, target_ids = await _all_ids(client, source), await _all_ids(client, target)
    missing, stale = list(source_ids - target_ids), list(target_ids - source_ids)
    if stale:
        await client.delete(target, points_selector=q.PointIdsList(points=stale), wait=True)
    for i in range(0, len(missing), PAGE):
        points = await client.retrieve(source, ids=missing[i:i + PAGE], with_payload=True)
        await _embed_points(client, provider, http, target, points)
    log.info("%s: delta pass +%d / -%d", base, len(missing), len(stale))

    alias_exists = source != base
    if not alias_exists:  # real collection: keep a frozen copy, free the name for the alias
        await _copy_dense(client, source, base + DENSE_SUFFIX)
        await client.delete_collection(base)
    await client.update_collection_aliases(change_aliases_operations=_switch(base, target, alias_exists))
    log.info("%s: alias -> %s", base, target)


async def ensure_collection(client, provider, http, base: str, state: MigrationState) -> None:
    current = await real_collection(client, base)
    if current is None:
        target = base + MV_SUFFIX
        if not await client.collection_exists(target):
            await multivector.create_collection(client, target)
        await client.update_collection_aliases(change_aliases_operations=_switch(base, target, False))
        log.info("%s: created as alias -> %s", base, target)
        return
    if await is_multivector(client, current):
        return
    log.warning("%s: legacy dense collection %s, migrating to multivector", base, current)
    await build(client, provider, http, base, state)
    await cutover(client, provider, http, base)


async def ensure_collections(client, provider, http, state: MigrationState,
                             collections: list[str] | None = None) -> None:
    """Make every collection multivector-ready. Updates ``state`` for /health."""
    state.status, state.error = "running", ""
    try:
        for base in collections or COLLECTIONS:
            await ensure_collection(client, provider, http, base, state)
        state.status, state.collection = "done", ""
        log.info("multivector collections ready")
    except Exception as e:  # surfaced via /health; service stays up for reads
        state.status, state.error = "failed", str(e)[:500]
        log.exception("multivector migration failed")


async def rollback(client, base: str) -> bool:
    """Point ``base`` at the frozen dense copy (for the previous release)."""
    frozen = base + DENSE_SUFFIX
    current = await real_collection(client, base)
    if not await client.collection_exists(frozen) or current in (None, base):
        return False
    await client.update_collection_aliases(change_aliases_operations=_switch(base, frozen, True))
    log.warning("%s: alias -> %s; deletions made since the cutover are NOT in this copy", base, frozen)
    return True
