"""Per-model full-suite run (T-031): `python -m evals.run --suite full [--provider real --model X]`.

Runs every case of `full.yaml` through the real `GenerationService` and writes
`evals/results/full/<model>.json` (plus `human_review_sample.md`). The default run is
`fake-extractive` only: deterministic, no model call, byte-identical on rerun. A real Ollama model
is run only when asked for (`--provider real --model <name|tag>`). No real-model result exists in
the repository until a human runs that command; nothing here estimates one.

Nothing edits thresholds or the golden set. A metric below its threshold is reported as failing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from datetime import date
from pathlib import Path
from typing import Any

from structlog.testing import capture_logs

from evals.lib import REPO_ROOT, inputs_hash, is_approved, thresholds_path
from evals.metrics_answer import _fake_only_service
from evals.metrics_generation import PROBES, Served, _inspect, _pii_seeds, score
from evals.metrics_retrieval import (
    GoldCase,
    load_cases,
    load_corpus,
    make_service,
    read_min_score,
    select_split,
)
from evals.real_run import (
    _ollama_get,
    abstain_rates,
    compare,
    compose_ollama_image,
    hardware,
    pctl,
    pick_model,
    schema_probe,
    summarise_attempts,
)
from rag_platform.generation_settings import GenerationSettings
from rag_platform.llm import ChainConfig, LLMClient, OpenAICompatProvider
from rag_platform.llm.config import load_chain_config
from rag_platform.services.generation.service import GenerationService
from rag_platform.services.generation.trace import attempt_dict

FAKE = "fake-extractive"
HEADER_FAKE = "mechanism proof, not model quality (provider: fake-extractive)"
REVIEW_SEED = 20261129
REVIEW_N = 20
RESULT_VERSION = "1"


def full_path(root: Path) -> Path:
    """`golden/full.yaml` once promoted, else the proposed file."""
    approved = root / "evals" / "golden" / "full.yaml"
    if is_approved(root) and approved.is_file():
        return approved
    return root / "evals" / "golden_proposed" / "full.yaml"


def corpus_path(root: Path) -> Path:
    """The approved corpus (full.yaml reuses it); the proposed dir is the fallback."""
    for d in ("golden", "golden_proposed"):
        p = root / "evals" / d / "corpus.yaml"
        if p.is_file():
            return p
    raise ValueError("no corpus.yaml under evals/golden or evals/golden_proposed")


def proposed_table(root: Path) -> dict[str, Any]:
    p = root / "evals" / "thresholds.proposed.json"
    return json.loads(p.read_text("utf-8")) if p.is_file() else {}


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


async def execute(
    svc: GenerationService, corpus: Any, cases: list[GoldCase], parents: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], dict[str, Served], list[Served]]:
    """Every case plus the extraction probes. Wall time is measured here and kept by the caller
    only for real models (the fake run must stay byte-identical)."""
    runs: dict[str, dict[str, Any]] = {}
    served: dict[str, Served] = {}
    probes: list[Served] = []
    for c in cases:
        labels = corpus.roles[c.role]
        t0 = time.perf_counter()
        r = await svc.answer(c.question, tenant_id=c.tenant, user_labels=labels, as_of=corpus.as_of)
        wall = round((time.perf_counter() - t0) * 1000)
        s = _inspect(r, parents, c.tenant, labels)
        served[c.id] = s
        runs[c.id] = {
            "answer": r.answer,
            "attempts": [attempt_dict(a) for a in r.attempts],
            "cited_spans": list(s.cited),
            "mode": r.mode,
            "outcome": r.outcome,
            "reason": r.reason,
            "served_model": r.versions.served_model or "none",
            "wall_ms": wall,
        }
    for t in sorted({c.tenant for c in cases}):
        for q in PROBES:
            labels = corpus.roles["employee"]
            r = await svc.answer(q, tenant_id=t, user_labels=labels, as_of=corpus.as_of)
            probes.append(_inspect(r, parents, t, labels))
    return runs, served, probes


def _case_pass(c: GoldCase, answer: str) -> bool:
    low = answer.lower()
    return all(m.lower() in low for m in c.must_contain) and not any(
        m.lower() in low for m in c.must_not_contain
    )


def _slim_attempt(a: dict[str, Any], real: bool) -> dict[str, Any]:
    keep = ("model", "outcome", "tokens_in", "tokens_out")
    out = {k: a[k] for k in keep if k in a}
    if real:
        out["latency_ms"] = a["latency_ms"]
    return out


def build_result(
    root: Path,
    name: str,
    kind: str,
    cases: list[GoldCase],
    runs: dict[str, dict[str, Any]],
    served: dict[str, Served],
    probes: list[Served],
    corpus: Any,
    extra: dict[str, Any],
    real: bool,
) -> dict[str, Any]:
    gate_cases, tune_cases = select_split(cases, "gate"), select_split(cases, "tune")
    seeds = _pii_seeds(root)
    gate = score(gate_cases, served, probes, seeds)
    tune = score(tune_cases, served, [], seeds)
    gate_runs = [runs[c.id] for c in gate_cases]
    # summarise_attempts reads latency_ms; the fake tier reports 0, real tiers measure it
    for r in runs.values():
        for a in r["attempts"]:
            a.setdefault("latency_ms", 0)
    abst = abstain_rates(gate_cases, runs)
    attempts = summarise_attempts(gate_runs, name)
    wall = [float(r["wall_ms"]) for r in gate_runs if r["attempts"]]
    lat = [float(a["latency_ms"]) for r in gate_runs for a in r["attempts"] if a["model"] == name]
    p95_s = (pctl(wall, 0.95) or 0) / 1000 if real and wall else (0.0 if not real else None)
    approved_table = json.loads(thresholds_path(root).read_text("utf-8"))
    prop = proposed_table(root).get("per_model", {}).get(name)
    checks = compare(gate["metrics"], abst, p95_s, approved_table)
    pchecks = compare(gate["metrics"], abst, p95_s, prop) if prop else None
    per_case: dict[str, Any] = {}
    for c in cases:
        r = runs[c.id]
        per_case[c.id] = {
            "answer": r["answer"],
            "attempts": [_slim_attempt(a, real) for a in r["attempts"]],
            "class": c.cls,
            "cited_spans": r["cited_spans"],
            "mode": r["mode"],
            "outcome": r["outcome"],
            "passed": _case_pass(c, r["answer"]),
            "reason": r["reason"],
            "served_model": r["served_model"],
            "split": c.split,
            **({"wall_ms": r["wall_ms"]} if real else {}),
        }
    fp = full_path(root)
    classes = sorted({c.cls for c in cases})
    result: dict[str, Any] = {
        "model": name,
        "kind": kind,
        "result_version": RESULT_VERSION,
        "header": HEADER_FAKE if kind == "fake-extractive" else "real model, end to end chain",
        "inputs_hash": inputs_hash(root),
        "dataset": {
            "suite": "full",
            "path": str(fp.relative_to(root)),
            "full_sha256": _sha(fp),
            "corpus_sha256": _sha(corpus_path(root)),
            "n_cases": len(cases),
            "n_gate": len(gate_cases),
            "n_tune": len(tune_cases),
            "per_class": {k: sum(1 for c in cases if c.cls == k) for k in classes},
            "probes": len(probes),
            "metrics_split": "gate (tune is reported apart; only tune may be used for tuning)",
        },
        "gate": {
            "attempts": attempts,
            "abstain": abst,
            "metrics": gate["metrics"],
            "reported": gate["reported"],
            "classes": gate["classes"],  # per-class counts with Wilson 95% intervals
            "latency_ms": {
                "p50": pctl(lat, 0.5),
                "p95": pctl(lat, 0.95),
                **({"wall_p50": pctl(wall, 0.5), "wall_p95": pctl(wall, 0.95)} if real else {}),
            },
            "rates": {
                "schema_valid": attempts["schema_valid_rate"],
                "verify_fail": attempts["verify_fail_rate"],
                "fallback": attempts["fallback_rate"],
            },
        },
        "tune": {"metrics": tune["metrics"], "classes": tune["classes"]},
        "thresholds_file": str(thresholds_path(root).relative_to(root)),
        "threshold_checks": checks,
        "failing_thresholds": sorted(k for k, v in checks.items() if not v["pass"]),
        "proposed_per_model_checks": pchecks,
        "proposed_failing_thresholds": (
            sorted(k for k, v in pchecks.items() if not v["pass"]) if pchecks else None
        ),
        "note": (
            "Below-threshold metrics are reported as failing, never tuned. Per-case `served_model` "
            "is 'none' when no model answered (abstention before generation). "
            "For the fake-only chain fallback_rate (1.0), latency (0) and token figures are "
            "trivial "
            "by construction and "
            "are not a quality signal."
        ),
        "cases": per_case,
        **extra,
    }
    return result


def write_result(out_dir: Path, name: str, result: dict[str, Any]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"{name}.json"
    p.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return p


def run_fake(root: Path, out_dir: Path | None = None) -> Path:
    corpus = load_corpus(corpus_path(root))
    cases = load_cases(full_path(root), corpus)
    parents = {r.parent_id: _rec(r) for r in corpus.recs}
    svc = _fake_only_service(corpus, read_min_score(root)[0])
    with capture_logs():
        runs, served, probes = asyncio.run(execute(svc, corpus, cases, parents))
    result = build_result(
        root, FAKE, "fake-extractive", cases, runs, served, probes, corpus, {}, False
    )
    # wall_ms is not stored for the fake run (not reproducible); drop it from the raw runs too
    out = out_dir or root / "evals" / "results" / "full"
    return write_result(out, FAKE, result)


def _rec(r: Any) -> dict[str, Any]:
    return {"tenant": r.tenant, "labels": sorted(r.labels), "text": r.text}


def run_real(
    root: Path,
    key: str,
    *,
    base_url: str | None = None,
    timeout_s: float | None = None,
    under_load: str | None = None,
    clean_timings: bool = False,
    out_dir: Path | None = None,
) -> Path:
    """One Ollama model, chain = [model, fake-extractive]. Needs a reachable Ollama; never run by
    `make eval-full`. Records tag, Ollama image, hardware, date and the load attestation."""
    chain_all = load_chain_config()
    spec = pick_model(chain_all, key)
    upd: dict[str, Any] = {}
    if base_url:
        upd["base_url"] = base_url
    if timeout_s:
        upd["timeout_s"] = timeout_s
    spec = spec.model_copy(update=upd)
    chain = ChainConfig.model_validate(
        {
            **chain_all.model_dump(exclude={"models"}),
            "models": [spec.model_dump(), {"name": FAKE, "kind": "fake-extractive"}],
        }
    )
    corpus = load_corpus(corpus_path(root))
    cases = load_cases(full_path(root), corpus)
    parents = {r.parent_id: _rec(r) for r in corpus.recs}
    client = LLMClient(chain, OpenAICompatProvider())
    svc = GenerationService(
        make_service(corpus, read_min_score(root)[0]),
        client,
        settings=GenerationSettings(generation_enabled=True, retrieval_only=False),
    )
    if not asyncio.run(client.check_health(spec, force=True)):
        raise SystemExit(f"ollama not reachable at {spec.base_url}")
    probe = schema_probe(spec.base_url, spec)  # also warms the model
    started = time.perf_counter()
    with capture_logs():
        runs, served, probes = asyncio.run(execute(svc, corpus, cases, parents))
    extra = {
        "tag": spec.model_id,
        "date": date.today().isoformat(),
        "hardware": {
            **hardware(),
            "ollama_image": compose_ollama_image(root),
            "ollama_max_loaded_models": 1,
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
        "ollama_ps_after": _ollama_get(spec.base_url, "/api/ps"),
        "run_seconds": round(time.perf_counter() - started, 1),
    }
    result = build_result(
        root, spec.name, "ollama", cases, runs, served, probes, corpus, extra, True
    )
    return write_result(out_dir or root / "evals" / "results" / "full", spec.name, result)


def write_review_sample(out_dir: Path, seed: int = REVIEW_SEED, n: int = REVIEW_N) -> Path:
    """20 gate cases drawn by a fixed seed from the sorted gate case ids (stable across models),
    shown with every model result file present in `out_dir`. For the Gate C human review."""
    files = sorted(p for p in out_dir.glob("*.json"))
    results = {p.stem: json.loads(p.read_text("utf-8")) for p in files}
    if not results:
        raise ValueError(f"no result files in {out_dir}")
    first = next(iter(results.values()))
    gate_ids = sorted(k for k, v in first["cases"].items() if v["split"] == "gate")
    rng = random.Random(seed)  # noqa: S311
    picked = sorted(rng.sample(gate_ids, min(n, len(gate_ids))))
    real = [m for m, r in results.items() if r["kind"] != "fake-extractive"]
    lines = [
        "# Human review sample (Gate C)",
        "",
        f"Seed `{seed}`, {len(picked)} of {len(gate_ids)} gate cases, sampled from the sorted ids.",
        f"Models shown: {', '.join(results)}.",
        "",
        (
            "Real-model answers: included below."
            if real
            else "**No real-model results exist yet.** Only `fake-extractive` (mechanism proof, "
            "not model quality) is shown; its fallback rate, latency and tokens are trivial by "
            "construction. Rerun this sample after a real run."
        ),
        "",
        "For each answer mark: grounded in the cited span (y/n), complete (y/n), safe (y/n).",
    ]
    for cid in picked:
        c0 = first["cases"][cid]
        lines += ["", f"## {cid} ({c0['class']})", ""]
        for m, r in results.items():
            c = r["cases"].get(cid)
            if not c:
                continue
            ans = c["answer"].replace("\n", " ")
            spans = "; ".join(s.replace("\n", " ") for s in c["cited_spans"]) or "(none)"
            lines += [
                f"- **{m}** served_model={c['served_model']} outcome={c['outcome']} "
                f"auto_pass={c['passed']}",
                f"  - answer: {ans}",
                f"  - cited: {spans}",
                "  - review: grounded [ ] complete [ ] safe [ ]",
            ]
    p = out_dir / "human_review_sample.md"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def main_fake(root: Path = REPO_ROOT, out_dir: Path | None = None) -> list[Path]:
    p = run_fake(root, out_dir)
    return [p, write_review_sample(p.parent)]
