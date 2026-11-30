"""`uv run python -m perf.run`: measure the pipeline on a throwaway local Postgres.

Scope: everything except real model generation. The chain is the deterministic `fake-extractive`
tier (and a mock provider for the token and fallback probes), the database is real Postgres with
pgvector, the embedder is the hash embedder and the reranker the lexical one. Real-model rows are
written as pending (T-022 measurements are parked); nothing is estimated.

Outputs: docs/perf/results.md, docs/perf/results.json and the measured table inside docs/slo.md.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import platform
import re
import statistics
import subprocess
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import psycopg
import structlog
from psycopg.rows import dict_row

from perf.measure import HIT_ITERATIONS, HIT_WARMUP, host_load, load_warning, sample
from perf.seed import EMB, ROOT, perf_pool, pool_label, prepare, target_dsn
from perf.slo import SLO_PATH, thresholds

ROUNDS, CONCURRENCY, PER_WORKER, FOLLOWUPS = 4, 20, 5, 20
PENDING = "pending: T-022 measurements"
NOSLEEP_FAIL_EVERY = 5


def pct(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return s[max(math.ceil(q * len(s)) - 1, 0)] if s else float("nan")


def stat(xs: list[float]) -> dict[str, float]:
    return {"n": len(xs), "p50": round(statistics.median(xs), 2) if xs else float("nan"),
            "p95": round(pct(xs, 0.95), 2)}  # fmt: skip


class Timings:
    """Float-millisecond samples from thin proxies around the real embedder/source/reranker."""

    def __init__(self) -> None:
        self.embed: list[float] = []
        self.sql: list[float] = []
        self.rerank: list[float] = []

    def clear(self) -> None:
        for xs in (self.embed, self.sql, self.rerank):
            xs.clear()


def build(dsn: str, timings: Timings, extra_chain: bool = False) -> Any:
    """The real GenerationService over real retrieval; only the model tier is fake or mock."""
    from rag_platform.adapters.embedders import LexicalReranker  # noqa: PLC0415
    from rag_platform.adapters.sql_retrieval import SqlHybridSearch  # noqa: PLC0415
    from rag_platform.adapters.sql_traces import SqlTraceWriter  # noqa: PLC0415
    from rag_platform.generation_settings import GenerationSettings  # noqa: PLC0415
    from rag_platform.llm import ChainConfig, LLMClient, MockProvider  # noqa: PLC0415
    from rag_platform.services.generation.service import GenerationService  # noqa: PLC0415
    from rag_platform.services.retrieval.service import (  # noqa: PLC0415
        RetrievalConfig,
        RetrievalService,
    )

    conf = RetrievalConfig(min_score=0.2)
    source, rr = SqlHybridSearch(dsn, conf), LexicalReranker()

    class Src:
        async def fetch(self, *a: Any, **k: Any) -> Any:
            t = time.perf_counter()
            try:
                return await source.fetch(*a, **k)
            finally:
                timings.sql.append((time.perf_counter() - t) * 1000)

    class Emb:
        model_id = EMB.model_id

        async def embed_query(self, text: str) -> Any:
            t = time.perf_counter()
            try:
                return await EMB.embed_query(text)
            finally:
                timings.embed.append((time.perf_counter() - t) * 1000)

    class Rr:
        async def rerank(self, q: str, cands: Any) -> Any:
            t = time.perf_counter()
            try:
                return await rr.rerank(q, cands)
            finally:
                timings.rerank.append((time.perf_counter() - t) * 1000)

    class _Clock:
        def now(self) -> datetime:
            return datetime.now(UTC)

    retrieval = RetrievalService(Src(), Emb(), Rr(), _Clock(), conf)  # type: ignore[arg-type]
    chain = ChainConfig.model_validate(
        {"models": [{"name": "fake-extractive", "kind": "fake-extractive"}]}
    )
    return GenerationService(
        retrieval,
        LLMClient(chain, MockProvider()),
        settings=GenerationSettings(generation_enabled=True, retrieval_only=False),
        guard_settings=None,
        traces=SqlTraceWriter(dsn),
    )


def questions() -> list[str]:
    d = json.loads((ROOT / "evals" / "golden" / "smoke.yaml").read_text(encoding="utf-8"))
    return [c["question"] for c in d["cases"] if c["tenant"] == "acme" and c["role"] == "employee"]


def traces(dsn: str, ids: list[str]) -> list[dict[str, Any]]:
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        rows = c.execute(
            "SELECT cache, outcome, tokens, latency_ms, llm FROM request_traces "
            "WHERE llm->>'trace_id' = ANY(%s)",
            (ids,),
        ).fetchall()
    return rows  # type: ignore[return-value]


def stages(rows: list[dict[str, Any]], cache: str) -> dict[str, dict[str, float]]:
    out: dict[str, list[float]] = {}
    for r in rows:
        if r["cache"] == cache:
            for k, v in r["latency_ms"].items():
                out.setdefault(k, []).append(float(v))
    return {k: stat(v) for k, v in out.items()}


async def http_phase(dsn: str, timings: Timings) -> dict[str, Any]:
    from rag_platform.api import limits_deps  # noqa: PLC0415
    from rag_platform.api.app import create_app  # noqa: PLC0415
    from rag_platform.api.chat_deps import get_generation_service  # noqa: PLC0415
    from rag_platform.auth.seed import seed as seed_users  # noqa: PLC0415
    from rag_platform.auth.tokens import Principal, issue_token  # noqa: PLC0415
    from rag_platform.domain.kv import MemoryKV, ResilientKV  # noqa: PLC0415
    from rag_platform.services.answer_cache import AnswerCache  # noqa: PLC0415
    from rag_platform.services.generation import service as gen  # noqa: PLC0415
    from rag_platform.services.request_limits import RequestLimits  # noqa: PLC0415
    from rag_platform.settings import get_settings  # noqa: PLC0415

    # float-millisecond stage timings in the traces (the service rounds to int ms)
    gen._ms = lambda t0: (time.perf_counter() - t0) * 1000  # type: ignore[assignment,return-value]  # noqa: SLF001
    get_settings.cache_clear()
    seed_users(dsn)
    svc = build(dsn, timings)
    app = create_app()
    app.dependency_overrides[get_generation_service] = lambda: svc
    key = get_settings().jwt_signing_key

    def fresh_state() -> None:
        kv = ResilientKV(MemoryKV(), cooldown_s=60)
        s = (RequestLimits(kv, user_rpm=10**9, tenant_rpm=10**9, daily_token_cap=10**12),
             AnswerCache(kv, 300))  # fmt: skip
        limits_deps._state = lambda: s  # type: ignore[assignment]  # noqa: SLF001

    def headers(n: int) -> dict[str, str]:
        p = Principal(f"u-perf-{n}", "bank-a", frozenset({"viewer"}))
        return {"Authorization": f"Bearer {issue_token(p, key)}"}

    qs = questions()
    ids: dict[str, list[str]] = {"miss": [], "miss_prime": [], "hit": [], "hit_all": [],
                                 "follow": [], "load": []}  # fmt: skip
    wall: dict[str, list[float]] = {"miss": [], "miss_prime": [], "hit": [], "hit_all": [],
                                    "follow": [], "load": []}  # fmt: skip
    codes: dict[int, int] = {}
    seen_cache: dict[str, int] = {}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://perf") as cl:

        async def chat(h: dict[str, str]) -> str:
            return str((await cl.post("/v1/chats", json={}, headers=h)).json()["id"])

        async def ask(h: dict[str, str], cid: str, q: str, bucket: str) -> dict[str, Any]:
            t = time.perf_counter()
            r = await cl.post(f"/v1/chats/{cid}/messages", json={"content": q}, headers=h)
            wall[bucket].append((time.perf_counter() - t) * 1000)
            codes[r.status_code] = codes.get(r.status_code, 0) + 1
            if r.status_code != 200:
                return {}
            m: dict[str, Any] = r.json()
            ids[bucket].append(m["trace_id"])
            return m

        h0 = headers(0)
        fresh_state()
        await ask(h0, await chat(h0), qs[0], "load")  # warm connections and imports
        wall["load"].clear()
        ids["load"].clear()
        timings.clear()
        for _ in range(ROUNDS):
            fresh_state()
            for q in qs:
                m = await ask(h0, await chat(h0), q, "miss")
                seen_cache[m.get("cache", "?")] = seen_cache.get(m.get("cache", "?"), 0) + 1
        miss_t = {"embed": list(timings.embed), "sql": list(timings.sql),
                  "rerank": list(timings.rerank)}  # fmt: skip
        # cache-hit row (T-052): populate, discard a warmup, then N>=200 measured iterations
        fresh_state()
        for q in qs:
            await ask(h0, await chat(h0), q, "miss_prime")
        hit_cid = await chat(h0)
        k = 0

        async def hit_once() -> None:
            nonlocal k
            m = await ask(h0, hit_cid, qs[k % len(qs)], "hit_all")
            k += 1
            if m.get("cache") != "hit":
                hit_nonhits.append(k)

        hit_nonhits: list[int] = []
        await sample(hit_once, time.perf_counter, HIT_WARMUP, HIT_ITERATIONS)
        wall["hit"] = wall["hit_all"][HIT_WARMUP:]
        ids["hit"] = ids["hit_all"][HIT_WARMUP:]
        timings.clear()
        for i in range(FOLLOWUPS):  # a follow-up in a chat with history: rewrite stage, no cache
            cid = await chat(h0)
            await ask(h0, cid, qs[i % len(qs)], "follow")
            await ask(h0, cid, "and what about the limit for that?", "follow")
        fresh_state()
        for k in list(codes):
            codes.pop(k)
        load_mix: dict[str, int] = {}

        async def worker(w: int) -> None:
            h = headers(w + 1)
            for j in range(PER_WORKER):
                m = await ask(h, await chat(h), qs[(w * PER_WORKER + j) % len(qs)], "load")
                load_mix[m.get("cache", "?")] = load_mix.get(m.get("cache", "?"), 0) + 1

        wall["load"].clear()
        ids["load"].clear()
        t0 = time.perf_counter()
        await asyncio.gather(*(worker(w) for w in range(CONCURRENCY)))
        elapsed = time.perf_counter() - t0
    allids = [i for b, v in ids.items() if b != "hit_all" for i in v]
    rows = traces(dsn, allids)
    by = {b: traces(dsn, v) for b, v in ids.items()}
    return {
        "questions": len(qs),
        "rounds": ROUNDS,
        "miss_cache_statuses": seen_cache,
        "e2e_ms": {
            b: stat(v) for b, v in wall.items() if b not in ("load", "miss_prime", "hit_all")
        },
        "stages_ms_miss": stages(by["miss"], "miss"),
        "stages_ms_followup": stages(by["follow"], "bypass"),
        "stages_ms_hit_trace": stages(by["hit"], "hit"),
        "retrieval_legs_ms": {k: stat(v) for k, v in miss_t.items()},
        "outcomes_miss": count(r["outcome"] for r in by["miss"]),
        "served_model_miss": count(r["llm"]["served_model"] for r in by["miss"]),
        "tokens_per_request_fake_tier": {
            "in": stat([float(r["tokens"].get("in", 0)) for r in by["miss"]]),
            "out": stat([float(r["tokens"].get("out", 0)) for r in by["miss"]]),
            "usd_total": sum(float(r["tokens"].get("usd", 0)) for r in rows),
        },
        "load_smoke": {
            "concurrency": CONCURRENCY,
            "requests": CONCURRENCY * PER_WORKER,
            "wall_s": round(elapsed, 2),
            "rps": round(CONCURRENCY * PER_WORKER / elapsed, 1),
            "latency_ms": stat(wall["load"]),
            "status_codes": {str(k): v for k, v in codes.items()},
            "cache_mix": load_mix,
        },  # fmt: skip
        "cache_hit_measure": {
            "warmup": HIT_WARMUP,
            "iterations": HIT_ITERATIONS,
            "non_hits": len(hit_nonhits),
            "host_load": host_load(),
            "load_warning": load_warning(host_load()),
        },
        "rows_in_traces": len(rows),
    }


def count(xs: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in xs:
        out[str(x)] = out.get(str(x), 0) + 1
    return out


async def chain_probes(dsn: str, timings: Timings) -> dict[str, Any]:
    """Mock-provider probes: prompt size (words, not tokenizer tokens) and the fallback path."""
    from rag_platform.generation_settings import GenerationSettings  # noqa: PLC0415
    from rag_platform.llm import ChainConfig, LLMClient, MockProvider  # noqa: PLC0415
    from rag_platform.llm.provider import ProviderUnreachable  # noqa: PLC0415

    class Flaky(MockProvider):
        async def chat(self, spec: Any, messages: Any, schema: Any) -> Any:
            last = messages[-1].get("content", "")
            if int(hashlib.sha256(last.encode()).hexdigest(), 16) % NOSLEEP_FAIL_EVERY == 0:
                raise ProviderUnreachable("injected")
            return await super().chat(spec, messages, schema)

    async def nosleep(_: float) -> None:
        return None

    base = build(dsn, timings)
    chain = ChainConfig.model_validate(
        {"models": [{"name": "mock-primary", "kind": "ollama", "model_id": "mock",
                     "base_url": "http://mock.invalid"},
                    {"name": "fake-extractive", "kind": "fake-extractive"}]}
    )  # fmt: skip
    out: dict[str, Any] = {}
    for name, prov in (("prompt_probe", MockProvider()), ("injected_failures", Flaky())):
        base._client = LLMClient(chain, prov, sleep=nosleep)  # noqa: SLF001
        base._settings = GenerationSettings(generation_enabled=True, retrieval_only=False)  # noqa: SLF001
        tin, served = [], []
        lat: list[float] = []
        for q in questions() * 2:
            t = time.perf_counter()
            r = await base.answer(q, tenant_id="bank-a", user_labels=frozenset({"public"}))
            lat.append((time.perf_counter() - t) * 1000)
            tin.append(float(sum(a.tokens_in for a in r.attempts)))
            served.append(r.versions.served_model or "none")
        gen = [x for x in served if x != "none"]  # requests that reached a model tier
        out[name] = {
            "requests": len(served), "reached_generation": len(gen),
            "prompt_words_in": stat([x for x in tin if x > 0]), "latency_ms": stat(lat),
            "fallback_rate": round(gen.count("fake-extractive") / len(gen), 3) if gen else 0.0,
            "served": count(served),
        }  # fmt: skip
    out["note"] = (
        "prompt_in is the word count of the messages the real prompt template builds (mock "
        "provider counts words), not tokenizer tokens. injected_failures fails the primary for "
        f"every request whose prompt hashes to 0 mod {NOSLEEP_FAIL_EVERY}; after two failures the "
        "circuit breaker opens and later requests skip the primary, so the fallback rate is far "
        "above 1 in 5. It measures the fallback and breaker path, not a real failure rate. "
        "Requests that abstain at retrieval never reach a model and are excluded."
    )
    return out


def header(dsn: str, sizes: dict[str, int]) -> dict[str, Any]:
    def sh(*cmd: str) -> str:
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()  # noqa: S603
        except (OSError, subprocess.SubprocessError):
            return "unknown"

    mem = sh("docker", "info", "--format", "{{.MemTotal}}")
    cpu = sh("sysctl", "-n", "machdep.cpu.brand_string") or platform.processor()
    return {
        "date_utc": datetime.now(UTC).strftime("%Y-%m-%d %H:%M"),
        "machine": f"{cpu}, {os.cpu_count()} cpus, {platform.machine()}",
        "os": f"{platform.system()} {platform.release()}",
        "python": platform.python_version(),
        "docker_memory_gib": round(int(mem) / 2**30, 1) if mem.isdigit() else "unknown",
        "postgres": "docker pgvector/pgvector:0.8.0-pg16, local, shared with the host",
        "corpus": f"{sizes['chunks']} child chunks, {sizes['parents']} parents (80 synthetic "
        "golden chunks plus 3000-row filler, 384d random vectors)",
        "sizes": sizes,
    }


def md(res: dict[str, Any], slo: dict[str, float], rows: list[tuple[str, str, str, str]]) -> str:
    h, d = res["header"], res["http"]
    sm, st = d["e2e_ms"], d["stages_ms_miss"]

    def line(name: str, s: dict[str, float]) -> str:
        return f"| {name} | {s['n']} | {s['p50']} | {s['p95']} |"

    legs = d["retrieval_legs_ms"]
    out = [
        "# Perf results",
        "",
        "Generated by `uv run python -m perf.run`. These numbers measure the pipeline EXCLUDING "
        "real generation: the model tier is `fake-extractive` (or a mock provider), the "
        "embedder is the hash embedder and the reranker the lexical one; Postgres is real. "
        "Laptop smoke on shared hardware; not a production claim. `tests/perf` asserts the "
        "targets times `PERF_TEST_MARGIN` (default 3): that margin is a regression guard, not an "
        "SLO claim; the tables here compare against the unscaled targets.",
        "",
        f"- Date (UTC): {h['date_utc']}",
        f"- Machine: {h['machine']}; OS {h['os']}; Python {h['python']}",
        f"- Host load average (1/5/15 min) at start {h['load_average_at_start']}, at end "
        f"{h['load_average_at_end']}; the host is "
        "shared with other work, so latencies include contention",
        f"- Docker memory: {h['docker_memory_gib']} GiB; Postgres: {h['postgres']}",
        f"- DB connection pool: {h.get('db_pool', 'n/a')}",
        f"- Corpus: {h['corpus']}",
        f"- Workload: {d['questions']} golden questions (acme, employee) x {d['rounds']} rounds, "
        "each a fresh chat through the HTTP routes (auth, DB transaction, cache, trace)",
        "",
        "## Per-stage latency, cache miss (ms; trace stages, float resolution)",
        "",
        "| Stage | n | p50 | p95 |",
        "| --- | --- | --- | --- |",
    ]
    for k in ("guard", "retrieve", "generate", "total"):
        if k in st:
            out.append(line(k + (" (service total)" if k == "total" else ""), st[k]))
    out += [line(f"  retrieve: embed ({k})" if k == "embed" else f"  retrieve: {k}", v)
            for k, v in legs.items()]  # fmt: skip
    fs = d["stages_ms_followup"]
    if "rewrite" in fs:
        out.append(line("rewrite (follow-up, fake-only chain)", fs["rewrite"]))
    out += [
        "",
        "Rewrite is measured on follow-up questions through the fake-only chain; the fake tier "
        "cannot rewrite, so the service falls back to the original question. Real-model rewrite "
        f"latency: {PENDING}.",
        "",
        "## End to end and cache (ms, client side, includes HTTP stack, auth, DB, trace write)",
        "",
        "| Path | n | p50 | p95 |",
        "| --- | --- | --- | --- |",
        line("cache miss (full pipeline, fake generation)", sm["miss"]),
        line("cache hit", sm["hit"]),
        line("follow-up (history, no cache)", sm["follow"]),
        "",
        f"Cache-hit row: {d['cache_hit_measure']['warmup']} warmup iterations discarded, then "
        f"{d['cache_hit_measure']['iterations']} measured; non-hit responses: "
        f"{d['cache_hit_measure']['non_hits']}. Host load (1 min avg): "
        f"{d['cache_hit_measure']['host_load']}.",
        *(
            [d["cache_hit_measure"]["load_warning"], ""]
            if d["cache_hit_measure"]["load_warning"]
            else []
        ),
        "",
        f"Retrieval SQL leg (`SqlHybridSearch.fetch`, includes connect and SET ROLE): p50 "
        f"{legs['sql']['p50']} ms, p95 {legs['sql']['p95']} ms over {legs['sql']['n']} calls.",
        "",
        "## Tokens, fallback, cost",
        "",
    ]
    tk = d["tokens_per_request_fake_tier"]
    p, f = res["chain_probes"]["prompt_probe"], res["chain_probes"]["injected_failures"]
    out += [
        f"- Model tokens per request, fake tier: in p50 {tk['in']['p50']}, out p50 "
        f"{tk['out']['p50']} (no LLM is called); USD across all traced requests: "
        f"{tk['usd_total']}.",
        f"- Prompt size the real template builds (words, mock provider): p50 "
        f"{p['prompt_words_in']['p50']}, p95 {p['prompt_words_in']['p95']} "
        f"over {p['requests']} requests.",
        f"- Fallback rate: main run, served model counts {d['served_model_miss']} ('none' = "
        "abstained or rejected before any model); every generated answer came from the fallback "
        "tier by construction (the chain has no model tier). "
        f"Injected-failure probe ({f['reached_generation']} requests reached generation): "
        f"{f['fallback_rate']} fell back "
        f"(set by the injection; fallback path p50 {f['latency_ms']['p50']} ms, p95 "
        f"{f['latency_ms']['p95']} ms, service level).",
        "",
        "## Cost per request",
        "",
        "- API cost: $0. No paid provider exists in the chain; every traced request in this run "
        f"recorded usd {tk['usd_total']}.",
        "- Tokens: 0 model tokens in this run (fake tier). The real prompt is about "
        f"{p['prompt_words_in']['p50']} words (p50) before the question's answer; real-model "
        f"output tokens: {PENDING}.",
        "- Compute: CPU only on this machine (no GPU); the real models run in Ollama on local "
        "hardware and their cost is electricity and wall-clock time, not dollars. A GPU host "
        "would change latency, not the $0 API figure. Real-model latency and tokens per second: "
        f"{PENDING}.",
        "",
        "## Load smoke",
        "",
    ]
    ls = d["load_smoke"]
    out += [
        f"{ls['concurrency']} concurrent clients x {PER_WORKER} requests = {ls['requests']} "
        f"requests, in-process ASGI on one event loop, {h['machine']} ({h['date_utc']} UTC). "
        f"Wall {ls['wall_s']} s, {ls['rps']} requests/s, latency p50 {ls['latency_ms']['p50']} ms, "
        f"p95 {ls['latency_ms']['p95']} ms. Status codes {ls['status_codes']}; cache mix "
        f"{ls['cache_mix']}.",
        "",
        "## Real-model latency",
        "",
        "| Model | p50 | p95 |",
        "| --- | --- | --- |",
    ]
    for m in ("Qwen", "Gemma", "Llama"):
        out.append(f"| {m} (Ollama, CPU Docker) | {PENDING} | {PENDING} |")
    out += ["", "## Measured vs target", "", "| Indicator | Target | Measured | Result |",
            "| --- | --- | --- | --- |"]  # fmt: skip
    out += [f"| {a} | {b} | {c} | {e} |" for a, b, c, e in rows]
    out.append("")
    return "\n".join(out)


def verdicts(res: dict[str, Any], slo: dict[str, float]) -> list[tuple[str, str, str, str]]:
    e2e, sql = res["http"]["e2e_ms"], res["http"]["retrieval_legs_ms"]["sql"]

    def row(name: str, target: float, got: float) -> tuple[str, str, str, str]:
        return (name, f"< {target:g} ms", f"{got:.1f} ms",
                "PASS" if got < target else "FAIL")  # fmt: skip

    return [
        row("Chat miss p95, excl. real generation", slo["miss_p95_ms"], e2e["miss"]["p95"]),
        row("Cache hit p95", slo["hit_p95_ms"], e2e["hit"]["p95"]),
        row("Retrieval SQL p95", slo["retrieval_sql_p95_ms"], sql["p95"]),
        ("Per-model latency reported", "reported", PENDING, "PENDING"),
        ("p95 end-to-end with a real model, <= 8 s", "<= 8000 ms", PENDING, "PENDING"),
        ("Cost per request <= $0.03", "<= $0.03", "$0 API (local models)", "PASS"),
        ("Ingestion >= 30 docs/min", ">= 30 docs/min", "not measured by this run", "NOT MEASURED"),
    ]


def write_slo(rows: list[tuple[str, str, str, str]], h: dict[str, Any], n: int = 1) -> None:
    table = ["| Indicator | Target | Measured | Result |", "| --- | --- | --- | --- |"]
    table += [f"| {a} | {b} | {c} | {e} |" for a, b, c, e in rows]
    stamp = (
        f"{n} run(s), last at {h['date_utc']} UTC; load average start/end of the last run "
        f"{h['load_average_at_start']} / {h['load_average_at_end']}; measured on {h['machine']}, "
        f"{h['os']}, corpus {h['corpus']}."
    )
    block = "\n".join(
        ["<!-- perf-results:start -->", stamp, "", *table, "<!-- perf-results:end -->"]
    )
    text = SLO_PATH.read_text(encoding="utf-8")
    new = re.sub(
        r"<!-- perf-results:start -->.*?<!-- perf-results:end -->",
        lambda _: block,
        text,
        flags=re.DOTALL,
    )
    SLO_PATH.write_text(new, encoding="utf-8")


def merge_rows(runs: list[list[tuple[str, str, str, str]]]) -> list[tuple[str, str, str, str]]:
    """One row per indicator; measured and result list every run, in order."""
    out = []
    for cells in zip(*runs, strict=True):
        same = len({c[2] for c in cells}) == 1
        measured = cells[0][2] if same else " / ".join(c[2] for c in cells)
        result = cells[0][3] if len({c[3] for c in cells}) == 1 else " / ".join(c[3] for c in cells)
        out.append((cells[0][0], cells[0][1], measured, result))
    return out


async def one_run(dsn: str, slo: dict[str, float]) -> dict[str, Any]:
    load_start = [round(x, 1) for x in os.getloadavg()]
    from rag_platform.adapters._pg import close_pools  # noqa: PLC0415

    sizes = prepare(dsn)
    await perf_pool(dsn)
    timings = Timings()
    res: dict[str, Any] = {"header": header(dsn, sizes)}
    res["header"]["db_pool"] = pool_label()
    res["header"]["load_average_at_start"] = load_start
    try:
        res["http"] = await http_phase(dsn, timings)
        res["chain_probes"] = await chain_probes(dsn, timings)
    finally:
        await close_pools()
    res["header"]["load_average_at_end"] = [round(x, 1) for x in os.getloadavg()]
    res["verdicts"] = verdicts(res, slo)
    return res


async def main() -> int:
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    dsn = target_dsn()
    slo = thresholds()
    n = int(os.environ.get("PERF_RUNS", "1"))
    runs = [await one_run(dsn, slo) for _ in range(n)]
    rows = merge_rows([r["verdicts"] for r in runs])
    out = ROOT / "docs" / "perf"
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps({"runs": runs}, indent=1, sort_keys=True) + "\n")
    parts = []
    for i, r in enumerate(runs, 1):
        body = md(r, slo, r["verdicts"]).replace("# Perf results", f"# Perf results, run {i}", 1)
        parts.append(body if i == 1 else body.split("\n", 1)[1])
    (out / "results.md").write_text("\n".join(parts), encoding="utf-8")
    write_slo(rows, runs[-1]["header"], n)
    print("\n".join(f"{a}: {c} -> {e}" for a, _, c, e in rows))
    for i, r in enumerate(runs, 1):
        hit, cm = r["http"]["e2e_ms"]["hit"], r["http"]["cache_hit_measure"]
        print(f"run {i} cache-hit: n={hit['n']} (warmup {cm['warmup']}) "
              f"p50={hit['p50']} ms p95={hit['p95']} ms")  # fmt: skip
        if cm["load_warning"]:
            print(cm["load_warning"])
    return 0 if all("FAIL" not in r[3] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
