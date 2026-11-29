"""The perf wipe guard: local databases named perf or test only (or an explicit opt-in)."""

import pytest
from perf.seed import target_dsn


def _set(monkeypatch: pytest.MonkeyPatch, url: str, confirm: str | None = None) -> None:
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("PERF_DATABASE_URL", url)
    if confirm:
        monkeypatch.setenv("PERF_CONFIRM_WIPE", confirm)
    else:
        monkeypatch.delenv("PERF_CONFIRM_WIPE", raising=False)


def test_accepts_local_perf_or_test_names(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, "postgresql://u:p@127.0.0.1:5432/perf_db")
    assert target_dsn().endswith("/perf_db")
    _set(monkeypatch, "postgresql+psycopg://u:p@localhost/ragtest")
    assert target_dsn().endswith("/ragtest")


def test_refuses_other_names_without_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, "postgresql://u:p@127.0.0.1:5432/ragapp")
    with pytest.raises(SystemExit):
        target_dsn()
    _set(monkeypatch, "postgresql://u:p@127.0.0.1:5432/ragapp", "1")
    assert target_dsn().endswith("/ragapp")


def test_refuses_remote_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, "postgresql://u:p@db.example.com/perf", "1")
    with pytest.raises(SystemExit):
        target_dsn()
