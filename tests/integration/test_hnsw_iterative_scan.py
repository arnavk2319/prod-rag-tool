"""T-012: a restrictive filter (1% of rows) still returns >= 5 rows with iterative scan.

Skipped unless TEST_DATABASE_URL points at a throwaway Postgres with pgvector >= 0.8.
"""

import random
from collections.abc import Iterator

import psycopg
import pytest
from retrieval_helpers import TODAY, bulk_seed, force_hnsw_path, migrated_dsn, service

from rag_platform.adapters.sql_index_writer import vector_literal

pytestmark = pytest.mark.integration
ROWS, ONE_PCT = 4000, 40
SQL = (
    "SELECT chunk_id FROM chunks WHERE index_version = 'v1' AND tenant_id = 'small' "
    "ORDER BY embedding <=> %s::vector LIMIT 30"
)


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from migrated_dsn(monkeypatch)


def _query_vec() -> str:
    rng = random.Random(99)  # noqa: S311
    return vector_literal([rng.gauss(0, 1) for _ in range(384)])


def test_iterative_scan_lifts_a_one_percent_filter_to_at_least_five(dsn: str) -> None:
    bulk_seed(dsn, tenants=[("big", ROWS - ONE_PCT), ("small", ONE_PCT)])
    force_hnsw_path(dsn)
    with psycopg.connect(dsn) as c:
        c.execute("SET enable_seqscan = off")
        c.execute("SET hnsw.iterative_scan = off")
        off = c.execute(SQL, (_query_vec(),)).fetchall()
        c.execute("SET hnsw.iterative_scan = relaxed_order")
        on = c.execute(SQL, (_query_vec(),)).fetchall()
    assert len(off) < 5, "premise: without iterative scan the filter starves the result"
    assert len(on) >= 5


async def test_service_returns_at_least_five_children_under_one_percent_filter(dsn: str) -> None:
    bulk_seed(dsn, tenants=[("big", ROWS - ONE_PCT), ("small", ONE_PCT)])
    force_hnsw_path(dsn)
    svc, _ = service(dsn, rerank_top_n=20, parent_top_n=20, token_budget=100_000)
    r = await svc.retrieve(
        "alpha1 beta gamma", tenant_id="small", user_labels=frozenset({"staff"}), as_of=TODAY
    )
    assert len(r.candidate_ids) >= 5
    assert all(i.startswith("c") for i in r.candidate_ids)
