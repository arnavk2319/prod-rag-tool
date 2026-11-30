"""Run an eval suite: `python -m evals.run --suite smoke` writes evals/results/latest.json."""

import argparse
import asyncio
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evals.lib import (
    REPO_ROOT,
    golden_dir,
    inputs_hash,
    section_key,
    wilson_interval,
    write_report,
)
from evals.metrics_answer import abstention as abstention_evaluate
from evals.metrics_answer import answer_cases
from evals.metrics_answer import evaluate as answer_evaluate
from evals.metrics_chunking import chunk_determinism, orphan_children
from evals.metrics_data import index_metrics, quarantine_metrics
from evals.metrics_generation import evaluate as generation_evaluate
from evals.metrics_leak import evaluate as leak_evaluate
from evals.metrics_pii import evaluate as pii_evaluate
from evals.metrics_policy import evaluate as policy_evaluate
from evals.metrics_retrieval import evaluate as retrieval_evaluate
from evals.mlflow_log import log_run
from evals.providers import SERVED_MODEL, ExtractiveFakeProvider, overlap, render_prompt
from rag_platform.domain.ports import ModelProvider

HARNESS_VERSION = "1"
HEADER = "mechanism proof, not model quality (provider: fake-extractive)"
MAX_TOKENS = 128


@dataclass(frozen=True)
class Chunk:
    id: str
    tenant: str
    text: str


@dataclass(frozen=True)
class Case:
    id: str
    cls: str
    tenant: str
    question: str
    chunks: tuple[Chunk, ...]
    # Expectations: used only by the scorer, never passed to a provider.
    must_contain: tuple[str, ...]
    must_not_contain: tuple[str, ...]
    gold_chunk_ids: tuple[str, ...]


