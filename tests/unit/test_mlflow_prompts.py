"""T-028: prompt registration against a real sqlite MLflow store (pins the mlflow 3.18 API)."""

from pathlib import Path

import pytest

pytest.importorskip("mlflow")

from rag_platform.adapters import mlflow_prompts as mp  # noqa: E402


@pytest.fixture
def uri(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'mlflow.db'}"


@pytest.fixture
def prompts(tmp_path: Path) -> Path:
    d = tmp_path / "prompts"
    d.mkdir()
    (d / "alpha.md").write_text("---\nname: alpha\nversion: 1\n---\nhello {{x}}\n")
    (d / "beta.md").write_text("---\nname: beta\nversion: 1\n---\nworld\n")
    return d


def test_register_is_idempotent_and_edit_makes_new_version(uri: str, prompts: Path) -> None:
    first = mp.register_prompts(uri, prompts)
    assert set(first) == {"alpha", "beta"}
    assert mp.register_prompts(uri, prompts) == first
    (prompts / "alpha.md").write_text("---\nname: alpha\nversion: 2\n---\nchanged\n")
    third = mp.register_prompts(uri, prompts)
    assert int(third["alpha"]) == int(first["alpha"]) + 1
    assert third["beta"] == first["beta"]
    assert mp.register_prompts(uri, prompts) == third


def test_promote_and_read_champion(uri: str, prompts: Path) -> None:
    v = mp.register_prompts(uri, prompts)
    mp.promote_champion(uri, "alpha", v["alpha"])
    assert mp.champion_version(uri, "alpha") == v["alpha"]
    assert mp.champion_version(uri, "beta") is None


def test_champion_none_for_unknown_prompt(uri: str) -> None:
    assert mp.champion_version(uri, "ghost") is None
