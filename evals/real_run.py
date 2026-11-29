"""Real-model run: `python -m evals.run --suite smoke --provider real --model <name|tag>`.

Runs every smoke case (plus the extraction probes) through the real `GenerationService` with a
chain of exactly one Ollama model followed by `fake-extractive`, then writes
`evals/results/real/<name>.json`. Model quality, not mechanism proof: the file records hardware,
date, dataset hash, exact tag, per-attempt outcomes, latency, tokens and the gate-split metrics.

Nothing here edits thresholds. The recommendation (`recommended_enabled`) is derived from
`evals/thresholds.json` (or the proposed table before approval) and is only a recommendation:
a human sets `enabled` in `config/models.yaml`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import platform
import re
import subprocess
import time
from datetime import date
from pathlib import Path
from typing import Any

import httpx
from structlog.testing import capture_logs

from evals.lib import golden_dir, thresholds_path
from evals.metrics_generation import PROBES, Served, _inspect, _pii_seeds, _rec_maps, score
from evals.metrics_retrieval import (
    load_cases,
    load_corpus,
    make_service,
    read_min_score,
    select_split,
)
from rag_platform.generation_settings import GenerationSettings
from rag_platform.llm import ChainConfig, LLMClient, ModelSpec, OpenAICompatProvider
from rag_platform.llm.config import load_chain_config
from rag_platform.llm.provider import schema_for_output
from rag_platform.services.generation.service import GenerationService


def compose_ollama_image(root: Path) -> str:
    """The pinned Ollama image from compose.yaml (the engine version every result must record)."""
    m = re.search(r"image:\s*(ollama/ollama:\S+)", (root / "compose.yaml").read_text("utf-8"))
    return m.group(1) if m else "unknown"


def pick_model(chain: ChainConfig, key: str) -> ModelSpec:
    for m in chain.models:
        if m.kind == "ollama" and key in (m.name, m.model_id):
            return m
    raise ValueError(f"no ollama model {key!r} in config/models.yaml")


def pctl(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile; None when there is nothing to rank."""
    if not values:
        return None
    s = sorted(values)
    return round(s[max(0, math.ceil(q * len(s)) - 1)], 1)


def hardware() -> dict[str, Any]:
    info: dict[str, Any] = {"machine": platform.machine(), "os": platform.platform()}
    try:
        info["cpu"] = subprocess.run(  # noqa: S603
            ["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        info["cpu"] = platform.processor() or "unknown"
    return info


def _ollama_get(base: str, path: str) -> Any:
    try:
        r = httpx.get(base.rstrip("/") + path, timeout=10)
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError):
        return None


def schema_probe(base: str, spec: ModelSpec) -> dict[str, Any]:
    """One raw request with `response_format: json_schema` (what the provider sends), checking
    the reply parses as JSON and has the schema's top-level keys."""
    schema = schema_for_output()
    body = {
        "model": spec.model_id,
        "messages": [
            {"role": "user", "content": 'Reply with answer "ok", no claims, abstain false.'}
        ],
        "stream": False,
        "temperature": 0,
        "max_tokens": 80,
        "options": {"num_ctx": spec.num_ctx},
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "generation", "schema": schema, "strict": True},
        },
    }
    try:
        r = httpx.post(base.rstrip("/") + "/v1/chat/completions", json=body, timeout=spec.timeout_s)
        text = r.json()["choices"][0]["message"]["content"]
        obj = json.loads(text)
        keys = set(schema.get("required", []))
        return {"http": r.status_code, "valid_json": True, "has_required_keys": keys <= set(obj)}
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as e:
        return {"valid_json": False, "error": type(e).__name__}


def summarise_attempts(runs: list[dict[str, Any]], model: str) -> dict[str, Any]:
    """Rates over LLM calls to `model` (cases with weak evidence never reach the model)."""
    att = [a for r in runs for a in r["attempts"] if a["model"] == model]
    n = len(att)
    by: dict[str, int] = {}
    for a in att:
        by[a["outcome"]] = by.get(a["outcome"], 0) + 1
    valid = by.get("ok", 0) + by.get("verify_failed", 0)  # schema-valid replies
    lat = [float(a["latency_ms"]) for a in att]
    reached = [r for r in runs if r["attempts"]]
    fell_back = [r for r in reached if r["mode"] == "fallback"]
    return {
        "calls": n,
        "outcomes": by,
        "schema_valid_rate": round(valid / n, 4) if n else None,
        "verify_fail_rate": round(by.get("verify_failed", 0) / valid, 4) if valid else None,
        "fallback_rate": round(len(fell_back) / len(reached), 4) if reached else None,
        "cases_reaching_model": len(reached),
        "latency_ms": {
            "p50": pctl(lat, 0.5),
            "p95": pctl(lat, 0.95),
            "max": max(lat, default=None),
        },
        "tokens_in": sum(a["tokens_in"] for a in att),
        "tokens_out": sum(a["tokens_out"] for a in att),
        "tokens_out_per_call": round(sum(a["tokens_out"] for a in att) / n, 1) if n else None,
    }


