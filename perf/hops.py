"""Step 0 of ADR-0011 (proposed): per-hop timing of the answer-cache-hit path, timing only.

Run: `PERF_DATABASE_URL=postgresql://...perf... uv run python -m perf.hops`
(same throwaway-database rules as `perf.run`; the target database is wiped and reseeded).

Nothing under `src/` changes. The instrumentation lives here and is installed and restored around
the run: it wraps `psycopg.AsyncConnection.connect` (what `rag_platform.adapters._pg.tx` calls) and
puts timing proxies on each connection's `execute`, `commit` and `close`, so the unmodified `tx`
code is what runs. Named hops (labels, chat reads, store, trace write, ...) are wrapped by
replacing module or class attributes and putting the originals back afterwards.

Conditions (each run twice): `idle` one client, `concurrent` 20 clients, `stress` one client while
one busy-loop process per CPU competes for the host. Fake provider only; every request measured
is an answer-cache hit through the real route over an in-process ASGI transport.
"""

import asyncio
import contextvars
import json
import logging
import math
import os
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg
import structlog

from perf.run import build, header, pct, questions
from perf.seed import ROOT, perf_pool, pool_label, prepare, target_dsn

CONDITIONS = ("idle", "concurrent", "stress")
REPEATS, HITS_SINGLE, CLIENTS, PER_CLIENT = 2, 100, 20, 10
SETUP = ("connect", "set_role", "set_tenant")
CONN_HOPS = (*SETUP, "first_query", "other_query", "commit", "close")
NAMED = (
    "load_labels", "get_session", "generation_enabled", "list_messages", "live_version",
    "cache_get", "store_exchange", "trace_write",
)  # fmt: skip
GATE_SHARE, GATE_EXPLAINED = 0.30, 0.5  # ADR-0011 step 0 gate

CURRENT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "hop_rec", default=None
)


# ---------------------------------------------------------------- pure aggregation and gate


def summ(xs: list[float]) -> dict[str, float]:
    if not xs:
        return {"n": 0, "p50": math.nan, "p95": math.nan, "max": math.nan}
    return {
        "n": len(xs), "p50": round(statistics.median(xs), 2),
        "p95": round(pct(xs, 0.95), 2), "max": round(max(xs), 2),
    }  # fmt: skip


def new_record() -> dict[str, Any]:
    return {"sum": {}, "calls": {}, "n_conn": 0}


def add(rec: dict[str, Any], hop: str, ms: float) -> None:
    rec["sum"][hop] = rec["sum"].get(hop, 0.0) + ms
    rec["calls"].setdefault(hop, []).append(ms)


def setup_ms(rec: dict[str, Any]) -> float:
    return sum(rec["sum"].get(h, 0.0) for h in SETUP)


def gate(records: list[dict[str, Any]]) -> dict[str, Any]:
    """ADR-0011 gate over hit requests. Each record needs `e2e_ms` and a `sum` map of hop ms.

    share: median per-request (connect + SET ROLE + tenant GUC) over median end-to-end.
    explained (primary): requests at or above the end-to-end p95 form the tail; the extra setup
    time of the tail (its mean minus the all-request median) over the extra end-to-end time of the
    tail (its mean minus the p50). explained_quantile (secondary): p95 minus p50 of setup over p95
    minus p50 of end-to-end. Met if share >= 0.30 or explained >= 0.5.
    """
    e2e = [r["e2e_ms"] for r in records]
    st = [setup_ms(r) for r in records]
    if not e2e:
        return {"n": 0, "met": False, "reason": "no samples"}
    p50, p95 = statistics.median(e2e), pct(e2e, 0.95)
    tail = [i for i, v in enumerate(e2e) if v >= p95]
    gap = p95 - p50
    tail_gap = statistics.fmean(e2e[i] for i in tail) - p50
    tail_extra = statistics.fmean(st[i] for i in tail) - statistics.median(st)
    q_extra = pct(st, 0.95) - statistics.median(st)
    share = statistics.median(st) / p50 if p50 > 0 else math.nan
    expl = tail_extra / tail_gap if tail_gap > 0 else math.nan
    expl_q = q_extra / gap if gap > 0 else math.nan
    met_a = share >= GATE_SHARE
    met_b = expl >= GATE_EXPLAINED
    return {
        "n": len(e2e), "e2e_p50_ms": round(p50, 2), "e2e_p95_ms": round(p95, 2),
        "gap_ms": round(gap, 2), "tail_n": len(tail),
        "setup_p50_ms": round(statistics.median(st), 2),
        "share_of_p50": round(share, 3), "explained_tail": round(expl, 3),
        "explained_quantile": round(expl_q, 3), "met_share": met_a, "met_explained": met_b,
        "met": met_a or met_b,
    }  # fmt: skip


