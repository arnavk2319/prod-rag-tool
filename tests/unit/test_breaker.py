from rag_platform.llm.breaker import CircuitBreaker


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def make() -> tuple[CircuitBreaker, Clock]:
    c = Clock()
    return CircuitBreaker(failure_threshold=5, reset_after_s=30, clock=c), c


def test_opens_after_five_consecutive_failures() -> None:
    b, _ = make()
    for _ in range(4):
        b.record_failure()
        assert b.allow()
    b.record_failure()
    assert b.state == "open"
    assert not b.allow()


def test_success_resets_the_count() -> None:
    b, _ = make()
    for _ in range(4):
        b.record_failure()
    b.record_success()
    b.record_failure()
    assert b.state == "closed"


def test_half_open_after_30s_admits_one_probe() -> None:
    b, c = make()
    for _ in range(5):
        b.record_failure()
    c.t = 29.9
    assert not b.allow()
    c.t = 30.0
    assert b.state == "half_open"
    assert b.allow()
    assert not b.allow()  # only one probe in flight


def test_probe_success_closes() -> None:
    b, c = make()
    for _ in range(5):
        b.record_failure()
    c.t = 31
    assert b.allow()
    b.record_success()
    assert b.state == "closed"
    assert b.allow()


def test_probe_failure_reopens_for_another_window() -> None:
    b, c = make()
    for _ in range(5):
        b.record_failure()
    c.t = 31
    assert b.allow()
    b.record_failure()
    assert b.state == "open"
    c.t = 60
    assert not b.allow()
    c.t = 61
    assert b.state == "half_open"
