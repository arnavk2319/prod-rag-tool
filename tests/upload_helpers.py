"""Shared wiring for the upload API tests: real Postgres stores, fake queue, signed tokens."""

import base64
from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient

from rag_platform.adapters.fake_job_queue import FakeJobQueue
from rag_platform.adapters.sql_document_repository import SqlDocumentRepository
from rag_platform.adapters.sql_ingest_jobs import SqlJobStore
from rag_platform.adapters.sql_object_store import PostgresObjectStore
from rag_platform.adapters.sql_policy_repository import SqlPolicyRepository
from rag_platform.api.app import create_app
from rag_platform.api.routes.documents import IngestDeps, get_ingest_deps
from rag_platform.api.security import get_user_store
from rag_platform.auth.seed import seed
from rag_platform.settings import get_settings

TEXT = b"Refunds are processed within ten business days of the request."


def body(
    data: bytes = TEXT,
    *,
    filename: str = "policy.txt",
    content_type: str = "text/plain",
    labels: list[str] | None = None,
    title: str = "Policy",
) -> dict[str, object]:
    return {
        "title": title,
        "filename": filename,
        "content_type": content_type,
        "content_base64": base64.b64encode(data).decode(),
        "acl_labels": ["internal"] if labels is None else labels,
    }


class Env:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.queue = FakeJobQueue()
        self.app = create_app()
        self.app.dependency_overrides[get_ingest_deps] = lambda: IngestDeps(
            store=PostgresObjectStore(dsn),
            jobs=SqlJobStore(dsn),
            queue=self.queue,
            docs=SqlDocumentRepository(dsn),
            policies=SqlPolicyRepository(dsn),
        )
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def sql(self, q: str, *args: object) -> list[tuple[object, ...]]:
        with psycopg.connect(self.dsn) as c:  # superuser: plants fixtures past RLS
            cur = c.execute(q, args)  # type: ignore[call-overload]
            return cur.fetchall() if cur.description else []

    def count(self, table: str) -> int:
        return int(self.sql(f"SELECT count(*) FROM {table}")[0][0])  # type: ignore[call-overload,arg-type]  # noqa: S608


def make_env(dsn: str) -> Iterator[Env]:
    get_settings.cache_clear()
    get_user_store.cache_clear()
    seed(dsn)
    yield Env(dsn)
    get_settings.cache_clear()


def require_pg() -> None:
    pytest.importorskip("psycopg")
