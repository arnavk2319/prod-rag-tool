"""ADR-0010 adversarial probes: forged/spoofed/oversized messages, secrets, crash and boot guard."""

import asyncio
import json
import runpy
from pathlib import Path
from typing import Any

import pytest

from rag_platform.adapters.redis_privileged_rpc import (
    ALIVE_KEY,
    REPLY_TTL_S,
    PrivilegedClient,
    PrivilegedServer,
)
from rag_platform.domain import privileged_ops as po
from rag_platform.domain.errors import AppError, UpstreamTimeout, UpstreamUnavailable
from rag_platform.worker.privileged import owner_dsn_from_env
from tests.privileged_fakes import FakeRedis

KEY = "k" * 32
NOW = 1_800_000_000
DSN = "postgresql://rag_owner:Sup3rS3cret@db/x"
SQLI = "iv'; SELECT pg_sleep(9);--"


def _server(r: FakeRedis, handlers: dict[str, Any]) -> PrivilegedServer:
    return PrivilegedServer(r, KEY, handlers, clock=lambda: NOW)  # type: ignore[arg-type]


def _client(r: FakeRedis) -> PrivilegedClient:
    return PrivilegedClient(r, KEY, timeout_s=1, clock=lambda: NOW)  # type: ignore[arg-type]


def _body(op: str = po.OP_VERIFY, **kw: Any) -> dict[str, Any]:
    req, _ = po.new_request(KEY, op, actor="a", tenant_id="t", now=NOW, **kw)
    return req.model_dump()


async def _ok(_: po.PrivilegedRequest) -> dict[str, object]:
    return {"ok": 1}


# ---- request validation ----------------------------------------------------------------------


@pytest.mark.parametrize("sig", ["", "0" * 64, "A" * 64, None, 5, ["x"]])
def test_forged_or_odd_signature_values_are_rejected(sig: Any) -> None:
    raw = json.dumps({"body": _body(), "sig": sig})
    with pytest.raises(po.Rejected):
        po.validate_request(KEY, raw, now=NOW)


def test_missing_signature_and_body_keys_are_rejected() -> None:
    for raw in (json.dumps({"body": _body()}), json.dumps({"sig": "x"})):
        with pytest.raises(po.Rejected, match="malformed"):
            po.validate_request(KEY, raw, now=NOW)


def test_signature_does_not_transfer_to_a_different_op() -> None:
    body = _body(po.OP_MEASURE, index_version="iv-1")
    env = json.loads(po.envelope(KEY, body))
    env["body"] = {**body, "op": po.OP_RETAIN, "keep": 1}
    with pytest.raises(po.Rejected, match="bad_signature"):
        po.validate_request(KEY, json.dumps(env), now=NOW)


@pytest.mark.parametrize(
    "extra",
    [{"sql": "x"}, {"dsn": DSN}, {"nested": {"a": {"b": [1]}}}, {"big": "x" * 10**6}],
)
def test_extra_nested_or_oversized_fields_are_rejected_even_when_signed(
    extra: dict[str, Any],
) -> None:
    raw = po.envelope(KEY, {**_body(), **extra})
    with pytest.raises(po.Rejected, match="malformed|too_large"):
        po.validate_request(KEY, raw, now=NOW)


@pytest.mark.parametrize("field", ["index_version", "keep", "job_id"])
def test_nested_values_in_scalar_fields_are_rejected(field: str) -> None:
    raw = po.envelope(KEY, {**_body(po.OP_MEASURE, index_version="iv"), field: {"$ne": 1}})
    with pytest.raises(po.Rejected):
        po.validate_request(KEY, raw, now=NOW)


@pytest.mark.parametrize(
    "v", [SQLI, "iv 1", "iv/../x", "iv\x00", "é", "x" * 65, "a;b", "' OR '1'='1"]
)
@pytest.mark.parametrize("op", [po.OP_MEASURE, po.OP_PARTITION])
def test_injection_like_version_strings_are_rejected(op: str, v: str) -> None:
    raw = po.envelope(KEY, _body(op, index_version=v))
    with pytest.raises(po.Rejected, match="bad_version"):
        po.validate_request(KEY, raw, now=NOW)


