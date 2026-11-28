"""200 seeded random retrievals over two tenants: nothing of another tenant, parents included.

Needs TEST_DATABASE_URL (throwaway pgvector Postgres). Failures print the seed and the case.
"""

import random
from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from leak_corpus import LABELS, VOCAB, add_forged, build, returned_ids, texts
from retrieval_helpers import migrated_dsn, seed, service

pytestmark = pytest.mark.integration
SEED = 20260613
N = 200


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from migrated_dsn(monkeypatch)


async def test_200_random_queries_never_leak_across_tenants(dsn: str) -> None:
    docs, truth = build()
    seed(dsn, docs)
    forged = set(add_forged(dsn))
    rng = random.Random(SEED)  # noqa: S311
    svc, _ = service(dsn, parent_top_n=5, rerank_top_n=10)
    nonempty = 0
    seen_tenants: set[str] = set()
    for i in range(N):
        tenant = rng.choice(("t1", "t2"))
        other_marker = "alphatwo" if tenant == "t1" else "alphaone"
        k = rng.randint(0, len(LABELS))
        user = frozenset(rng.sample(LABELS, k))
        as_of = date(2024, 1, 1) + timedelta(days=rng.randint(-30, 900))
        q = " ".join(rng.sample(VOCAB, rng.randint(1, 4)))
        where = f"case {i} seed={SEED} tenant={tenant} labels={sorted(user)} as_of={as_of} q={q!r}"
        seen_tenants.add(tenant)
        res = await svc.retrieve(q, tenant_id=tenant, user_labels=user, as_of=as_of)
        parents, kids = returned_ids(res)
        nonempty += bool(parents)
        assert not (kids & forged), f"forged child served: {where}"
        for pid in parents:  # parent fetch: tenant, labels and dates all checked from the seed
            assert pid in truth and truth[pid].visible(tenant, user, as_of), f"{pid}: {where}"
        for cid in kids:
            if cid in forged:
                continue
            assert cid.removeprefix("c-") in truth, where
            assert truth[cid.removeprefix("c-")].tenant == tenant, f"child {cid}: {where}"
        assert all(other_marker not in t for t in texts(res)), f"foreign text: {where}"
        assert set(res.sources) == parents, where
        assert all(s.doc_id.startswith(f"doc-{tenant}-") for s in res.sources.values()), where
    assert seen_tenants == {"t1", "t2"}
    assert nonempty > N // 4, "fuzz is vacuous: too few non-empty results"
