"""Only the llm package calls a model; ids and timeouts live in config/models.yaml."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "rag_platform"


def outside_llm() -> list[Path]:
    return [p for p in SRC.rglob("*.py") if "llm" not in p.relative_to(SRC).parts[:1]]


def test_httpx_only_inside_llm_package() -> None:
    bad = [
        p.name
        for p in outside_llm()
        if re.search(r"^\s*(import|from)\s+httpx", p.read_text(), re.M)
    ]
    assert bad == []


def test_no_model_sdk_imports_or_locked() -> None:
    for p in SRC.rglob("*.py"):
        assert not re.search(r"^\s*(import|from)\s+(openai|anthropic)\b", p.read_text(), re.M)
    lock = (ROOT / "uv.lock").read_text()
    assert not re.search(r'^name = "(openai|anthropic)"', lock, re.M)


def test_model_ids_and_timeouts_not_at_call_sites() -> None:
    cfg = json.loads((ROOT / "config" / "models.yaml").read_text())
    ids = [m["model_id"] for m in cfg["models"] if m.get("model_id")]
    for p in SRC.rglob("*.py"):
        text = p.read_text()
        for mid in ids:
            assert mid not in text, f"{p.name} hardcodes {mid}"
    # inside llm/, timeouts and ids come from ModelSpec, not literals
    for p in (SRC / "llm").glob("*.py"):
        if p.name != "config.py":
            assert not re.search(r"timeout\s*=\s*\d", p.read_text()), p.name
