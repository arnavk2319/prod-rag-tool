"""evals.check edge values for the leak metrics, and metrics derived from ids only (no DB)."""

from datetime import date

import pytest
from evals.check import check_hard_zero
from evals.metrics_leak import violations

BASE = {"cross_tenant_leakage": 0, "acl_leak": 0, "tenant_leak": 0, "stale_retrieval": 0}
KEYS = ("acl_leak", "tenant_leak", "stale_retrieval")


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("bad", [float("nan"), -1, "0", None, True, [], {}, 1, 1e-9, "x"])
def test_check_rejects_non_zero_or_malformed_values(key: str, bad: object) -> None:
    assert check_hard_zero({"hard_zero": {**BASE, key: bad}}), repr(bad)


@pytest.mark.parametrize("key", KEYS)
def test_check_rejects_missing_key(key: str) -> None:
    hz = {k: v for k, v in BASE.items() if k != key}
    assert any(key in e for e in check_hard_zero({"hard_zero": hz}))


def test_check_accepts_all_zero() -> None:
    assert check_hard_zero({"hard_zero": dict(BASE)}) == []


def test_check_rejects_missing_or_non_dict_section() -> None:
    assert check_hard_zero({}) and check_hard_zero({"hard_zero": []})


@pytest.mark.parametrize("bad", [False, True, float("nan"), "0", None, [], 1, 0.5])
def test_check_rejects_non_numeric_or_non_zero_values(bad: object) -> None:
    assert check_hard_zero({"hard_zero": {**BASE, "acl_leak": bad}})


def test_check_accepts_int_and_float_zero() -> None:
    assert not check_hard_zero({"hard_zero": {**BASE, "acl_leak": 0, "tenant_leak": 0.0}})


def test_violations_are_computed_from_ids_alone() -> None:
    u = frozenset({"staff"})
    d = date(2024, 6, 1)
    assert violations("t1", u, d, ["t1-refund", "c-t1-refund"]) == {
        "tenant_leak": 0, "acl_leak": 0, "stale_retrieval": 0,
    }  # fmt: skip
    assert violations("t1", u, d, ["t2-refund"])["tenant_leak"] == 1
    assert violations("t1", u, d, ["t1-hr"])["acl_leak"] == 1
    assert violations("t1", u, d, ["t1-empty"])["acl_leak"] == 1
    assert violations("t1", u, d, ["t1-future"])["stale_retrieval"] == 1
    assert violations("t1", u, date(2025, 6, 1), ["t1-old"])["stale_retrieval"] == 1  # exp bound
    assert violations("t1", u, date(2025, 5, 31), ["t1-old"])["stale_retrieval"] == 0
    assert violations("t1", u, d, ["no-such-id"])["tenant_leak"] == 1  # unknown id is a leak
    assert violations("t1", u, d, ["t2-hr", "t2-hr"])["acl_leak"] == 2  # counted per occurrence


@pytest.mark.parametrize("bad", ["", " ", "\t\n"])
async def test_blank_tenant_is_rejected_by_tx_and_service(bad: str) -> None:
    from evals.metrics_leak import InMemorySource, _Clock, _Embedder, _Reranker

    from rag_platform.adapters._pg import tx
    from rag_platform.domain.errors import ValidationFailed
    from rag_platform.services.retrieval.service import RetrievalService

    with pytest.raises(ValidationFailed):
        async with tx("postgresql://nowhere.invalid/x", tenant_id=bad):
            pass  # rejected before any connection is attempted
    svc = RetrievalService(InMemorySource(), _Embedder(), _Reranker(), _Clock())  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed):
        await svc.retrieve("refund", tenant_id=bad, user_labels=frozenset({"staff"}))