@pytest.mark.parametrize("keep", [0, -1, 21, 10**12, 2**63])
def test_retain_unbounded_or_zero_ranges_are_rejected(keep: int) -> None:
    raw = po.envelope(KEY, _body(po.OP_RETAIN, keep=keep))
    with pytest.raises(po.Rejected, match="bad_keep"):
        po.validate_request(KEY, raw, now=NOW)


def test_retain_without_keep_and_verify_with_a_range_are_rejected() -> None:
    with pytest.raises(po.Rejected, match="bad_keep"):
        po.validate_request(KEY, po.envelope(KEY, _body(po.OP_RETAIN)), now=NOW)
    # audit.verify takes no range: a caller cannot ask for a huge or arbitrary window
    raw = po.envelope(KEY, {**_body(po.OP_VERIFY), "from_seq": 0, "to_seq": 10**12})
    with pytest.raises(po.Rejected, match="malformed"):
        po.validate_request(KEY, raw, now=NOW)


def test_timestamp_edges() -> None:
    def check(iat: int, exp: int) -> None:
        raw = po.envelope(KEY, {**_body(), "iat": iat, "exp": exp})
        po.validate_request(KEY, raw, now=NOW)

    check(NOW, NOW + 30)
    check(NOW + po.CLOCK_SKEW_S, NOW + po.CLOCK_SKEW_S + 30)  # at the skew limit
    check(NOW - 30, NOW)  # exp == now is still valid
    for iat, exp in [
        (NOW + po.CLOCK_SKEW_S + 1, NOW + 40),  # future-dated
        (NOW - 31, NOW - 1),  # expired by 1s
        (NOW, NOW + 31),  # lifetime too long
    ]:
        with pytest.raises(po.Rejected, match="expired"):
            check(iat, exp)


@pytest.mark.parametrize("bad", ["9999999999", 1e12, None, [1]])
def test_odd_timestamp_types_do_not_bypass_expiry(bad: Any) -> None:
    raw = po.envelope(KEY, {**_body(), "exp": bad})
    with pytest.raises(po.Rejected):
        po.validate_request(KEY, raw, now=NOW)


# ---- replies ---------------------------------------------------------------------------------


def test_reply_spoofing_other_job_extra_fields_and_bad_code_are_rejected() -> None:
    mine = "a" * 32
    other = po.reply_envelope(KEY, po.PrivilegedReply(job_id="b" * 32, ok=True, result={}))
    with pytest.raises(po.Rejected, match="wrong_job"):
        po.open_reply(KEY, other, mine)
    extra = po.envelope(KEY, {"job_id": mine, "ok": True, "result": {}, "admin": True})
    with pytest.raises(po.Rejected, match="malformed"):
        po.open_reply(KEY, extra, mine)
    bad_code = po.envelope(KEY, {"job_id": mine, "ok": False, "code": "root"})
    with pytest.raises(po.Rejected, match="malformed"):
        po.open_reply(KEY, bad_code, mine)
    with pytest.raises(po.Rejected, match="bad_signature"):
        po.open_reply("z" * 32, other, "b" * 32)


async def test_client_never_returns_a_signed_reply_for_another_job() -> None:
    stale = po.reply_envelope(KEY, po.PrivilegedReply(job_id="old", ok=True, result={"x": 1}))

    class Spoof(FakeRedis):
        async def blpop(self, keys: list[str], timeout: float = 0) -> tuple[str, str]:  # noqa: ASYNC109
            return keys[0], stale

    s = Spoof()
    s.kv[ALIVE_KEY] = "1"
    with pytest.raises(UpstreamUnavailable, match="invalid reply"):
        await _client(s).call(po.OP_VERIFY)


