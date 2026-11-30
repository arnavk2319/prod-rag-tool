"""`rag-registry`: register prompts, promote `champion`, sync it into `registry_pointers`.

register  files prompts/*.md -> MLflow prompt versions (idempotent)
promote   NAME VERSION: set the MLflow `champion` alias
sync      NAME: read `champion` from MLflow and mirror it into Postgres (gate run required)
Exit 0 ok, 1 refused (no passing gate run), 2 unusable (config or MLflow/DB unavailable).
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from rag_platform.adapters import mlflow_prompts
from rag_platform.adapters._pg import tx
from rag_platform.adapters.registry_sync import sync_pointer
from rag_platform.domain.errors import Conflict, ValidationFailed

ROOT = Path(__file__).resolve().parents[3]


async def _sync(dsn: str, name: str, version: str, tenant: str) -> str | None:
    async with tx(dsn, role=None, tenant_id=tenant) as conn:
        return await sync_pointer(conn, name=name, version=version, tenant_id=tenant, actor="cli")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rag-registry")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("register")
    pr = sub.add_parser("promote")
    pr.add_argument("name")
    pr.add_argument("version")
    sy = sub.add_parser("sync")
    sy.add_argument("name")
    args = ap.parse_args(argv)
    uri = os.environ.get("MLFLOW_TRACKING_URI", "")
    if not uri:
        print("MLFLOW_TRACKING_URI is not set")
        return 2
    try:
        if args.cmd == "register":
            for name, ver in mlflow_prompts.register_prompts(uri, ROOT / "prompts").items():
                print(f"{name}: version {ver}")
        elif args.cmd == "promote":
            mlflow_prompts.promote_champion(uri, args.name, args.version)
            print(f"{args.name}: champion -> {args.version}")
        else:
            dsn = os.environ.get("DATABASE_ADMIN_URL", "")
            version = mlflow_prompts.champion_version(uri, args.name)
            if not dsn or version is None:
                print("DATABASE_ADMIN_URL unset or no champion alias in MLflow")
                return 2
            tenant = os.environ.get("REGISTRY_AUDIT_TENANT", "system")
            old = asyncio.run(_sync(dsn, args.name, version, tenant))
            print(f"{args.name}: pointer {old} -> {version}")
    except (Conflict, ValidationFailed) as exc:
        print(f"refused: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"registry command failed: {type(exc).__name__}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
