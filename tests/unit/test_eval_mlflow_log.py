"""T-028: evals.mlflow_log.log_run on a sqlite MLflow store; failures never touch the report."""

import json
import sys
from pathlib import Path

import pytest
from evals import mlflow_log, run

mlflow = pytest.importorskip("mlflow")


def _report(tmp_path: Path) -> dict:
    out = tmp_path / "base.json"
    assert run.main(["--suite", "smoke", "--out", str(out)]) == 0
    return json.loads(out.read_text())


@pytest.fixture
def report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    return _report(tmp_path)


def test_log_run_params_metrics_tag_and_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: dict
) -> None:
    uri = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("SOME_API_SECRET", "s3cr3t-" + "x" * 8)
    assert mlflow_log.log_run(report) is True
    client = mlflow.tracking.MlflowClient(tracking_uri=uri)
    exp = client.get_experiment_by_name(mlflow_log.EXPERIMENT)
    assert exp is not None
    (r,) = client.search_runs([exp.experiment_id])
    p = r.data.params
    assert p["suite"] == "smoke" and p["git_sha"]
    section = report[mlflow_log.section_key(mlflow_log.REPO_ROOT)]
    assert p["golden_sha256"] == section["golden_sha256"][:16]
    assert r.data.tags["thresholds_passed"] in {"true", "false"}
    assert r.data.metrics
    assert "s3cr3t-" not in json.dumps(p) + json.dumps(r.data.tags)
    path = client.download_artifacts(r.info.run_id, "report.json")
    art = json.loads(Path(path).read_text())
    served = art["case_served_model"]
    assert served and all(isinstance(v, str) and v for v in served.values())
    assert set(served) == set(section["case_runs"])


def test_empty_uri_returns_false(monkeypatch: pytest.MonkeyPatch, report: dict) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "")
    assert mlflow_log.log_run(report) is False


def test_unreachable_http_returns_false(monkeypatch: pytest.MonkeyPatch, report: dict) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://127.0.0.1:9")
    assert mlflow_log.log_run(report) is False


def test_broken_mlflow_returns_false(monkeypatch: pytest.MonkeyPatch, report: dict) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "file:///nonexistent-x")
    monkeypatch.setitem(sys.modules, "mlflow", None)
    assert mlflow_log.log_run(report) is False


def test_malformed_report_returns_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path / 'm.db'}")
    assert mlflow_log.log_run({}) is False


@pytest.mark.parametrize("mode", ["http", "broken", "sqlite"])
def test_report_bytes_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    base = tmp_path / "base.json"
    assert run.main(["--suite", "smoke", "--out", str(base)]) == 0
    if mode == "http":
        monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://127.0.0.1:9")
    elif mode == "broken":
        monkeypatch.setenv("MLFLOW_TRACKING_URI", "file:///nonexistent-x")
        monkeypatch.setitem(sys.modules, "mlflow", None)
    else:
        monkeypatch.setenv("MLFLOW_TRACKING_URI", f"sqlite:///{tmp_path / 'm.db'}")
    out = tmp_path / "o.json"
    assert run.main(["--suite", "smoke", "--out", str(out)]) == 0
    assert out.read_bytes() == base.read_bytes()
