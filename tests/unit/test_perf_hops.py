"""perf.hops: aggregation, the ADR-0011 gate, and restoring what the instrumentation patched."""

import asyncio
import math
from typing import Any

import psycopg

from perf import hops


def rec(e2e: float, **sums: float) -> dict[str, Any]:
    return {
        "e2e_ms": e2e,
        "sum": dict(sums),
        "calls": {k: [v] for k, v in sums.items()},
        "n_conn": 1,
    }


def test_summ_percentiles_and_empty() -> None:
    s = hops.summ([float(i) for i in range(1, 101)])
    assert (s["n"], s["p50"], s["p95"], s["max"]) == (100, 50.5, 95, 100)
    assert math.isnan(hops.summ([])["p50"])


def test_gate_met_by_share() -> None:
    g = hops.gate([rec(100.0, connect=20, set_role=5, set_tenant=5) for _ in range(20)])
    assert g["share_of_p50"] == 0.3
    assert g["met_share"] and g["met"]


def test_gate_not_met_when_setup_small_and_flat() -> None:
    recs = [rec(100.0 + i, connect=2.0, set_role=0.5, set_tenant=0.5) for i in range(40)]
    g = hops.gate(recs)
    assert g["share_of_p50"] < 0.05
    assert not g["met_share"]
    assert g["explained_tail"] < 0.1
    assert not g["met_explained"] and not g["met"]


def test_gate_met_by_tail_explanation() -> None:
    fast = [rec(50.0, connect=1.0) for _ in range(38)]
    slow = [rec(150.0, connect=101.0) for _ in range(2)]
    g = hops.gate(fast + slow)
    assert g["share_of_p50"] < 0.3
    assert g["explained_tail"] >= 0.5 and g["met_explained"] and g["met"]


def test_gate_empty() -> None:
    assert hops.gate([])["met"] is False


def test_hop_table_per_call_and_request() -> None:
    t = hops.hop_table([rec(10.0, connect=3.0, cache_get=1.0), rec(20.0, connect=5.0)])
    assert t["connect"]["calls_per_request"] == 1
    assert t["cache_get"]["per_request"]["max"] == 1.0
    assert t["unaccounted"]["max"] == 15.0


class Box:
    async def f(self) -> int:
        return 1

    async def g(self) -> int:
        return 2


def test_instrumentation_restores_originals() -> None:
    raw_connect = psycopg.AsyncConnection.__dict__["connect"]
    raw_f = Box.__dict__["f"]
    with hops.instrumented({"f": (Box, "f")}):
        assert psycopg.AsyncConnection.__dict__["connect"] is not raw_connect
        assert Box.__dict__["f"] is not raw_f
        r = hops.new_record()
        token = hops.CURRENT.set(r)
        try:
            assert asyncio.run(Box().f()) == 1  # wrapper still returns the real result
        finally:
            hops.CURRENT.reset(token)
        assert len(r["calls"]["f"]) == 1
    assert psycopg.AsyncConnection.__dict__["connect"] is raw_connect
    assert Box.__dict__["f"] is raw_f


def test_instrumentation_restores_after_error() -> None:
    raw_connect = psycopg.AsyncConnection.__dict__["connect"]
    try:
        with hops.instrumented({"g": (Box, "g")}):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert psycopg.AsyncConnection.__dict__["connect"] is raw_connect
    assert Box.__dict__["g"] is Box.g


def test_no_record_means_no_timing() -> None:
    with hops.instrumented({"f": (Box, "f")}):
        assert hops.CURRENT.get() is None
        assert asyncio.run(Box().f()) == 1


def test_classify_setup_statements() -> None:
    from psycopg import sql

    assert hops._classify(sql.SQL("SET ROLE {}").format(sql.Identifier("rag_app"))) == "set_role"
    assert hops._classify("SELECT set_config('app.tenant_id', %s, true)") == "set_tenant"
    assert hops._classify("SELECT 1") == "query"
