"""docs/slo.md carries the perf thresholds the perf tests and perf/run.py read (no DB needed)."""

from perf.slo import KEYS, gate, thresholds


def test_slo_thresholds_present_and_sane() -> None:
    t = thresholds()
    assert set(KEYS) <= set(t)
    assert t["hit_p95_ms"] < t["retrieval_sql_p95_ms"] < t["miss_p95_ms"]
    assert all(v > 0 for v in t.values())


def test_measured_table_states_results() -> None:
    from perf.slo import SLO_PATH  # noqa: PLC0415

    text = SLO_PATH.read_text(encoding="utf-8")
    block = text.split("<!-- perf-results:start -->")[1].split("<!-- perf-results:end -->")[0]
    assert "PASS" in block or "FAIL" in block  # a measured table exists
    assert "pending: T-022 measurements" in block  # real-model rows are never filled with guesses


def test_gate_scales_targets_by_margin(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("PERF_TEST_MARGIN", "2")
    assert gate()["hit_p95_ms"] == 2 * thresholds()["hit_p95_ms"]
