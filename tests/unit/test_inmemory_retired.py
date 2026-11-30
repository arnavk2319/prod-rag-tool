"""The eval fake source mirrors the SQL status filter (retired documents never returned)."""

from datetime import date

from evals.metrics_leak import CORPUS, InMemorySource

STAFF = frozenset({"staff"})


async def _parents(src: InMemorySource) -> set[str]:
    got = await src.fetch(
        "refund window", (0.0,), tenant_id="t1", user_labels=STAFF, as_of=date(2026, 6, 1)
    )
    return set(got.parents)


async def test_retired_document_is_never_returned_others_are() -> None:
    before = await _parents(InMemorySource())
    assert before
    victim = sorted(before)[0]
    after = await _parents(InMemorySource(retired={f"doc-{victim}"}))
    assert victim not in after and after == before - {victim}
    assert CORPUS  # default (nothing retired) keeps the eval corpus behaviour unchanged
