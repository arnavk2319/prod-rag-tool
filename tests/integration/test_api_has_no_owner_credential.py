"""ADR-0010: the owner credential reaches `dbadmin` only, as a file secret.

The guard test in test_rls_real_roles.py scans compose.yaml for DSNs; this test enforces the intent
it protects: no owner credential in the API (or worker, or mlflow) environment, image or source.
"""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE: dict[str, Any] = yaml.safe_load((ROOT / "compose.yaml").read_text())
SERVICES: dict[str, Any] = COMPOSE["services"]


def _env(name: str) -> dict[str, str]:
    return {k: str(v) for k, v in (SERVICES[name].get("environment") or {}).items()}


def test_only_dbadmin_mounts_the_owner_secret() -> None:
    holders = [n for n, svc in SERVICES.items() if "rag_owner_dsn" in (svc.get("secrets") or [])]
    assert holders == ["dbadmin"]
    assert _env("dbadmin")["DATABASE_ADMIN_URL_FILE"] == "/run/secrets/rag_owner_dsn"


def test_secret_is_a_gitignored_file_not_a_literal() -> None:
    spec = COMPOSE["secrets"]["rag_owner_dsn"]
    assert set(spec) == {"file"} and spec["file"].startswith("./.secrets/")
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    assert ".secrets/" in ignored


def test_no_service_environment_carries_an_owner_dsn_or_password() -> None:
    for name in SERVICES:
        for key, value in _env(name).items():
            assert key != "DATABASE_ADMIN_URL", f"{name} has DATABASE_ADMIN_URL"
            if key == "DATABASE_ADMIN_URL_FILE":
                assert name == "dbadmin", f"{name} points at the owner secret file"
                continue
            if name == "postgres":
                continue  # the database container itself creates the roles
            if name == "mlflow" and key == "MLFLOW_BACKEND_STORE_URI":
                continue  # a separate database ("mlflow"), not /ragapp
            assert "rag_owner" not in value, f"{name}.{key} carries the owner role"
            assert "RAG_OWNER_PASSWORD" not in key, f"{name} receives the owner password"


def test_owner_role_never_appears_with_the_app_database_in_compose() -> None:
    text = (ROOT / "compose.yaml").read_text()
    assert not re.search(r"rag_owner[^\s]*@[^\s]*/ragapp", text)


def test_api_and_worker_source_never_read_the_owner_url() -> None:
    for sub in ("api", "worker"):
        for f in (ROOT / "src" / "rag_platform" / sub).rglob("*.py"):
            if f.name == "privileged.py":
                continue  # dbadmin itself
            text = f.read_text()
            assert "DATABASE_ADMIN_URL" not in text, f"{f.relative_to(ROOT)} reads the owner URL"
            assert "RAG_OWNER_PASSWORD" not in text


def test_dbadmin_is_the_only_service_running_the_privileged_entrypoint() -> None:
    runs = [
        n for n, s in SERVICES.items() if "rag_platform.worker.privileged" in str(s.get("command"))
    ]
    assert runs == ["dbadmin"]
