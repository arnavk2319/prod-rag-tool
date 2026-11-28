"""`make seed`: write the role->label map. Users come from `users.build_store` (env password).

Run as the OWNER role (rag_app has SELECT only on role_labels): set SEED_DATABASE_URL, or it
falls back to DATABASE_URL. Idempotent.
"""

import os
import sys

import psycopg

from rag_platform.adapters._pg import normalize_dsn
from rag_platform.auth.rbac import ROLE_LABELS
from rag_platform.auth.users import resolve_seed_password, seed_usernames


def seed(dsn: str) -> int:
    """Insert role_labels (sync, own transaction); returns the number of seeded users."""
    with psycopg.connect(normalize_dsn(dsn)) as conn:
        for role, labels in ROLE_LABELS.items():
            for label in labels:
                conn.execute(
                    "INSERT INTO role_labels (role, label) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (role, label),
                )
    return len(seed_usernames())


def main() -> int:
    dsn = os.environ.get("SEED_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not dsn:
        print("seed: set SEED_DATABASE_URL (owner role) or DATABASE_URL", file=sys.stderr)
        return 2
    resolve_seed_password(app_env=os.environ.get("APP_ENV", "local"))  # fail early in prod
    n = seed(dsn)
    print(f"seed: role_labels written; {n} users defined by seed config (tenants bank-a, bank-b)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
