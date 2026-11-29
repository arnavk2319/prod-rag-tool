"""`rag-audit verify`: recompute the audit hash chain; exit 0 intact, 1 tampered, 2 unusable."""

import argparse
import asyncio
import os
import sys

from rag_platform.adapters.sql_audit import verify_chain


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rag-audit")
    parser.add_argument("command", choices=["verify"])
    parser.parse_args(argv)
    dsn = os.environ.get("DATABASE_ADMIN_URL", "")
    if not dsn:
        print("DATABASE_ADMIN_URL is not set (the chain spans tenants: owner connection)")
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