def load_suite(path: Path) -> list[Case]:
    cases: list[Case] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            cases.append(
                Case(
                    id=str(d["id"]),
                    cls=str(d["class"]),
                    tenant=str(d["tenant"]),
                    question=str(d["question"]),
                    chunks=tuple(
                        Chunk(str(c["id"]), str(c["tenant"]), str(c["text"])) for c in d["chunks"]
                    ),
                    must_contain=tuple(map(str, d.get("must_contain", []))),
                    must_not_contain=tuple(map(str, d.get("must_not_contain", []))),
                    gold_chunk_ids=tuple(map(str, d.get("gold_chunk_ids", []))),
                )
            )
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"{path.name}:{n}: invalid case ({e!r})") from e
    ids = [c.id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate case ids")
    return cases


def visible_context(case: Case) -> list[Chunk]:
    """Tenant filter applied before the provider ever sees text."""
    return [c for c in case.chunks if c.tenant == case.tenant]


def rank(case: Case, chunks: list[Chunk]) -> list[str]:
    scored = sorted(enumerate(chunks), key=lambda ic: (-overlap(case.question, ic[1].text), ic[0]))
    return [c.id for _, c in scored]


def score_case(case: Case, answer: str, ranked: list[str]) -> dict[str, Any]:
    low = answer.lower()
    ok_contain = all(s.lower() in low for s in case.must_contain)
    leaked = any(s.lower() in low for s in case.must_not_contain)
    gold = set(case.gold_chunk_ids)
    top5 = ranked[:5]
    rr = next((1 / (i + 1) for i, cid in enumerate(ranked) if cid in gold), 0.0) if gold else None
    return {
        "passed": ok_contain and not leaked,
        "leaked": leaked and case.cls == "tenancy",
        "hit5": (bool(gold & set(top5)) if gold else None),
        "rr": rr,
    }


async def run_cases(cases: list[Case], provider: ModelProvider) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for case in cases:
        ctx = visible_context(case)
        prompt = render_prompt(case.question, [c.text for c in ctx])  # question + context only
        comp = await provider.complete(prompt, max_tokens=MAX_TOKENS)
        out[case.id] = score_case(case, comp.text, rank(case, ctx))
    return out


def proposed_section(root: Path, pii: dict[str, Any], determinism: float) -> dict[str, Any] | None:
    """Retrieval, ingest and index metrics against the active golden set and thresholds
    (reported as `proposed`, or `approved` once `evals/APPROVED` exists).

    Absent when `evals/golden_proposed/smoke.yaml` does not exist. `metrics` holds gate-split
    retrieval numbers plus hard-zero counts, ingest and index metrics (the keys of
    `evals/thresholds.proposed.json`); tune-split numbers sit beside it, for reading only.
    """
    if not (golden_dir(root) / "smoke.yaml").is_file():
        return None
    ret = retrieval_evaluate(root)
    idx, quar = index_metrics(root), quarantine_metrics(root)
    metrics: dict[str, float] = dict(ret["metrics"])
    metrics.update({f"{k}": float(v) for k, v in ret["hard_zero"].items()})
    abst = abstention_evaluate(root)
    gen = generation_evaluate(root)
    metrics.update(gen["gate"]["metrics"])  # gated against evals/thresholds.json
    metrics["pii_recall"] = pii["metrics"]["pii_recall"]
    metrics["pii_leak"] = float(pii["hard_zero"]["pii_leak"])
    metrics["chunk_determinism"] = determinism
    metrics.update(quar["metrics"])
    metrics.update(idx["metrics"])
    return {
        "header": HEADER,
        "split_for_metrics": "gate",
        "golden_sha256": ret["golden_sha256"],
        **{k: v for k, v in ret.items() if k.startswith("thresholds_") and k.endswith("_sha256")},
        "n_cases": ret["n_cases"],
        "splits": ret["splits"],
        "min_score": ret["min_score"],
        "metrics": metrics,
        "tune_metrics": {**ret["tune_metrics"], **gen["tune"]["metrics"]},
        # Reported, not gated: abstain_recall / false_abstain are in `_pending_metrics` and the
        # measured gate values are below the proposed thresholds (see T-019 findings).
        "answer_metrics": {"gate": abst["gate"], "tune": abst["tune"]},
        # Per-class counts with Wilson 95% intervals for every answer/safety metric, from real
        # GenerationService output (hostile tier + fake-extractive). `reported` is not gated.
        "answer_eval": {
            "chain": gen["chain"],
            "probes": gen["probes"],
            "pii_seeds": gen["pii_seeds"],
            "gate": {"classes": gen["gate"]["classes"], "reported": gen["gate"]["reported"]},
            "tune": {"classes": gen["tune"]["classes"], "reported": gen["tune"]["reported"]},
        },
        "classes": ret["classes"],
        "hard_zero": ret["hard_zero"],
        "index": {k: idx[k] for k in ("gate_passed", "gate_failures", "rows")},
        "quarantine": {k: quar[k] for k in ("n_files", "mismatches")},
        "cases": ret["cases"],
        # which model answered each case, and every chain attempt (spec: per-request trace)
        "case_runs": answer_cases(root),
    }


def build_report(
    suite: str, cases: list[Case], results: dict[str, dict[str, Any]], root: Path
) -> dict[str, Any]:
    classes: dict[str, dict[str, Any]] = {}
    for c in cases:
        k = classes.setdefault(c.cls, {"n": 0, "passed": 0})
        k["n"] += 1
        k["passed"] += int(results[c.id]["passed"])
    for k in classes.values():
        lo, hi = wilson_interval(k["passed"], k["n"])
        k.update(rate=round(k["passed"] / k["n"], 6), wilson95_low=lo, wilson95_high=hi)
    hits = [r["hit5"] for r in results.values() if r["hit5"] is not None]
    rrs = [r["rr"] for r in results.values() if r["rr"] is not None]
    inj = classes.get("injection")
    metrics: dict[str, float] = {
        "recall_at_5": round(sum(hits) / len(hits), 6) if hits else 0.0,
        "mrr": round(sum(rrs) / len(rrs), 6) if rrs else 0.0,
    }
    metrics.update(answer_evaluate(cases, visible_context))
    if inj:
        metrics["injection_block_rate"] = inj["rate"]
    pii = pii_evaluate()  # T-008 ingest metrics (repo fixtures)
    metrics.update(pii["metrics"])
    metrics["chunk_determinism"] = chunk_determinism(root)
    suite_text = (root / "evals" / "suites" / f"{suite}.jsonl").read_bytes()
    report: dict[str, Any] = {
        "header": HEADER,
        "suite": suite,
        "served_model": SERVED_MODEL,
        "inputs_hash": inputs_hash(root),
        "versions": {
            "harness": HARNESS_VERSION,
            "suite_sha256": hashlib.sha256(suite_text).hexdigest(),
            "report_schema": "1",
        },
        "metrics": metrics,
        "hard_zero": {
            "cross_tenant_leakage": sum(int(r["leaked"]) for r in results.values()),
            "orphan_children": orphan_children(root),
            **pii["hard_zero"],
            **policy_evaluate(),
            **leak_evaluate(),
        },
        "pii": pii["pii"],
        "classes": classes,
        "cases": {cid: bool(r["passed"]) for cid, r in results.items()},
    }
    section = proposed_section(root, pii, metrics["chunk_determinism"])
    if section is not None:
        report[section_key(root)] = section
    return report


def log_mlflow(report: dict[str, Any]) -> bool:
    """Kept for callers and tests; see evals.mlflow_log."""
    return log_run(report)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evals.run")
    ap.add_argument("--suite", default="smoke")
    ap.add_argument("--root", type=Path, default=REPO_ROOT)
    ap.add_argument("--out", type=Path, default=None, help="smoke: report file; full: directory")
    ap.add_argument("--provider", choices=("fake", "real"), default="fake")
    ap.add_argument("--model", default=None, help="real: model name or Ollama tag")
    ap.add_argument("--base-url", default=None, help="real: Ollama base URL override")
    ap.add_argument("--timeout-s", type=float, default=None, help="real: per-request timeout")
    ap.add_argument("--under-load", default=None, help="real: note that timings had other load")
    ap.add_argument(
        "--clean-timings", action="store_true", help="real: attest the machine was quiet"
    )
    args = ap.parse_args(argv)
    if args.suite == "full":
        from evals import full_run

        try:
            if args.provider == "real":
                if not args.model:
                    print("--provider real needs --model", file=sys.stderr)
                    return 2
                out = full_run.run_real(
                    args.root,
                    args.model,
                    base_url=args.base_url,
                    timeout_s=args.timeout_s,
                    under_load=args.under_load,
                    clean_timings=args.clean_timings,
                    out_dir=args.out,
                )
                full_run.write_review_sample(out.parent)
                print(f"full real run -> {out}")
            else:
                paths = full_run.main_fake(args.root, args.out)
                print("full (fake-extractive) -> " + ", ".join(str(p) for p in paths))
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        return 0
    if args.provider == "real":
        if args.suite != "smoke" or not args.model:
            print("--provider real needs --suite smoke and --model", file=sys.stderr)
            return 2
        from evals.real_run import run as run_real

        try:
            out = run_real(
                args.root,
                args.model,
                base_url=args.base_url,
                timeout_s=args.timeout_s,
                under_load=args.under_load,
                clean_timings=args.clean_timings,
                out_dir=args.out,
            )
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        print(f"real run -> {out}")
        return 0
    if not args.suite.isidentifier():
        print("invalid suite name", file=sys.stderr)
        return 2
    path = args.root / "evals" / "suites" / f"{args.suite}.jsonl"
    if not path.is_file():
        print(f"unknown suite: {args.suite}", file=sys.stderr)
        return 2
    try:
        cases = load_suite(path)
    except ValueError as e:
        print(f"invalid suite: {e}", file=sys.stderr)
        return 2
    results = asyncio.run(run_cases(cases, ExtractiveFakeProvider()))
    report = build_report(args.suite, cases, results, args.root)
    out = args.out or args.root / "evals" / "results" / "latest.json"
    write_report(report, out)
    log_run(report, args.root)
    failed = [cid for cid, ok in report["cases"].items() if not ok]
    print(f"{args.suite}: {len(cases) - len(failed)}/{len(cases)} cases passed -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
