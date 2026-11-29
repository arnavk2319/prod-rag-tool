"""Obs contract: dashboard and rules reference only exported metrics; docs list them all."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import yaml
from prometheus_client import REGISTRY

from rag_platform import metrics as _metrics  # noqa: F401  (registers the collectors)
from rag_platform.api.app import create_app

ROOT = Path(__file__).resolve().parents[2]
DASH = ROOT / "observability/grafana/dashboards/overview.json"
RULES = ROOT / "observability/prometheus/rules.yml"
DOC = ROOT / "docs/metrics.md"
APP_PREFIXES = ("rag_", "http_")


def _exported() -> set[str]:
    names: set[str] = set()
    for fam in REGISTRY.collect():
        names.add(fam.name)
        if fam.type == "counter":
            names.add(fam.name + "_total")
        if fam.type == "histogram":
            names |= {fam.name + s for s in ("_bucket", "_sum", "_count")}
    return names


def _referenced(expr: str) -> set[str]:
    expr = re.sub(r'"[^"]*"', '""', expr)  # drop label values
    toks = set(re.findall(r"[a-zA-Z_:][a-zA-Z0-9_:]*", expr))
    return {t for t in toks if t.startswith(APP_PREFIXES) and ":" not in t}


def _dashboard_exprs() -> list[str]:
    d = json.loads(DASH.read_text())
    return [t["expr"] for p in d["panels"] for t in p.get("targets", [])]


def _rule_exprs() -> list[str]:
    doc = yaml.safe_load(RULES.read_text())
    return [r["expr"] for g in doc["groups"] for r in g["rules"]]


def test_dashboard_and_rules_only_reference_exported_metrics() -> None:
    exported = _exported()
    used: set[str] = set()
    for e in _dashboard_exprs() + _rule_exprs():
        used |= _referenced(e)
    assert used, "no app metrics referenced"
    assert used <= exported, f"not exported: {sorted(used - exported)}"


def test_dashboard_covers_required_views() -> None:
    d = json.loads(DASH.read_text())
    titles = " ".join(p["title"].lower() for p in d["panels"])
    for needle in ("request rate", "outcome", "model", "fallback", "tokens", "cache"):
        assert needle in titles, needle


def test_rules_cover_required_alerts() -> None:
    doc = yaml.safe_load(RULES.read_text())
    alerts = {r["alert"] for g in doc["groups"] for r in g["rules"] if "alert" in r}
    assert {
        "RagLlmFallbackRateHigh",
        "RagLlmBreakerOpen",
        "RagHttpErrorRateHigh",
        "RagHttpLatencyP95High",
    } <= alerts


def test_recording_rules_used_by_alerts_are_defined() -> None:
    doc = yaml.safe_load(RULES.read_text())
    rules = [r for g in doc["groups"] for r in g["rules"]]
    recorded = {r["record"] for r in rules if "record" in r}
    for r in rules:
        for tok in re.findall(r"rag:[a-zA-Z0-9_:]+", r["expr"]):
            assert tok in recorded, tok


def test_every_exported_app_metric_is_documented() -> None:
    text = DOC.read_text()
    for fam in REGISTRY.collect():
        if fam.name.startswith(APP_PREFIXES):
            base = fam.name + ("_total" if fam.type == "counter" else "")
            assert f"`{base}`" in text, f"{base} missing from docs/metrics.md"


async def test_metrics_endpoint_exposes_contract_after_a_request() -> None:
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t")
    await client.get("/healthz")
    body = (await client.get("/metrics")).text
    used: set[str] = set()
    for e in _dashboard_exprs() + _rule_exprs():
        used |= _referenced(e)
    for name in used:
        base = re.sub(r"_(bucket|sum|count)$", "", name)
        assert f"# TYPE {base}" in body or f"# TYPE {base.removesuffix('_total')}" in body, name


def test_promtool_check_rules() -> None:
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("docker not available; promtool not run")
    info = subprocess.run([docker, "info"], capture_output=True, timeout=30)  # noqa: S603
    if info.returncode != 0:
        pytest.skip("docker daemon not running; promtool not run")
    cmd = [
        docker, "run", "--rm", "--pull", "never", "--entrypoint", "promtool",
        "-v", f"{RULES.parent}:/etc/prometheus:ro", "prom/prometheus:v3.5.0",
        "check", "rules", "/etc/prometheus/rules.yml",
    ]  # fmt: skip
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)  # noqa: S603
    if "Unable to find image" in r.stderr or "No such image" in r.stderr:
        pytest.skip("prom/prometheus:v3.5.0 not pulled; promtool not run")
    assert r.returncode == 0, r.stdout + r.stderr
