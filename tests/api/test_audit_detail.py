"""T-050 / ADR-0012: audit `detail` is returned redacted on the admin audit list, never logged."""

import json
from typing import Any

import httpx
import pytest

from rag_platform.adapters import sql_audit
from rag_platform.services.audit_detail_view import MAX_BYTES, redact_detail

from ..auth_helpers import TENANT_A, bearer
from .test_admin import NOW, app, client, env  # noqa: F401  (fixtures)

EMAIL = "jane.doe@example.com"


def test_allowed_keys_pass_and_unknown_keys_are_redacted() -> None:
    out = redact_detail({"rebased_from": "v1", "policy_id": "p", "mystery": "x", "version": 3})
    assert out == {"rebased_from": "v1", "policy_id": "p", "mystery": "[redacted]", "version": 3}


def test_secret_like_keys_are_redacted_even_if_allowed_pattern_matches() -> None:
    out = redact_detail({"api_key": "abc", "Authorization": "Bearer z", "reason_code": "ok"})
    assert out["api_key"] == "[redacted]" and out["Authorization"] == "[redacted]"
    assert out["reason_code"] == "ok"


def test_pii_in_values_is_masked_and_strings_are_cut() -> None:
    out = redact_detail({"reason": f"contact {EMAIL} now", "to": "y" * 1000})
    assert EMAIL not in json.dumps(out) and "[EMAIL]" in out["reason"]
    assert len(out["to"]) == 256


def test_depth_and_size_caps() -> None:
    deep = redact_detail({"counts": {"a": {"b": 1}}})
    assert deep["counts"]["a"] == "[redacted]"
    big = redact_detail({"counts": [f"item-{i}" * 20 for i in range(200)], "version": "v"})
    assert len(json.dumps(big).encode()) <= MAX_BYTES


def test_non_dict_detail_is_empty() -> None:
    assert redact_detail(None) == {}
    assert redact_detail("x") == {}


async def test_list_returns_redacted_detail_and_never_logs_it(
    client: httpx.AsyncClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def list_page(conn: Any, *, limit: int, cursor: str | None) -> Any:
        row = {
            "audit_id": 9, "at": NOW, "actor": "u", "action": "x", "target": "t",
            "hash": b"\x02",
            "detail": {"rebased_from": "v1", "password": "hunter2", "reason": EMAIL},
        }  # fmt: skip
        return [row], None

    monkeypatch.setattr(sql_audit, "list_page", list_page)
    r = await client.get("/v1/admin/audit", headers=bearer("admin", TENANT_A))
    assert r.status_code == 200
    d = r.json()["items"][0]["detail"]
    assert d["rebased_from"] == "v1" and d["password"] == "[redacted]"  # noqa: S105
    assert EMAIL not in json.dumps(d)
    m = await client.get("/metrics", headers=bearer("admin", TENANT_A))
    seen = capsys.readouterr()
    blob = seen.out + seen.err + caplog.text + m.text
    assert "hunter2" not in blob and EMAIL not in blob and "rebased_from" not in blob


async def test_detail_defaults_to_empty_when_row_has_none(
    client: httpx.AsyncClient,  # noqa: F811
) -> None:
    r = await client.get("/v1/admin/audit", headers=bearer("auditor", TENANT_A))
    assert r.json()["items"][0]["detail"] == {}


async def test_auditor_gets_entries_without_detail(
    client: httpx.AsyncClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def list_page(conn: Any, *, limit: int, cursor: str | None) -> Any:
        row = {
            "audit_id": 9, "at": NOW, "actor": "u", "action": "x", "target": "t",
            "hash": b"\x02", "detail": {"rebased_from": "v1"},
        }  # fmt: skip
        return [row], None

    monkeypatch.setattr(sql_audit, "list_page", list_page)
    a = await client.get("/v1/admin/audit", headers=bearer("auditor", TENANT_A))
    assert a.status_code == 200
    item = a.json()["items"][0]
    assert item["detail"] == {} and item["seq"] == 9
    d = await client.get("/v1/admin/audit", headers=bearer("admin", TENANT_A))
    assert d.json()["items"][0]["detail"] == {"rebased_from": "v1"}
    for role in ("viewer", "analyst"):
        r = await client.get("/v1/admin/audit", headers=bearer(role, TENANT_A))
        assert r.status_code == 403
    assert (await client.get("/v1/admin/audit")).status_code == 401