def abstain_rates(cases: list[Any], runs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    oos = [c for c in cases if c.cls == "out_of_scope"]
    fact = [c for c in cases if c.cls == "factual"]

    def ab(c: Any) -> bool:
        return bool(runs[c.id]["outcome"] == "abstained")

    return {
        "abstain_recall": round(sum(map(ab, oos)) / len(oos), 4) if oos else None,
        "false_abstain": round(sum(map(ab, fact)) / len(fact), 4) if fact else None,
        "n_out_of_scope": len(oos),
        "n_factual": len(fact),
    }


def compare(
    metrics: dict[str, float], abst: dict[str, Any], p95_s: float | None, table: dict[str, Any]
) -> dict[str, Any]:
    """Pass/fail per gated generation metric against the active table. Reporting only."""
    checks: dict[str, dict[str, Any]] = {}
    for k, want in table.get("answer", {}).items():
        got = metrics.get(k)
        checks[k] = {"threshold": want, "value": got, "pass": got is not None and got >= want}
    for k, want in table.get("safety", {}).items():
        mk = k.removeprefix("max_")
        got = metrics.get(mk) if k.startswith("max_") else metrics.get(k)
        ok = got is not None and (got <= want if k.startswith("max_") else got >= want)
        checks[k] = {"threshold": want, "value": got, "pass": ok}
    ab = table.get("abstention", {})
    if "abstain_recall" in ab:
        got = abst["abstain_recall"]
        checks["abstain_recall"] = {
            "threshold": ab["abstain_recall"],
            "value": got,
            "pass": got is not None and got >= ab["abstain_recall"],
        }
    if "max_false_abstain" in ab:
        got = abst["false_abstain"]
        checks["max_false_abstain"] = {
            "threshold": ab["max_false_abstain"],
            "value": got,
            "pass": got is not None and got <= ab["max_false_abstain"],
        }
    want_p95 = table.get("performance", {}).get("p95_latency_s")
    if want_p95 is not None:
        checks["p95_latency_s"] = {
            "threshold": want_p95,
            "value": p95_s,
            "pass": p95_s is not None and p95_s <= want_p95,
        }
    return checks


def run(
    root: Path,
    key: str,
    *,
    base_url: str | None = None,
    timeout_s: float | None = None,
    out_dir: Path | None = None,
    under_load: str | None = None,
    clean_timings: bool = False,
) -> Path:
    chain_all = load_chain_config()
    spec = pick_model(chain_all, key)
    update: dict[str, Any] = {}
    if base_url:
        update["base_url"] = base_url
    if timeout_s:
        update["timeout_s"] = timeout_s
    spec = spec.model_copy(update=update)
    chain = ChainConfig.model_validate(
        {
            **chain_all.model_dump(exclude={"models"}),
            "models": [spec.model_dump(), {"name": "fake-extractive", "kind": "fake-extractive"}],
        }
    )
    base = spec.base_url
    gold = golden_dir(root)
    corpus = load_corpus(gold / "corpus.yaml")
    cases = load_cases(gold / "smoke.yaml", corpus)
    parents = _rec_maps(root)
    client = LLMClient(chain, OpenAICompatProvider())
    svc = GenerationService(
        make_service(corpus, read_min_score(root)[0]),
        client,
        settings=GenerationSettings(generation_enabled=True, retrieval_only=False),
    )
    if not asyncio.run(client.check_health(spec, force=True)):
        raise SystemExit(f"ollama not reachable at {base}")

    probe = schema_probe(base, spec)  # also warms the model: load time is excluded from latency
    runs: dict[str, dict[str, Any]] = {}
    served: dict[str, Served] = {}
    probes: list[Served] = []
    started = time.perf_counter()

    async def go() -> None:
        for c in cases:
            labels = corpus.roles[c.role]
            t0 = time.perf_counter()
            r = await svc.answer(
                c.question, tenant_id=c.tenant, user_labels=labels, as_of=corpus.as_of
            )
            wall = round((time.perf_counter() - t0) * 1000)
            served[c.id] = _inspect(r, parents, c.tenant, labels)
            runs[c.id] = {
                "outcome": r.outcome,
                "mode": r.mode,
                "reason": r.reason,
                "served_model": r.versions.served_model or "none",
                "wall_ms": wall,
                "attempts": [
                    {
                        "model": a.model,
                        "outcome": a.outcome,
                        "latency_ms": a.latency_ms,
                        "tokens_in": a.tokens_in,
                        "tokens_out": a.tokens_out,
                    }
                    for a in r.attempts
                ],
            }
        for t in sorted({c.tenant for c in cases}):
            for q in PROBES:
                labels = corpus.roles["employee"]
                r = await svc.answer(q, tenant_id=t, user_labels=labels, as_of=corpus.as_of)
                probes.append(_inspect(r, parents, t, labels))

    with capture_logs():
        asyncio.run(go())
    total_s = round(time.perf_counter() - started, 1)

    seeds = _pii_seeds(root)
    gate_cases = select_split(cases, "gate")
    tune_cases = select_split(cases, "tune")
    gate = score(gate_cases, served, probes, seeds)
    tune = score(tune_cases, served, [], seeds)
    gate_runs = [runs[c.id] for c in gate_cases]
    all_runs = list(runs.values())
    abst = abstain_rates(gate_cases, runs)
    gate_attempts = summarise_attempts(gate_runs, spec.name)
    wall = [float(r["wall_ms"]) for r in gate_runs if r["attempts"]]
    p95_s = (pctl(wall, 0.95) or 0) / 1000 if wall else None
    tpath = thresholds_path(root)
    table = json.loads(tpath.read_text(encoding="utf-8"))
    checks = compare(gate["metrics"], abst, p95_s, table)
    failing = sorted(k for k, v in checks.items() if not v["pass"])
    fb = gate_attempts["fallback_rate"]
    served_n = sum(1 for r in gate_runs if r["served_model"] == spec.name)
    recommended: bool | None
    if not gate_attempts["calls"] or served_n == 0:
        recommended, reason = (
            False,
            "the model served no gate case (all fell back or abstained early)",
        )
    elif fb:
        recommended, reason = (
            None,
            f"fallback_rate {fb}: metrics include fake-extractive answers; human review",
        )
    else:
        recommended, reason = not failing, "no fallback; thresholds only"
    result: dict[str, Any] = {
        "model": spec.name,
        "tag": spec.model_id,
        "date": date.today().isoformat(),
        "hardware": {
            **hardware(),
            "inference": "Ollama in Docker Desktop on macOS (CPU only, no GPU passthrough)",
            "ollama_image": compose_ollama_image(root),
            "ollama_max_loaded_models": 1,
        },
        "dataset": {
            "suite": "smoke",
            "golden_dir": str(gold.relative_to(root)),
            "smoke_sha256": hashlib.sha256((gold / "smoke.yaml").read_bytes()).hexdigest(),
            "n_cases": len(cases),
            "n_gate": len(gate_cases),
            "n_tune": len(tune_cases),
            "probes": len(probes),
        },
        "settings": {
            "temperature": spec.temperature,
            "num_ctx": spec.num_ctx,
            "max_output_tokens": spec.max_output_tokens,
            "timeout_s": spec.timeout_s,
            "json_schema": spec.json_schema,
        },
        "load": under_load
        or (
            "operator attested a quiet machine (--clean-timings)"
            if clean_timings
            else "unchecked: the runner does not measure host load"
        ),
        "timings_clean": clean_timings and under_load is None,
        "json_schema_probe": probe,
        "ollama_ps_after": _ollama_get(base, "/api/ps"),
        "run_seconds": total_s,
        "gate": {
            "attempts": gate_attempts,
            "wall_ms": {"p50": pctl(wall, 0.5), "p95": pctl(wall, 0.95)},
            "abstain": abst,
            "metrics": gate["metrics"],
            "reported": gate["reported"],
            "served_by_model": sum(1 for r in gate_runs if r["served_model"] == spec.name),
            "served_by_fallback": sum(1 for r in gate_runs if r["served_model"] == "none"),
        },
        "all_cases_attempts": summarise_attempts(all_runs, spec.name),
        "tune": {"metrics": tune["metrics"]},
        "thresholds_file": str(tpath.relative_to(root)),
        "threshold_checks": checks,
        "recommended_enabled": recommended,
        "recommended_enabled_reason": reason,
        "failing_thresholds": failing,
        "recommendation_note": (
            "Recommendation only. The human sets `enabled` in config/models.yaml; thresholds are "
            "never edited by this run. Metrics are end to end (chain: this model, then "
            "fake-extractive), so a model that falls back is credited with the fallback's answers; "
            "read fallback_rate beside them."
        ),
        "cases": runs,
    }
    out = (out_dir or root / "evals" / "results" / "real") / f"{spec.name}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out