def hop_table(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Per hop: per-call stats and per-request-sum stats (requests that did not call it count 0)."""
    out: dict[str, Any] = {"e2e": summ([r["e2e_ms"] for r in records])}
    out["setup_sum"] = summ([setup_ms(r) for r in records])
    for hop in (*CONN_HOPS, *NAMED):
        calls = [c for r in records for c in r["calls"].get(hop, [])]
        per_req = [r["sum"].get(hop, 0.0) for r in records]
        out[hop] = {
            "calls_per_request": round(len(calls) / len(records), 2) if records else 0,
            "per_call": summ(calls),
            "per_request": summ(per_req),
        }
    acc = [
        sum(r["sum"].get(h, 0.0) for h in CONN_HOPS) + r["sum"].get("cache_get", 0.0)
        for r in records
    ]
    out["unaccounted"] = summ([r["e2e_ms"] - a for r, a in zip(records, acc, strict=True)])
    out["connections_per_request"] = round(statistics.fmean(r["n_conn"] for r in records), 2)
    return out


# ---------------------------------------------------------------- instrumentation


def _classify(query: Any) -> str:
    text = query if isinstance(query, str) else repr(query)
    if "SET ROLE" in text or "SET LOCAL ROLE" in text:
        return "set_role"
    if "set_config('app.tenant_id'" in text:
        return "set_tenant"
    return "query"


def _timed_async(fn: Callable[..., Any], hop: str) -> Callable[..., Any]:
    async def wrapper(*a: Any, **k: Any) -> Any:
        rec = CURRENT.get()
        if rec is None:
            return await fn(*a, **k)
        t = time.perf_counter()
        try:
            return await fn(*a, **k)
        finally:
            add(rec, hop, (time.perf_counter() - t) * 1000)

    return wrapper


def _instrument_conn(conn: Any, rec: dict[str, Any]) -> None:
    state = {"first_done": False}
    execute = conn.execute

    async def timed_execute(query: Any, *a: Any, **k: Any) -> Any:
        kind = _classify(query)
        if kind == "query":
            kind = "other_query" if state["first_done"] else "first_query"
            state["first_done"] = True
        t = time.perf_counter()
        try:
            return await execute(query, *a, **k)
        finally:
            add(rec, kind, (time.perf_counter() - t) * 1000)

    conn.execute = timed_execute
    conn.commit = (
        _timed_async(conn.commit, "commit") if False else _bind(conn.commit, rec, "commit")
    )
    conn.close = _bind(conn.close, rec, "close")


def _bind(fn: Callable[..., Any], rec: dict[str, Any], hop: str) -> Callable[..., Any]:
    async def wrapper(*a: Any, **k: Any) -> Any:
        t = time.perf_counter()
        try:
            return await fn(*a, **k)
        finally:
            add(rec, hop, (time.perf_counter() - t) * 1000)

    return wrapper


class Patches:
    """Records the raw class or module attribute before replacing it; `restore` puts it back."""

    def __init__(self) -> None:
        self._saved: list[tuple[Any, str, Any]] = []

    def set(self, owner: Any, name: str, value: Any) -> None:
        raw = owner.__dict__[name] if isinstance(owner, type) else getattr(owner, name)
        self._saved.append((owner, name, raw))
        setattr(owner, name, value)

    def restore(self) -> None:
        while self._saved:
            owner, name, raw = self._saved.pop()
            setattr(owner, name, raw)


@contextmanager
def instrumented(
    named: dict[str, tuple[Any, str]] | None = None, pooled: bool = False
) -> Iterator[Patches]:
    """Patch `psycopg.AsyncConnection.connect` (or, with the pool open, the pool checkout and
    return, so `connect` is the checkout time) plus the named hops; always restore."""
    from psycopg_pool import AsyncConnectionPool  # noqa: PLC0415

    p = Patches()
    orig_connect = psycopg.AsyncConnection.connect
    orig_get, orig_put = AsyncConnectionPool.getconn, AsyncConnectionPool.putconn

    async def getconn(self: Any, *a: Any, **k: Any) -> Any:
        rec = CURRENT.get()
        if rec is None:
            return await orig_get(self, *a, **k)
        t = time.perf_counter()
        conn = await orig_get(self, *a, **k)
        add(rec, "connect", (time.perf_counter() - t) * 1000)
        rec["n_conn"] += 1
        _instrument_conn(conn, rec)
        return conn

    async def putconn(self: Any, conn: Any, *a: Any, **k: Any) -> Any:
        for attr in ("execute", "commit", "close"):
            conn.__dict__.pop(attr, None)  # drop the per-request timing proxies
        return await orig_put(self, conn, *a, **k)

    async def connect(*a: Any, **k: Any) -> Any:
        rec = CURRENT.get()
        if rec is None:
            return await orig_connect(*a, **k)
        t = time.perf_counter()
        conn = await orig_connect(*a, **k)
        add(rec, "connect", (time.perf_counter() - t) * 1000)
        rec["n_conn"] += 1
        _instrument_conn(conn, rec)
        return conn

    try:
        if pooled:
            p.set(AsyncConnectionPool, "getconn", getconn)
            p.set(AsyncConnectionPool, "putconn", putconn)
        else:
            p.set(psycopg.AsyncConnection, "connect", staticmethod(connect))
        for hop, (owner, name) in (named or {}).items():
            p.set(owner, name, _timed_async(getattr(owner, name), hop))
        yield p
    finally:
        p.restore()


def named_hops() -> dict[str, tuple[Any, str]]:
    from rag_platform.adapters import sql_access, sql_flags, sql_version_reads  # noqa: PLC0415
    from rag_platform.adapters.sql_traces import SqlTraceWriter  # noqa: PLC0415
    from rag_platform.api import security  # noqa: PLC0415
    from rag_platform.api.routes import chats  # noqa: PLC0415
    from rag_platform.services.answer_cache import AnswerCache  # noqa: PLC0415

    return {
        "load_labels": (security, "load_labels"),
        "get_session": (sql_access, "get_session"),
        "generation_enabled": (sql_flags, "generation_enabled"),
        "list_messages": (sql_access, "list_messages"),
        "live_version": (sql_version_reads, "live_version"),
        "cache_get": (AnswerCache, "get"),
        "store_exchange": (chats, "_store_exchange"),
        "trace_write": (SqlTraceWriter, "write"),
    }


# ---------------------------------------------------------------- the hit-path run


def _sh(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _load() -> dict[str, Any]:
    return {"load_average": [round(x, 2) for x in os.getloadavg()], "uptime": _sh("uptime")}


@contextmanager
def burners(n: int) -> Iterator[None]:
    """Busy-loop child processes that this run started and terminates; nothing else is touched."""
    procs = [
        subprocess.Popen(  # noqa: S603
            [sys.executable, "-I", "-c", "while True: pass"], stdout=subprocess.DEVNULL
        )
        for _ in range(n)
    ]
    try:
        yield
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=10)


async def hit_path(dsn: str) -> Any:
    """Returns `run(condition) -> records` bound to one app with a warm cache source."""
    import httpx  # noqa: PLC0415

    from perf.run import Timings  # noqa: PLC0415
    from rag_platform.api import limits_deps  # noqa: PLC0415
    from rag_platform.api.app import create_app  # noqa: PLC0415
    from rag_platform.api.chat_deps import get_generation_service  # noqa: PLC0415
    from rag_platform.auth.seed import seed as seed_users  # noqa: PLC0415
    from rag_platform.auth.tokens import Principal, issue_token  # noqa: PLC0415
    from rag_platform.domain.kv import MemoryKV, ResilientKV  # noqa: PLC0415
    from rag_platform.services.answer_cache import AnswerCache  # noqa: PLC0415
    from rag_platform.services.request_limits import RequestLimits  # noqa: PLC0415
    from rag_platform.settings import get_settings  # noqa: PLC0415

    get_settings.cache_clear()
    seed_users(dsn)
    svc = build(dsn, Timings())
    app = create_app()
    app.dependency_overrides[get_generation_service] = lambda: svc
    key = get_settings().jwt_signing_key
    qs = questions()
    qs_hit: list[str] = []
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://perf")

    def fresh_state() -> None:
        kv = ResilientKV(MemoryKV(), cooldown_s=60)
        s = (RequestLimits(kv, user_rpm=10**9, tenant_rpm=10**9, daily_token_cap=10**12),
             AnswerCache(kv, 300))  # fmt: skip
        limits_deps._state = lambda: s  # type: ignore[assignment]  # noqa: SLF001

    def headers(n: int) -> dict[str, str]:
        p = Principal(f"u-perf-{n}", "bank-a", frozenset({"viewer"}))
        return {"Authorization": f"Bearer {issue_token(p, key)}"}

    async def one(h: dict[str, str], q: str, record: bool) -> dict[str, Any] | None:
        cid = str((await client.post("/v1/chats", json={}, headers=h)).json()["id"])
        rec = new_record() if record else None
        token = CURRENT.set(rec)
        try:
            t = time.perf_counter()
            r = await client.post(f"/v1/chats/{cid}/messages", json={"content": q}, headers=h)
            e2e = (time.perf_counter() - t) * 1000
        finally:
            CURRENT.reset(token)
        if r.status_code != 200 or r.json().get("cache") != "hit":
            raise RuntimeError(f"not a cache hit: {r.status_code} {r.text[:120]}")
        if rec is None:
            return None
        rec["e2e_ms"] = e2e
        return rec

    async def run(condition: str) -> list[dict[str, Any]]:
        fresh_state()
        h0 = headers(0)
        for q in qs:  # populate the cache (misses), unrecorded
            cid = str((await client.post("/v1/chats", json={}, headers=h0)).json()["id"])
            await client.post(f"/v1/chats/{cid}/messages", json={"content": q}, headers=h0)
        cacheable: list[str] = []  # refusals and the like are not cached; keep real hits only
        for q in qs:
            cid = str((await client.post("/v1/chats", json={}, headers=h0)).json()["id"])
            r = await client.post(f"/v1/chats/{cid}/messages", json={"content": q}, headers=h0)
            if r.status_code == 200 and r.json().get("cache") == "hit":
                cacheable.append(q)
        if not cacheable:
            raise RuntimeError("no cacheable question produced a hit")
        qs_hit[:] = cacheable
        for q in cacheable[:3]:  # warm the hit path
            await one(h0, q, False)
        out: list[dict[str, Any]] = []
        if condition == "concurrent":

            async def worker(w: int) -> None:
                h = headers(w + 1)
                for j in range(PER_CLIENT):
                    rec = await one(h, qs_hit[(w * PER_CLIENT + j) % len(qs_hit)], True)
                    if rec:
                        out.append(rec)

            await asyncio.gather(*(worker(w) for w in range(CLIENTS)))
        else:
            for i in range(HITS_SINGLE):
                rec = await one(h0, qs_hit[i % len(qs_hit)], True)
                if rec:
                    out.append(rec)
        return out

    return run


async def measure(dsn: str) -> dict[str, Any]:
    sizes = prepare(dsn)
    hdr = header(dsn, sizes)
    hdr["uptime_at_start"] = _sh("uptime")
    run = await hit_path(dsn)
    use_pool = await perf_pool(dsn)
    hdr["db_pool"] = pool_label()
    runs: list[dict[str, Any]] = []
    with instrumented(named_hops(), pooled=use_pool):
        for rep in (1, 2):
            for cond in CONDITIONS:
                start = _load()
                if cond == "stress":
                    with burners(os.cpu_count() or 4):
                        records = await run(cond)
                else:
                    records = await run(cond)
                end = _load()
                runs.append({
                    "condition": cond, "repeat": rep, "load_at_start": start,
                    "load_at_end": end, "hops": hop_table(records), "gate": gate(records),
                    "_records": records,
                })  # fmt: skip
    from rag_platform.adapters._pg import close_pools  # noqa: PLC0415

    await close_pools()
    pooled: dict[str, Any] = {}
    for cond in CONDITIONS:
        recs = [r for x in runs if x["condition"] == cond for r in x["_records"]]
        pooled[cond] = {"hops": hop_table(recs), "gate": gate(recs)}
    for x in runs:
        del x["_records"]
    hdr["uptime_at_end"] = _sh("uptime")
    hdr["method"] = {
        "hits_single": HITS_SINGLE, "clients": CLIENTS, "per_client": PER_CLIENT,
        "repeats": REPEATS, "stress": "one busy-loop process per CPU, single client",
    }  # fmt: skip
    return {"header": hdr, "runs": runs, "pooled": pooled}


# ---------------------------------------------------------------- report


def _f(x: float) -> str:
    return "-" if isinstance(x, float) and math.isnan(x) else f"{x:g}"


def _row(name: str, h: dict[str, Any]) -> str:
    c, r = h["per_call"], h["per_request"]
    return (f"| {name} | {h['calls_per_request']:g} | {_f(c['p50'])} / {_f(c['p95'])} / "
            f"{_f(c['max'])} | {_f(r['p50'])} / {_f(r['p95'])} / {_f(r['max'])} |")  # fmt: skip


def _table(hops: dict[str, Any]) -> list[str]:
    e, s = hops["e2e"], hops["setup_sum"]
    lines = [
        "| hop | calls per request | per call p50 / p95 / max ms "
        "| per request p50 / p95 / max ms |",
        "| --- | --- | --- | --- |",
    ]
    lines += [_row(h, hops[h]) for h in (*CONN_HOPS, *NAMED)]
    lines += [
        f"| connect + SET ROLE + GUC (sum) | | | "
        f"{_f(s['p50'])} / {_f(s['p95'])} / {_f(s['max'])} |",
        f"| unaccounted (JWT, middleware, serialisation, loop wait) | | | "
        f"{_f(hops['unaccounted']['p50'])} / {_f(hops['unaccounted']['p95'])} / "
        f"{_f(hops['unaccounted']['max'])} |",
        f"| end to end | | | {_f(e['p50'])} / {_f(e['p95'])} / {_f(e['max'])} |",
    ]
    return lines


def _gate_line(g: dict[str, Any]) -> str:
    if not g.get("n"):
        return "no samples"
    return (
        f"n={g['n']}, e2e p50 {g['e2e_p50_ms']} ms, p95 {g['e2e_p95_ms']} ms "
        f"(gap {g['gap_ms']} ms); "
        f"setup p50 {g['setup_p50_ms']} ms = {g['share_of_p50']:.1%} of hit p50 "
        f"(gate >= 30%: {'met' if g['met_share'] else 'not met'}); "
        f"explained share of the p50-to-p95 gap {g['explained_tail']:.1%} by the tail "
        f"measure, {g['explained_quantile']:.1%} by the quantile measure "
        f"(gate >= 50% on the tail measure: {'met' if g['met_explained'] else 'not met'}); "
        f"gate overall: {'MET' if g['met'] else 'NOT MET'}"
    )


def markdown(res: dict[str, Any]) -> str:
    h = res["header"]
    L = [
        "# Hop timing of the cache-hit path (ADR-0011 step 0)",
        "",
        "Timing only, no change under `src/`. Generated by `uv run python -m perf.hops`. Fake "
        "provider only, in-process ASGI transport, answer-cache hits through the real route; "
        "no real-model numbers. Setup = `connect` + `SET ROLE` + the tenant `set_config`, summed "
        "over the (usually two) connections of a request.",
        "",
        f"- Date (UTC): {h['date_utc']}; machine: {h['machine']}; OS: {h['os']}",
        f"- Docker memory: {h['docker_memory_gib']} GiB; Postgres: {h['postgres']}",
        f"- DB connection pool: {h.get('db_pool', 'n/a')}",
        f"- Host load is not controlled: `uptime` at start: {h['uptime_at_start']}",
        f"- `uptime` at end: {h['uptime_at_end']}",
        f"- Method: {json.dumps(h['method'])}",
        "",
        "## Gate (ADR-0011 step 0), pooled over the two runs of each condition",
        "",
    ]
    for cond in CONDITIONS:
        L.append(f"- {cond}: {_gate_line(res['pooled'][cond]['gate'])}")
    L += ["", "## Per run", ""]
    for x in res["runs"]:
        L += [
            f"### {x['condition']}, run {x['repeat']}",
            "",
            f"Load average (1/5/15 min) at start {x['load_at_start']['load_average']}, at end "
            f"{x['load_at_end']['load_average']}. `uptime` start: {x['load_at_start']['uptime']}; "
            f"end: {x['load_at_end']['uptime']}",
            "",
            *_table(x["hops"]),
            "",
            f"Gate: {_gate_line(x['gate'])}",
            "",
        ]
    L += ["## Pooled per condition", ""]
    for cond in CONDITIONS:
        L += [f"### {cond}", "", *_table(res["pooled"][cond]["hops"]), ""]
    return "\n".join(L)


async def main() -> int:
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    dsn = target_dsn()
    res = await measure(dsn)
    res["header"]["date_utc"] = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
    out = ROOT / "docs" / "perf"
    out.mkdir(parents=True, exist_ok=True)
    (out / "hops.json").write_text(json.dumps(res, indent=1, sort_keys=True) + "\n")
    (out / "hops.md").write_text(markdown(res), encoding="utf-8")
    for cond in CONDITIONS:
        print(f"{cond}: {_gate_line(res['pooled'][cond]['gate'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
