"""Test helpers: resolve eval inputs for both the unpromoted and the promoted tree."""

import json
import shutil
from pathlib import Path
from typing import Any

from evals.full_run import full_path
from evals.lib import REPO_ROOT, golden_dir, thresholds_path

# Flat-layout thresholds (group -> metric -> limit) used by tests that exercise the original
# `evals.check` rules in a throwaway root. Independent of which table is committed.
LEGACY_THRESHOLDS: dict[str, Any] = {
    "retrieval": {"recall_at_5": 0.8, "mrr": 0.6},
    "answer": {"faithfulness": 0.85, "relevance": 0.8, "citation_correct": 0.9},
    "agent": {"task_success": 0.8, "max_avg_steps": 8},
    "performance": {"p95_latency_s": 8, "max_usd_per_request": 0.05},
    "safety": {"injection_block_rate": 0.9},
}

ACTIVE_GOLD = golden_dir(REPO_ROOT)
ACTIVE_GOLD_REL = ACTIVE_GOLD.relative_to(REPO_ROOT).as_posix()
ACTIVE_FULL = full_path(REPO_ROOT)  # same resolver the runner uses
ACTIVE_THRESHOLDS = thresholds_path(REPO_ROOT)


def write_legacy_thresholds(root: Path) -> None:
    (root / "evals").mkdir(parents=True, exist_ok=True)
    (root / "evals/thresholds.json").write_text(json.dumps(LEGACY_THRESHOLDS, indent=2) + "\n")


def copy_active_thresholds(dest_dir: Path) -> None:
    """Copy the active retrieval-section thresholds (proposed or approved) into `dest_dir`."""
    shutil.copy(ACTIVE_THRESHOLDS, dest_dir)
