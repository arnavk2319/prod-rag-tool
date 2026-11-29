"""T-012: retrieval SQL p95 < 150 ms on a sample corpus (skipped without TEST_DATABASE_URL).

Corpus: 3000 synthetic children (random 384d vectors), 2 tenants, HNSW index.
Run: uv run pytest -q -s tests/perf/test_retrieval_sql.py   (-s shows the hardware line).
"""

import os
import platform
import statistics
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from perf.slo import gate  # noqa: E402
from retrieval_helpers import EMB, TODAY, bulk_seed, migrated_dsn, service  # noqa: E402

pytestmark = pytest.mark.integration
RUNS, P95_MS = 60, gate()["retrieval_sql_p95_ms"]  # docs/slo.md


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from migrated_dsn(monkeypatch)


async def test_retrieval_sql_p95_under_slo(dsn: str) -> None:
    bulk_seed(dsn, tenants=[("t1", 2400), ("t2", 600)])
    svc, _ = service(dsn)
    src = svc._source  # noqa: SLF001  (time the SQL leg alone)
    labels = frozenset({"staff"})
    vec = await EMB.embed_query("alpha17 beta gamma")
    await src.fetch("alpha17 beta gamma", vec, tenant_id="t1", user_labels=labels, as_of=TODAY)
    times = []
    for i in range(RUNS):
        q = f"alpha{i * 13 % 2400 + 1} beta gamma"
        qv = await EMB.embed_query(q)
        t0 = time.perf_counter()
        got = await src.fetch(q, qv, tenant_id="t1", user_labels=labels, as_of=TODAY)
        times.append((time.perf_counter() - t0) * 1000)
        assert got.children
    times.sort()
    p50, p95 = statistics.median(times), times[int(0.95 * len(times)) - 1]
    print(
        f"\nretrieval SQL p50={p50:.1f} ms p95={p95:.1f} ms over {RUNS} runs "
        f"(includes connect + SET ROLE; {os.cpu_count()} cpus, {platform.machine()}, "
        f"{platform.system()} {platform.release()}, python {platform.python_version()}, "
        f"postgres docker pgvector 0.8.0-pg16)"
    )
    assert p95 < P95_MS
