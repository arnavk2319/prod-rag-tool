"""ADR-0010: signing, expiry, allow-list and argument bounds of privileged requests."""

import json

import pytest

from rag_platform.domain import privileged_ops as po

KEY = "k" * 32
NOW = 1_800_000_000


def _req(op: str = po.OP_MEASURE, **kw: object) -> tuple[po.PrivilegedRequest, str]:
    kw.setdefault("index_version", "iv-abc")
    return po.new_request(KEY, op, actor="api", tenant_id="platform", now=NOW, **kw)  # type: ignore[arg-type]


def test_round_trip_validates() -> None:
    req, raw = _req()
    assert po.validate_request(KEY, raw, now=NOW + 5).job_id == req.job_id


def test_tampered_body_and_wrong_key_are_rejected() -> None:
    _, raw = _req()
    env = json.loads(raw)
    env["body"]["index_version"] = "iv-other"
    with pytest.raises(po.Rejected, match="bad_signature"):
        po.validate_request(KEY, json.dumps(env), now=NOW)
    with pytest.raises(po.Rejected, match="bad_signature"):
        po.validate_request("x" * 32, raw, now=NOW)
    with pytest.raises(po.Rejected, match="bad_signature"):
        po.validate_request("", raw, now=NOW)  # an empty key never validates


@pytest.mark.parametrize("raw", ["", "not json", "{}", '{"body": 1, "sig": "x"}', "[1]"])
def test_malformed_is_rejected(raw: str) -> None:
    with pytest.raises(po.Rejected):
        po.validate_request(KEY, raw, now=NOW)


def test_expired_and_future_dated_are_rejected() -> None:
    _, raw = _req()
    with pytest.raises(po.Rejected, match="expired"):
        po.validate_request(KEY, raw, now=NOW + po.REQUEST_TTL_S + 1)
    with pytest.raises(po.Rejected, match="expired"):
        po.validate_request(KEY, raw, now=NOW - po.CLOCK_SKEW_S - 1)


def test_long_lived_job_is_rejected() -> None:
    body = {**_req()[0].model_dump(), "exp": NOW + 3600}
    with pytest.raises(po.Rejected, match="expired"):
        po.validate_request(KEY, po.envelope(KEY, body), now=NOW)


def test_unknown_op_and_extra_fields_are_rejected() -> None:
    body = {**_req()[0].model_dump(), "op": "sql.run"}
    with pytest.raises(po.Rejected, match="unknown_op"):
        po.validate_request(KEY, po.envelope(KEY, body), now=NOW)
    body = {**_req()[0].model_dump(), "statement": "select 1"}
    with pytest.raises(po.Rejected, match="malformed"):
        po.validate_request(KEY, po.envelope(KEY, body), now=NOW)


@pytest.mark.parametrize(
    "v",
    [
        "",
        "../etc/passwd",
        "iv x",
        "iv;x",
        "a" * 65,
        "iv/../x",
        "é",
        "iv-1\n",
        "\niv-1",
        " iv-1",
        "iv-1 ",
        "iv-1\t",
        "iv-1\r\n",
        "iv-1\x00",
        "iv-\u0661",
        "iv-１",
        "iv\u200b-1",
    ],
)
def test_path_like_or_odd_version_is_rejected(v: str) -> None:
    for op in (po.OP_MEASURE, po.OP_PARTITION):
        _, raw = _req(op, index_version=v)
        with pytest.raises(po.Rejected, match="bad_version"):
            po.validate_request(KEY, raw, now=NOW)


def test_missing_version_is_rejected() -> None:
    _, raw = po.new_request(KEY, po.OP_PARTITION, actor="a", tenant_id="t", now=NOW)
    with pytest.raises(po.Rejected, match="bad_version"):
        po.validate_request(KEY, raw, now=NOW)


