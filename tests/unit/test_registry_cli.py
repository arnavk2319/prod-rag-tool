"""T-028: rag-registry exit codes."""

from pathlib import Path

import pytest

from rag_platform.cli import registry as cli
from rag_platform.domain.errors import Conflict

pytest.importorskip("mlflow")


@pytest.fixture
def uri(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    u = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("MLFLOW_TRACKING_URI", u)
    return u


def test_exit_2_without_tracking_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    for argv in (["register"], ["promote", "a", "1"], ["sync", "a"]):
        assert cli.main(argv) == 2


def test_register_and_promote(uri: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["register"]) == 0
    out = capsys.readouterr().out
    assert "rag-answer: version " in out
    ver = out.split("rag-answer: version ")[1].split()[0]
    assert cli.main(["promote", "rag-answer", ver]) == 0
    assert cli.main(["register"]) == 0  # idempotent


def test_sync_without_dsn_is_2(uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    assert cli.main(["sync", "rag-answer"]) == 2


def test_sync_refused_is_1_and_ok_is_0(uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert cli.main(["register"]) == 0
    assert cli.main(["promote", "rag-answer", "1"]) == 0
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://x@invalid/x")

    async def refuse(*_: object) -> str | None:
        raise Conflict("prompt version has no passing gate run")

    monkeypatch.setattr(cli, "_sync", refuse)
    assert cli.main(["sync", "rag-answer"]) == 1

    async def ok(*_: object) -> str | None:
        return None

    monkeypatch.setattr(cli, "_sync", ok)
    assert cli.main(["sync", "rag-answer"]) == 0


def test_sync_unexpected_failure_is_2(uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    cli.main(["register"])
    cli.main(["promote", "rag-answer", "1"])
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://x@invalid/x")

    async def boom(*_: object) -> str | None:
        raise OSError("db")

    monkeypatch.setattr(cli, "_sync", boom)
    assert cli.main(["sync", "rag-answer"]) == 2
