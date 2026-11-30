"""Best-effort MLflow run for an eval report (ADR-0009). Never raises, never alters the report.

Skipped when MLFLOW_TRACKING_URI is empty. Logs ids, hashes and numbers only: the report holds
no raw text, and nothing is read from the environment except the tracking URI.
"""

import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from evals.check import check_thresholds
from evals.lib import REPO_ROOT, section_key

EXPERIMENT = "rag-evals"


def git_sha(root: Path) -> str:
    try:
        out = subprocess.run(  # noqa: S603
            ["git", "rev-parse", "--short=12", "HEAD"],  # noqa: S607
            cwd=root, capture_output=True, text=True, timeout=5, check=False,
        )  # fmt: skip
        return out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def finite_metrics(metrics: dict[str, Any]) -> dict[str, float]:
    return {
        k: float(v)
        for k, v in metrics.items()
        if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)
    }


def thresholds_passed(report: dict[str, Any], root: Path) -> bool:
    try:
        t = json.loads((root / "evals" / "thresholds.json").read_text())
        return not check_thresholds(report["metrics"], t, report.get("suite"))
    except Exception:  # noqa: BLE001
        return False


def served_models(report: dict[str, Any], root: Path) -> dict[str, str]:
    section = report.get(section_key(root)) or {}
    runs = section.get("case_runs") or {}
    return {cid: str(r.get("served_model", "none")) for cid, r in runs.items()}


def log_run(report: dict[str, Any], root: Path = REPO_ROOT) -> bool:
    uri = os.environ.get("MLFLOW_TRACKING_URI", "")
    if not uri:
        return False
    try:
        if uri.startswith(("http://", "https://")):
            import httpx

            httpx.get(uri.rstrip("/") + "/health", timeout=2.0).raise_for_status()
        os.environ.setdefault("MLFLOW_HTTP_REQUEST_MAX_RETRIES", "0")
        os.environ.setdefault("MLFLOW_HTTP_REQUEST_TIMEOUT", "5")
        import mlflow

        section = report.get(section_key(root)) or {}
        params = {
            "suite": report["suite"],
            "served_model": report["served_model"],
            "git_sha": git_sha(root),
            "inputs_hash": report["inputs_hash"][:16],
            "golden_sha256": str(section.get("golden_sha256", ""))[:16],
            "thresholds_sha256": str(section.get("thresholds_sha256", ""))[:16],
            **{f"version_{k}": str(v)[:64] for k, v in report.get("versions", {}).items()},
        }
        mlflow.set_tracking_uri(uri)
        mlflow.set_experiment(EXPERIMENT)
        with mlflow.start_run(run_name=f"{report['suite']}-{report['inputs_hash'][:8]}"):
            mlflow.log_params(params)
            mlflow.log_metrics(finite_metrics(report["metrics"]))
            mlflow.set_tag("thresholds_passed", str(thresholds_passed(report, root)).lower())
            with tempfile.TemporaryDirectory() as d:
                art = Path(d) / "report.json"
                art.write_text(
                    json.dumps(
                        {"report": report, "case_served_model": served_models(report, root)},
                        sort_keys=True,
                    )
                )
                mlflow.log_artifact(str(art))
        return True
    except Exception as e:  # noqa: BLE001 - best effort by design
        print(f"mlflow logging skipped: {type(e).__name__}", file=sys.stderr)
        return False
