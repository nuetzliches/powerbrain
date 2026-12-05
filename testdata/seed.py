#!/usr/bin/env python3
"""
Seed testdata into the knowledge base via the Ingestion API.

Reads documents from documents.json and sends each one through the
Ingestion API (POST /ingest). The API handles embedding (multivector
endpoint), PII scanning, OPA policy checks, and storage in Qdrant + PostgreSQL.

Usage:
    python3 seed.py                    # uses defaults
    INGESTION_URL=http://... python3 seed.py

Environment variables:
    INGESTION_URL  — Ingestion API base URL (default: http://ingestion:8081)
    QDRANT_URL     — Qdrant API base URL (default: http://qdrant:6333)
    MCP_URL        — MCP server base URL (default: http://mcp-server:8080)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

INGESTION_URL = os.environ.get("INGESTION_URL", "http://ingestion:8081")
QDRANT_URL = os.environ.get("QDRANT_URL", "http://qdrant:6333")
MCP_URL = os.environ.get("MCP_URL", "http://mcp-server:8080")
MCP_API_KEY = os.environ.get(
    "MCP_API_KEY",
    "pb_dev_localonly_do_not_use_in_production",
)


def _read_secret_env(name: str) -> str:
    """Mini read_secret without dragging in shared.config (seed runs as a thin script)."""
    file_path = os.environ.get(f"{name}_FILE")
    if file_path:
        try:
            with open(file_path) as fh:
                return fh.read().strip()
        except FileNotFoundError:
            pass
    return os.environ.get(name, "")


INGESTION_AUTH_TOKEN = _read_secret_env("INGESTION_AUTH_TOKEN")

MAX_WAIT_SECONDS = int(os.environ.get("MAX_WAIT_SECONDS", "120"))
POLL_INTERVAL = 3

DOCUMENTS_FILE = Path(__file__).parent / "documents.json"
DOCUMENTS_PII_FILE = Path(__file__).parent / "documents_pii.json"


# ── HTTP helpers ─────────────────────────────────────────────────────────────


def http_get(url: str, timeout: int = 10) -> dict | str | None:
    """GET request, returns parsed JSON (dict) or raw text on success, None on failure."""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode()
            try:
                return json.loads(body)
            except (json.JSONDecodeError, ValueError):
                return body  # plain text response (e.g. Qdrant healthz)
    except Exception:
        return None


def http_post(
    url: str,
    payload: dict,
    timeout: int = 120,
    *,
    auth: bool = False,
) -> dict:
    """POST request with JSON body, returns parsed JSON.

    Pass auth=True when the endpoint requires the MCP bearer token
    (anything under /mcp on the MCP server when AUTH_REQUIRED=true).
    The ingestion service uses its own bearer (INGESTION_AUTH_TOKEN);
    that is added automatically when posting to ``INGESTION_URL``.
    """
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if auth and MCP_API_KEY:
        headers["Authorization"] = f"Bearer {MCP_API_KEY}"
    elif INGESTION_AUTH_TOKEN and url.startswith(INGESTION_URL):
        headers["Authorization"] = f"Bearer {INGESTION_AUTH_TOKEN}"
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode()
        return json.loads(body) if body else {}


# ── Wait for services ────────────────────────────────────────────────────────


def wait_for_service(name: str, url: str) -> None:
    """Poll a URL until it returns 2xx, or give up after MAX_WAIT_SECONDS."""
    deadline = time.time() + MAX_WAIT_SECONDS
    while time.time() < deadline:
        result = http_get(url)
        if result is not None:
            print(f"  {name}: ready")
            return
        time.sleep(POLL_INTERVAL)
    print(f"  {name}: TIMEOUT after {MAX_WAIT_SECONDS}s — aborting", file=sys.stderr)
    sys.exit(1)


def wait_for_all_services() -> None:
    """Wait for all required services to be healthy."""
    print("Waiting for services...")
    wait_for_service("Qdrant", f"{QDRANT_URL}/healthz")
    wait_for_service("Ingestion API", f"{INGESTION_URL}/health")
    # MCP server has no /health — try initialize (auth required when
    # AUTH_REQUIRED=true, which is the default).
    deadline = time.time() + MAX_WAIT_SECONDS
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            http_post(
                f"{MCP_URL}/mcp",
                {
                    "jsonrpc": "2.0", "id": 0, "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "seed", "version": "1.0"},
                    },
                },
                auth=True,
            )
            print("  MCP server: ready")
            break
        except Exception as exc:
            last_err = exc
            time.sleep(POLL_INTERVAL)
    else:
        print(
            f"  MCP server: TIMEOUT — aborting (last error: {last_err})",
            file=sys.stderr,
        )
        sys.exit(1)
    print()


# ── Multivector collections ─────────────────────────────────────────────────


def wait_for_collections() -> None:
    """The ingestion service creates (or migrates) the multivector collections
    on startup; ingest calls get 503 until that is done."""
    print("Waiting for multivector collections...")
    deadline = time.time() + MAX_WAIT_SECONDS
    while time.time() < deadline:
        health = http_get(f"{INGESTION_URL}/health")
        state = (health or {}).get("multivector_migration", {}) if isinstance(health, dict) else {}
        if state.get("status") == "done":
            print("  collections: ready\n")
            return
        if state.get("status") == "failed":
            print(f"  collections: migration failed — {state.get('error')}", file=sys.stderr)
            sys.exit(1)
        time.sleep(POLL_INTERVAL)
    print(f"  collections: TIMEOUT after {MAX_WAIT_SECONDS}s — aborting", file=sys.stderr)
    sys.exit(1)


# ── Ingestion ────────────────────────────────────────────────────────────────


def ingest_document(doc: dict) -> dict:
    """Send a single document through the Ingestion API."""
    metadata: dict[str, object] = {
        "title": doc["title"],
        "original_source": doc["source"],
        "type": doc["type"],
        "seed_id": doc["id"],
    }
    # Optional: data_category is required for vault access via the PII policy.
    if doc.get("data_category"):
        metadata["data_category"] = doc["data_category"]
    # OPA's privacy policy blocks confidential ingestion unless a legal_basis
    # is supplied. The testdata is fictional — use a per-doc override or
    # fall back to "legitimate_interest" so the PII-vault demo can seed.
    if doc.get("legal_basis"):
        metadata["legal_basis"] = doc["legal_basis"]
    elif doc.get("classification") == "confidential":
        metadata["legal_basis"] = "legitimate_interest"

    payload = {
        "source": doc["content"],
        "source_type": "json",
        "collection": doc["collection"],
        "project": doc.get("project"),
        "classification": doc["classification"],
        "metadata": metadata,
    }
    return http_post(f"{INGESTION_URL}/ingest", payload)


# ── Verification ─────────────────────────────────────────────────────────────


def verify_seeded_data() -> bool:
    """Quick verification: search via MCP and check we get results."""
    print("Verifying seeded data via MCP search...")

    # Initialize MCP session (auth required)
    http_post(
        f"{MCP_URL}/mcp",
        {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "seed-verify", "version": "1.0"},
            },
        },
        auth=True,
    )

    # Search each collection
    collections = {
        "pb_general": "NovaTech",
        "pb_code": "Coding Standards",
        "pb_rules": "Datenklassifizierung",
    }

    all_ok = True
    for collection, query in collections.items():
        # agent_id/role are derived from the API key — no longer tool params.
        result = http_post(
            f"{MCP_URL}/mcp",
            {
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {
                    "name": "search_knowledge",
                    "arguments": {
                        "query": query,
                        "collection": collection,
                        "top_k": 1,
                    },
                },
            },
            auth=True,
        )

        try:
            content = json.loads(result["result"]["content"][0]["text"])
            total = content.get("total", 0)
            if total > 0:
                print(f"  {collection}: {total} result(s) found")
            else:
                print(f"  {collection}: WARNING — no results found", file=sys.stderr)
                all_ok = False
        except Exception as exc:
            print(f"  {collection}: ERROR — {exc}", file=sys.stderr)
            all_ok = False

    return all_ok


# ── Main ─────────────────────────────────────────────────────────────────────


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Seed Powerbrain knowledge base with testdata.")
    parser.add_argument(
        "--include-pii",
        action="store_true",
        default=os.environ.get("SEED_INCLUDE_PII") == "1",
        help="Also ingest documents_pii.json (customer records with German PII) "
             "for the sales-demo PII-vault walkthrough. Default off, or set SEED_INCLUDE_PII=1.",
    )
    parser.add_argument(
        "--no-base",
        action="store_true",
        default=os.environ.get("SEED_NO_BASE") == "1",
        help="Skip the base documents.json (e.g. to ingest only PII fixtures).",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()

    documents: list[dict] = []
    if not args.no_base:
        if not DOCUMENTS_FILE.exists():
            print(f"ERROR: {DOCUMENTS_FILE} not found", file=sys.stderr)
            return 1
        with open(DOCUMENTS_FILE) as f:
            documents.extend(json.load(f))

    if args.include_pii:
        if not DOCUMENTS_PII_FILE.exists():
            print(f"WARNING: {DOCUMENTS_PII_FILE} not found — skipping PII fixtures", file=sys.stderr)
        else:
            with open(DOCUMENTS_PII_FILE) as f:
                documents.extend(json.load(f))

    if not documents:
        print("ERROR: no documents to ingest (check --include-pii / --no-base flags)", file=sys.stderr)
        return 1

    print(f"Testdata Seed: {len(documents)} documents"
          f"{' (incl. PII fixtures)' if args.include_pii else ''}")
    print(f"  Ingestion API: {INGESTION_URL}")
    print(f"  Qdrant:        {QDRANT_URL}")
    print(f"  MCP:           {MCP_URL}")
    print()

    # 1. Wait for services
    wait_for_all_services()

    # 2. Collections are created by the ingestion service
    wait_for_collections()

    # 3. Ingest documents
    print(f"Ingesting {len(documents)} documents via Ingestion API...")
    t_start = time.time()
    errors: list[tuple[str, str]] = []
    ingested = 0

    for i, doc in enumerate(documents, 1):
        doc_id = doc["id"]
        try:
            result = ingest_document(doc)
            status = result.get("status", "unknown")
            chunks = result.get("chunks_ingested", 0)
            elapsed = time.time() - t_start

            if status == "ok":
                ingested += 1
                print(
                    f"  [{i:2d}/{len(documents)}] {doc['collection']:20s} | "
                    f"{doc['classification']:12s} | {doc['title'][:45]:45s} | "
                    f"{chunks} chunk(s) | {elapsed:.1f}s"
                )
            else:
                errors.append((doc_id, f"status={status}: {result}"))
                print(f"  [{i:2d}/{len(documents)}] WARN: {doc_id} — {result}", file=sys.stderr)

        except Exception as exc:
            errors.append((doc_id, str(exc)))
            print(f"  [{i:2d}/{len(documents)}] FAIL: {doc_id} — {exc}", file=sys.stderr)

    elapsed_total = time.time() - t_start
    print()
    print(f"Ingested {ingested}/{len(documents)} documents in {elapsed_total:.1f}s")

    if errors:
        print(f"\n{len(errors)} error(s):", file=sys.stderr)
        for doc_id, err in errors:
            print(f"  - {doc_id}: {err}", file=sys.stderr)

    # 5. Verify
    print()
    ok = verify_seeded_data()

    # Summary
    print()
    by_collection: dict[str, int] = {}
    by_classification: dict[str, int] = {}
    for doc in documents:
        by_collection[doc["collection"]] = by_collection.get(doc["collection"], 0) + 1
        by_classification[doc["classification"]] = by_classification.get(doc["classification"], 0) + 1

    print("Per Collection:")
    for coll, count in sorted(by_collection.items()):
        print(f"  {coll}: {count}")
    print("Per Classification:")
    for cls, count in sorted(by_classification.items()):
        print(f"  {cls}: {count}")

    if errors:
        return 1
    if not ok:
        print("\nWARNING: Verification found issues — data may be incomplete.", file=sys.stderr)
        return 1

    print("\nSeed completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
