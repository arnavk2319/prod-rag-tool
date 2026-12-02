"""Choose RERANK_MIN_SCORE from the `tune` split only: `python -m evals.tune_rerank`.

Objective: balanced accuracy of the retrieval decision. A case with gold chunks should be answered
(status ok and a gold child in the top 5); a case without gold (out_of_scope, denied acl) should
come back weak. Ties on the grid resolve to the lower median of the best values. The `gate` split
is never loaded into the scorer. The default scale is the lexical reranker's [0, 1] coverage
score. `--backend fastembed` tunes the cross-encoder on its own (logit) scale over the same tune
split and stores it under `by_reranker[<model id>]`, leaving the lexical value untouched; it needs
the models in the local cache and never downloads them.
"""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from evals.lib import REPO_ROOT, golden_dir
from evals.metrics_retrieval import (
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
LOGIT_GRID = tuple(round(-10 + i * 0.5, 2) for i in range(41))  # cross-encoder logits
Runner = Callable[[Corpus, Sequence[GoldCase], float], dict[str, dict[str, Any]]]


def decision_accuracy(
    corpus: Corpus, cases: Sequence[GoldCase], min_score: float, runner: Runner | None = None
) -> tuple[float, int, int]:
    """(balanced accuracy, answer cases, abstain cases) at one threshold."""
    res = (runner or run_cases)(corpus, cases, min_score)
    ans = [res[c.id] for c in cases if c.gold_chunks]
    abst = [res[c.id] for c in cases if not c.gold_chunks]
    a = sum((not r["weak"]) and bool(r["hit5"]) for r in ans) / len(ans) if ans else 1.0
    b = sum(bool(r["weak"]) for r in abst) / len(abst) if abst else 1.0
    return (a + b) / 2, len(ans), len(abst)


def tune(
    corpus: Corpus,
    tune_cases: Sequence[GoldCase],
    *,
    grid: Sequence[float] = GRID,
    runner: Runner | None = None,
    scorer: str = "lexical idf coverage in [0, 1] (evals.metrics_retrieval.LexicalReranker)",
) -> dict[str, Any]:
    if any(c.split != "tune" for c in tune_cases):
        raise ValueError("tuning input must be the tune split only")
    if not any(c.gold_chunks for c in tune_cases) or all(c.gold_chunks for c in tune_cases):
        raise ValueError("tune split needs both answerable (gold) and abstain (no gold) cases")
    table = {g: decision_accuracy(corpus, tune_cases, g, runner) for g in grid}
    best = max(v[0] for v in table.values())
    winners = [g for g in grid if table[g][0] == best]
    chosen = winners[(len(winners) - 1) // 2]
    first = table[grid[0]]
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
        "scorer": scorer,
        "grid": {f"{g:.2f}": round(v[0], 6) for g, v in table.items()},
    }


def run(root: Path) -> dict[str, Any]:
    corpus = load_corpus(golden_dir(root) / "corpus.yaml")
    cases = load_cases(golden_dir(root) / "smoke.yaml", corpus)
    return tune(corpus, select_split(cases, "tune"))


def run_fastembed(root: Path) -> dict[str, Any]:
    """Tune the cross-encoder threshold on the tune split with the fastembed backend."""
    from evals import backend_compare as bc
    from rag_platform.adapters.embedders import FASTEMBED_EMBED_MODEL, FASTEMBED_RERANK_MODEL

    corpus = load_corpus(golden_dir(root) / "corpus.yaml")
    cases = select_split(load_cases(golden_dir(root) / "smoke.yaml", corpus), "tune")
    backend = bc.Backend("fastembed")

    def runner(c: Corpus, cs: Sequence[GoldCase], m: float) -> dict[str, dict[str, Any]]:
        return bc.run_backend(backend, c, cs, m)

    return tune(
        corpus, cases, grid=LOGIT_GRID, runner=runner,
        scorer=f"cross-encoder logits ({FASTEMBED_RERANK_MODEL}) with {FASTEMBED_EMBED_MODEL}",
    )  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evals.tune_rerank")
    ap.add_argument("--root", type=Path, default=REPO_ROOT)
    ap.add_argument("--write", action="store_true", help=f"write {TUNING_FILE}")
    ap.add_argument("--backend", choices=("hash", "fastembed"), default="hash")
    args = ap.parse_args(argv)
    out = args.root / TUNING_FILE
    if args.backend == "fastembed":
        from evals import backend_compare as bc
        from rag_platform.adapters.embedders import FASTEMBED_RERANK_MODEL

        if not bc.models_cached():
            sys.stdout.write(
                f"PENDING: models not cached, nothing downloaded.\nRun: {bc.cache_command()}\n"
            )
            return bc.EXIT_PENDING
        result = run_fastembed(args.root)
        full = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else {}
        full.setdefault("by_reranker", {})[FASTEMBED_RERANK_MODEL] = result
        text = json.dumps(full, sort_keys=True, indent=2) + "\n"
    else:
        result = run(args.root)
        text = json.dumps(result, sort_keys=True, indent=2) + "\n"
        if out.is_file() and "by_reranker" in json.loads(out.read_text(encoding="utf-8")):
            keep = json.loads(out.read_text(encoding="utf-8"))["by_reranker"]
            text = json.dumps({**result, "by_reranker": keep}, sort_keys=True, indent=2) + "\n"
    if args.write:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    sys.stdout.write(text if not args.write else f"rerank_min_score={result['rerank_min_score']}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
