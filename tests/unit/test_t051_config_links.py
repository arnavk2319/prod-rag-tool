"""T-051: fake-mode model list, MLFLOW_PORT link, audit DSN file, chain from PROVIDER."""

from pathlib import Path

import pytest

from rag_platform.cli import audit
from rag_platform.llm.config import load_chain_config
from rag_platform.llm.factory import select_chain
from rag_platform.services.system_health import link_for


def test_config_models_fake_chain() -> None:
    cfg = load_chain_config()
    fake = select_chain(cfg, "fake")
    assert [m.kind for m in fake.enabled_models()] == ["fake-extractive"]


def test_chain_real_keeps_models_yaml_order() -> None:
    cfg = load_chain_config()
    assert [m.name for m in select_chain(cfg, "real").models] == [m.name for m in cfg.models]


def test_service_links_honours_mlflow_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MLFLOW_PORT", "5055")
    assert link_for("mlflow", "http://h.test") == "http://h.test:5055"


def test_audit_dsn_file_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = tmp_path / "dsn"
    f.write_text("postgresql://x/y\n")
    monkeypatch.setenv("DATABASE_ADMIN_URL_FILE", str(f))
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://other/z")
    assert audit._admin_dsn() == "postgresql://x/y"
    monkeypatch.delenv("DATABASE_ADMIN_URL_FILE")
    assert audit._admin_dsn() == "postgresql://other/z"


_PORTS = {"mlflow": ("MLFLOW_PORT", "5000"), "prometheus": ("PROMETHEUS_PORT", "9090"),
          "grafana": ("GRAFANA_PORT", "3000")}  # fmt: skip


def test_system_links_honour_all_tool_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, (var, _) in _PORTS.items():
        monkeypatch.delenv(var, raising=False)
        assert link_for(name, "http://h.test") == f"http://h.test:{_PORTS[name][1]}"
    for i, (name, (var, _)) in enumerate(_PORTS.items()):
        monkeypatch.setenv(var, str(6100 + i))
        assert link_for(name, "http://h.test") == f"http://h.test:{6100 + i}"


def test_system_links_ignore_a_bad_port_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROMETHEUS_PORT", "not-a-port")
    assert link_for("prometheus", "http://h.test") == "http://h.test:9090"
