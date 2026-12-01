import json
from pathlib import Path

import pytest

from rag_platform.llm.config import load_chain_config

_CFG = {
    "models": [
        {"name": "a", "kind": "ollama", "model_id": "m", "base_url": "http://localhost:11434"},
        {"name": "fake", "kind": "fake-extractive", "base_url": "http://keep"},
    ]
}


def _file(tmp_path: Path) -> Path:
    p = tmp_path / "models.yaml"
    p.write_text(json.dumps(_CFG))
    return p


def test_env_overrides_ollama_only(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434/v1")
    c = load_chain_config(_file(tmp_path))
    assert c.models[0].base_url == "http://ollama:11434"
    assert c.models[1].base_url == "http://keep"


def test_unset_keeps_file_value(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    assert load_chain_config(_file(tmp_path)).models[0].base_url == "http://localhost:11434"


def test_blank_env_keeps_file_value(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "  ")
    assert load_chain_config(_file(tmp_path)).models[0].base_url == "http://localhost:11434"
