"""`rag-audit verify`: recompute the audit hash chain; exit 0 intact, 1 tampered, 2 unusable."""

import argparse
import asyncio
import os
import sys

from rag_platform.adapters.sql_audit import verify_chain


def _admin_dsn() -> str:
    """DATABASE_ADMIN_URL_FILE wins over DATABASE_ADMIN_URL; never printed."""
    path = os.environ.get("DATABASE_ADMIN_URL_FILE", "")
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return ""
    return os.environ.get("DATABASE_ADMIN_URL", "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rag-audit")
    parser.add_argument("command", choices=["verify"])
    parser.parse_args(argv)
    dsn = _admin_dsn()
    if not dsn:
        print("DATABASE_ADMIN_URL(_FILE) is not set (the chain spans tenants: owner connection)")
        return 2
    try:
        checked, bad = asyncio.run(verify_chain(dsn))
    except Exception as exc:
        print(f"audit verify could not run: {type(exc).__name__}")
        return 2
    if bad is None:
        print(f"audit chain intact: {checked} rows verified")
        return 0
    print(f"audit chain BROKEN at audit_id={bad} ({checked} rows checked)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