async def test_replies_signed_with_another_key_are_never_produced_or_trusted() -> None:
    r = FakeRedis()
    r.kv[ALIVE_KEY] = "1"
    srv = PrivilegedServer(r, "other" * 8, {po.OP_VERIFY: _ok}, clock=lambda: NOW)  # type: ignore[arg-type]
    task = asyncio.create_task(_client(r).call(po.OP_VERIFY))
    await asyncio.sleep(0)
    await srv.run_once(0)  # dropped: wrong key, so no reply ever arrives
    with pytest.raises(UpstreamTimeout):
        await task


# ---- server behaviour ------------------------------------------------------------------------


async def test_allowed_op_with_no_wired_handler_is_a_coded_reply_not_a_crash() -> None:
    r = FakeRedis()
    r.inject(po.envelope(KEY, _body(po.OP_VERIFY)))
    await _server(r, {}).run_once(0)
    assert len(r.acked) == 1
    (raw,) = next(iter(r.lists.values()))
    assert po.open_envelope(KEY, raw)["code"] == "dependency_unavailable"


async def test_concurrent_identical_ops_each_get_a_reply_and_state_is_consistent() -> None:
    r = FakeRedis()
    state: dict[str, Any] = {"runs": 0, "partitions": set()}

    async def part(req: po.PrivilegedRequest) -> dict[str, object]:
        state["runs"] += 1
        state["partitions"].add(req.index_version)  # idempotent set semantics
        return {"index_version": req.index_version}

    srv = _server(r, {po.OP_PARTITION: part})
    await srv.beat()
    calls = [
        asyncio.create_task(_client(r).call(po.OP_PARTITION, index_version="iv-1"))
        for _ in range(2)
    ]
    await asyncio.sleep(0)
    await srv.run_once(0)
    await srv.run_once(0)
    assert await asyncio.gather(*calls) == [{"index_version": "iv-1"}] * 2
    assert state["partitions"] == {"iv-1"} and state["runs"] == 2


async def test_cancelled_handler_mid_op_acks_the_job_and_next_call_still_works() -> None:
    r = FakeRedis()
    n = {"c": 0}

    async def flaky(_: po.PrivilegedRequest) -> dict[str, object]:
        n["c"] += 1
        if n["c"] == 1:
            raise asyncio.CancelledError  # stands in for the process dying mid-operation
        return {"ok": 1}

    srv = _server(r, {po.OP_VERIFY: flaky})
    await srv.beat()
    t1 = asyncio.create_task(_client(r).call(po.OP_VERIFY))
    await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await srv.run_once(0)
    assert len(r.acked) == 1  # no poison job redelivered forever
    with pytest.raises(UpstreamTimeout):
        await t1  # the caller gets 504, never a fake success
    t2 = asyncio.create_task(_client(r).call(po.OP_VERIFY))
    await asyncio.sleep(0)
    await srv.run_once(0)
    assert await t2 == {"ok": 1}


async def test_reply_key_gets_a_ttl() -> None:
    expiries: dict[str, int] = {}

    class R(FakeRedis):
        async def expire(self, key: str, seconds: int) -> bool:
            expiries[key] = seconds
            return True

    r = R()
    r.inject(po.envelope(KEY, _body()))
    await _server(r, {po.OP_VERIFY: _ok}).run_once(0)
    (key,) = r.lists
    assert expiries[key] == REPLY_TTL_S and 0 < REPLY_TTL_S <= 120


