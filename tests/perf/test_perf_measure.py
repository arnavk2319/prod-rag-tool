import asyncio

from perf.measure import HIT_ITERATIONS, host_load, load_warning, percentile, sample


def test_percentile_nearest_rank() -> None:
    xs = [float(i) for i in range(1, 101)]
    assert percentile(xs, 0.5) == 50.0
    assert percentile(xs, 0.95) == 95.0
    assert percentile([], 0.5) != percentile([], 0.5)  # nan


def test_perf_sample_discards_warmup_with_fake_clock() -> None:
    now = [0.0]
    calls = [0]

    async def fn() -> None:
        calls[0] += 1
        # warmup calls are slow (1 s); measured calls take 10 ms
        now[0] += 1.0 if calls[0] <= 5 else 0.01

    def clock() -> float:
        return now[0]

    out = asyncio.run(sample(fn, clock, warmup=5, n=HIT_ITERATIONS))
    assert calls[0] == 5 + HIT_ITERATIONS
    assert len(out) == HIT_ITERATIONS >= 200
    assert all(abs(x - 10.0) < 1e-6 for x in out)
    assert abs(percentile(out, 0.95) - 10.0) < 1e-6


def test_perf_load_warning() -> None:
    assert load_warning({"cpus": 8, "load1": 1.0, "load_per_cpu": 0.12}) is None
    assert load_warning({"cpus": 8, "load1": None, "load_per_cpu": None}) is None
    w = load_warning({"cpus": 8, "load1": 12.0, "load_per_cpu": 1.5})
    assert w is not None and w.startswith("WARNING")
    assert host_load()["cpus"] >= 1
