#!/usr/bin/env python3
"""
Operator CLI for the multivector migration (logic: shared/multivector_migration.py).

The ingestion service migrates legacy dense collections automatically on
startup; search is unavailable while it runs (~13 points/s on int-ai). To
avoid that window, pre-build the multivector collections while the previous
release still serves, then deploy: on startup only the delta since the
pre-build is embedded and the alias is switched.

  python scripts/reindex_multivector.py build      # pre-build <name>_mv1, no switch
  python scripts/reindex_multivector.py migrate    # build + delta + alias switch now
  python scripts/reindex_multivector.py status
  python scripts/reindex_multivector.py rollback --yes   # alias -> <name>_dense1 (previous release)

Env: QDRANT_URL, EMBEDDING_PROVIDER_URL, EMBEDDING_API_KEY.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

import httpx
from qdrant_client import AsyncQdrantClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from shared import multivector, multivector_migration as mig  # noqa: E402


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["build", "migrate", "status", "rollback"])
    parser.add_argument("--collections", nargs="+", default=mig.COLLECTIONS)
    parser.add_argument("--yes", action="store_true", help="confirm rollback")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.command == "rollback" and not args.yes:
        print("rollback points the live aliases at the frozen dense copies; pass --yes", file=sys.stderr)
        return 2

    client = AsyncQdrantClient(url=os.getenv("QDRANT_URL", "http://qdrant:6333"), timeout=120)
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=10)) as http:
        if args.command in ("build", "migrate"):
            provider = multivector.provider_from_env()
            if args.command == "migrate":
                state = mig.MigrationState()
                await mig.ensure_collections(client, provider, http, state, args.collections)
                print(state.to_dict())
                return 0 if state.ready else 1
            for base in args.collections:
                await mig.build(client, provider, http, base)
        elif args.command == "rollback":
            for base in args.collections:
                print(base, "rolled back" if await mig.rollback(client, base) else "skipped")
        else:
            for base in args.collections:
                real = await mig.real_collection(client, base)
                counts = {}
                for name in (real, base + mig.MV_SUFFIX, base + mig.DENSE_SUFFIX):
                    if name and await client.collection_exists(name):
                        counts[name] = (await client.count(name, exact=True)).count
                layout = ("multivector" if real and await mig.is_multivector(client, real)
                          else "dense" if real else "missing")
                print(f"{base}: serves={real} ({layout}) {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