async def test_secrets_never_appear_on_the_wire_in_client_errors_or_logs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    r = FakeRedis()

    async def leaky(_: po.PrivilegedRequest) -> dict[str, object]:
        raise RuntimeError("connection failed")

    srv = _server(r, {po.OP_VERIFY: leaky})
    await srv.beat()
    task = asyncio.create_task(_client(r).call(po.OP_VERIFY))
    await asyncio.sleep(0)
    await srv.run_once(0)
    with pytest.raises(AppError) as e:
        await task
    wire = json.dumps(r.stream) + json.dumps(r.lists)
    assert KEY not in wire and KEY not in str(e.value)
    r.inject(po.envelope("evil" * 8, {**_body(), "dsn": DSN}))
    await srv.run_once(0)
    out = capsys.readouterr()
    text = out.out + out.err
    assert KEY not in text and "evil" * 8 not in text and "Sup3rS3cret" not in text


async def test_handler_exception_text_is_not_sent_to_the_requester() -> None:
    r = FakeRedis()

    async def leaky(_: po.PrivilegedRequest) -> dict[str, object]:
        raise RuntimeError(f"connection to {DSN} failed")

    srv = _server(r, {po.OP_VERIFY: leaky})
    await srv.beat()
    task = asyncio.create_task(_client(r).call(po.OP_VERIFY))
    await asyncio.sleep(0)
    await srv.run_once(0)
    with pytest.raises(AppError) as e:
        await task
    assert "Sup3rS3cret" not in str(e.value) + json.dumps(r.lists)


async def test_unconfigured_key_fails_closed_before_touching_redis() -> None:
    r = FakeRedis()
    r.down = True  # would raise RedisError if touched; expect the config error instead
    with pytest.raises(UpstreamUnavailable, match="not configured"):
        await PrivilegedClient(r, "", clock=lambda: NOW).call(po.OP_VERIFY)  # type: ignore[arg-type]


def test_owner_dsn_file_errors_do_not_echo_the_dsn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL_FILE", raising=False)
    with pytest.raises(RuntimeError, match="not set"):
        owner_dsn_from_env()
    f = tmp_path / "dsn"
    f.write_text("  \n")
    monkeypatch.setenv("DATABASE_ADMIN_URL_FILE", str(f))
    with pytest.raises(RuntimeError, match="empty"):
        owner_dsn_from_env()
    f.write_text(DSN + "\n")
    assert owner_dsn_from_env() == DSN  # trimmed


# ---- boot guard (defect) ---------------------------------------------------------------------


@pytest.mark.parametrize("hmac_key", ["dev-only-admin-hmac-key", "", "short-key"])
def test_prod_boot_refuses_dev_default_or_missing_hmac_key(
    monkeypatch: pytest.MonkeyPatch, hmac_key: str
) -> None:
    from rag_platform.api.app import create_app
    from rag_platform.ingest_settings import get_ingest_settings
    from rag_platform.settings import get_settings

    env = {
        "APP_ENV": "prod",
        "PROVIDER": "real",
        "JWT_SIGNING_KEY": "k" * 40,
        "DATABASE_URL": "postgresql+psycopg://rag:s3cure-Xy9zQ@db:5432/rag",
        "SEED_USER_PASSWORD": "a-long-unique-seed-password",
        "ADMIN_JOB_HMAC_KEY": hmac_key,
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    get_ingest_settings.cache_clear()
    try:
        with pytest.raises((RuntimeError, ValueError)):
            create_app()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        get_ingest_settings.cache_clear()


# ---- scripts ---------------------------------------------------------------------------------


def test_demo_failing_step_is_a_fail_line_and_main_returns_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = runpy.run_path("scripts/demo.py", run_name="demo_under_test")
    g = mod["main"].__globals__
    g["login"] = lambda user: "tok"

    def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("api down")

    g["call"] = down
    g["ask"] = down
    g["versions"] = down
    assert mod["main"]() == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "PASS  1" not in out


@pytest.mark.parametrize("op", [po.OP_MEASURE, po.OP_PARTITION])
def test_version_with_trailing_newline_is_rejected(op: str) -> None:
    raw = po.envelope(KEY, _body(op, index_version="iv-1\n"))
    with pytest.raises(po.Rejected, match="bad_version"):
        po.validate_request(KEY, raw, now=NOW)