@pytest.mark.parametrize(
    ("keep", "ok"), [(None, False), (0, False), (1, True), (20, True), (21, False), (-3, False)]
)
def test_retain_keep_bounds(keep: int | None, ok: bool) -> None:
    _, raw = po.new_request(KEY, po.OP_RETAIN, actor="a", tenant_id="t", now=NOW, keep=keep)
    if ok:
        assert po.validate_request(KEY, raw, now=NOW).keep == keep
    else:
        with pytest.raises(po.Rejected, match="bad_keep"):
            po.validate_request(KEY, raw, now=NOW)


def test_reply_must_be_signed_and_bound_to_its_job() -> None:
    reply = po.PrivilegedReply(job_id="j1", ok=True, result={"n": 1})
    raw = po.reply_envelope(KEY, reply)
    assert po.open_reply(KEY, raw, "j1").result == {"n": 1}
    with pytest.raises(po.Rejected, match="wrong_job"):
        po.open_reply(KEY, raw, "j2")
    with pytest.raises(po.Rejected, match="bad_signature"):
        po.open_reply("z" * 32, raw, "j1")


def test_payload_carries_no_credential_fields() -> None:
    fields = set(po.PrivilegedRequest.model_fields)
    assert not {f for f in fields if "dsn" in f or "password" in f or "url" in f}


def test_hmac_key_problem_for_empty_default_short_and_valid_keys() -> None:
    assert "must be set" in str(po.hmac_key_problem(""))
    assert "dev default" in str(po.hmac_key_problem(po.DEV_HMAC_KEY))
    assert "at least" in str(po.hmac_key_problem("short"))
    assert po.hmac_key_problem("k" * 32) is None
    assert "k" * 5 not in str(po.hmac_key_problem("kkkkk"))  # the key is never echoed


def test_boot_guard_checks_the_key_only_in_prod() -> None:
    from rag_platform.auth.boot_guard import assert_safe_to_boot
    from rag_platform.settings import Settings

    dev = Settings()
    assert_safe_to_boot(dev, {"ADMIN_JOB_HMAC_KEY": ""})  # dev and test boots are unaffected
    prod = Settings(
        app_env="prod", provider="real", jwt_signing_key="j" * 40,
        database_url="postgresql+psycopg://rag:s3cure-Xy9zQ@db:5432/rag",
        redis_url="redis://:r3dis-Kp8wLm@cache:6379/0",
    )  # fmt: skip
    base = {"SEED_USER_PASSWORD": "a-long-unique-seed-password"}
    for bad in ("", po.DEV_HMAC_KEY, "short"):
        with pytest.raises(RuntimeError, match="ADMIN_JOB_HMAC_KEY"):
            assert_safe_to_boot(prod, {**base, "ADMIN_JOB_HMAC_KEY": bad})
    assert_safe_to_boot(prod, {**base, "ADMIN_JOB_HMAC_KEY": "k" * 32})


def test_a_signed_request_is_not_a_reply_and_a_reply_is_not_a_request() -> None:
    req, raw = _req()
    with pytest.raises(po.Rejected):
        po.open_reply(KEY, raw, req.job_id)  # request body replayed as a reply
    rep = po.reply_envelope(KEY, po.PrivilegedReply(job_id="j1", ok=True, result={}))
    with pytest.raises(po.Rejected):
        po.validate_request(KEY, rep, now=NOW)  # reply body replayed as a request
    forged = po.envelope(KEY, {**req.model_dump(), "t": "rep"})
    with pytest.raises(po.Rejected):
        po.validate_request(KEY, forged, now=NOW)


def test_oversized_raw_message_is_rejected_before_parsing() -> None:
    big = po.envelope(KEY, {**_req()[0].model_dump(), "pad": "x" * po.MAX_RAW_BYTES})
    with pytest.raises(po.Rejected, match="too_large"):
        po.validate_request(KEY, big, now=NOW)


@pytest.mark.parametrize("field", ["job_id", "tenant_id", "actor"])
@pytest.mark.parametrize("value", ["x" * 65, "", "a b", "a;b", "a\n", "é", "../x"])
def test_ids_have_pattern_and_length_limits(field: str, value: str) -> None:
    body = {**_req()[0].model_dump(), field: value}
    with pytest.raises(po.Rejected, match="malformed"):
        po.validate_request(KEY, po.envelope(KEY, body), now=NOW)
