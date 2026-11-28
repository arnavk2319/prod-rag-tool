"""Choose RERANK_MIN_SCORE from the `tune` split only: `python -m evals.tune_rerank`.

Objective: balanced accuracy of the retrieval decision. A case with gold chunks should be answered
(status ok and a gold child in the top 5); a case without gold (out_of_scope, denied acl) should
come back weak. Ties on the grid resolve to the lower median of the best values. The `gate` split
is never loaded into the scorer. The scale is the lexical reranker's [0, 1] coverage score, not
the cross-encoder's logits; re-tune on the real reranker before using the value in production.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from evals.lib import REPO_ROOT
from evals.metrics_retrieval import (
    GOLD_DIR,
    TUNING_FILE,
    Corpus,
    GoldCase,
    load_cases,
    load_corpus,
    run_cases,
    select_split,
)

TUNE_DATE = "2026-11-28"
GRID = tuple(round(i * 0.05, 2) for i in range(21))


def decision_accuracy(
    corpus: Corpus, cases: Sequence[GoldCase], min_score: float
) -> tuple[float, int, int]:
    """(balanced accuracy, answer cases, abstain cases) at one threshold."""
    res = run_cases(corpus, cases, min_score)
    ans = [res[c.id] for c in cases if c.gold_chunks]
    abst = [res[c.id] for c in cases if not c.gold_chunks]
    a = sum((not r["weak"]) and bool(r["hit5"]) for r in ans) / len(ans) if ans else 1.0
    b = sum(bool(r["weak"]) for r in abst) / len(abst) if abst else 1.0
    return (a + b) / 2, len(ans), len(abst)


def tune(corpus: Corpus, tune_cases: Sequence[GoldCase]) -> dict[str, Any]:
    if any(c.split != "tune" for c in tune_cases):
        raise ValueError("tuning input must be the tune split only")
    if not any(c.gold_chunks for c in tune_cases) or all(c.gold_chunks for c in tune_cases):
        raise ValueError("tune split needs both answerable (gold) and abstain (no gold) cases")
    table = {g: decision_accuracy(corpus, tune_cases, g) for g in GRID}
    best = max(v[0] for v in table.values())
    winners = [g for g in GRID if table[g][0] == best]
    chosen = winners[(len(winners) - 1) // 2]
    first = table[GRID[0]]
    return {
        "rerank_min_score": chosen,
        "split": "tune",
        "date": TUNE_DATE,
        "n_cases": len(tune_cases),
        "n_answer": first[1],
        "n_abstain": first[2],
        "objective": "balanced_accuracy",
        "best_objective": round(best, 6),
        "default_objective": round(first[0], 6),
        "tied_values": winners,
        "scorer": "lexical idf coverage in [0, 1] (evals.metrics_retrieval.LexicalReranker)",
        "grid": {f"{g:.2f}": round(v[0], 6) for g, v in table.items()},
    }


def run(root: Path) -> dict[str, Any]:
    corpus = load_corpus(root / GOLD_DIR / "corpus.yaml")
    cases = load_cases(root / GOLD_DIR / "smoke.yaml", corpus)
    return tune(corpus, select_split(cases, "tune"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evals.tune_rerank")
    ap.add_argument("--root", type=Path, default=REPO_ROOT)
    ap.add_argument("--write", action="store_true", help=f"write {TUNING_FILE}")
    args = ap.parse_args(argv)
    result = run(args.root)
    text = json.dumps(result, sort_keys=True, indent=2) + "\n"
    if args.write:
        out = args.root / TUNING_FILE
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    sys.stdout.write(text if not args.write else f"rerank_min_score={result['rerank_min_score']}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
