"""Prometheus metrics skeleton."""

from prometheus_client import Counter, Histogram

HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests", ["method", "path", "status"])
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds", "HTTP request latency in seconds", ["method", "path"]
)

INJECTION_FLAGGED = Counter(
    "rag_injection_flagged_total",
    "Texts flagged by the prompt-injection heuristics",
    ["stage"],  # input | history | context
)

REWRITE_FAILED = Counter(
    "rag_rewrite_failed_total",
    "Follow-up rewrites that fell back to the original question",
    ["reason"],  # error | chain_exhausted | abstain | unsafe
)
GENERATION_OUTCOME = Counter(
    "rag_generation_total",
    "Generation service results",
    ["outcome", "mode"],  # answered | abstained | evidence_only | rejected
)
LLM_REQUESTS = Counter(
    "rag_llm_requests_total", "LLM attempts by model and outcome", ["model", "outcome"]
)
LLM_FALLBACK = Counter("rag_llm_fallback_total", "Chain steps skipped", ["from", "to", "reason"])
LLM_LATENCY = Histogram(
    "rag_llm_latency_seconds",
    "LLM attempt latency in seconds",
    ["model"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60),
)
LLM_TOKENS = Counter("rag_llm_tokens_total", "LLM tokens by model and direction", ["model", "dir"])
TRACE_WRITE_FAILED = Counter(
    "rag_trace_write_failed_total", "request_traces rows that could not be written", ["reason"]
)

CACHE_LOOKUPS = Counter(
    "rag_cache_total",
    "Response cache lookups",
    ["layer", "result"],  # result: hit | miss
)

REDIS_UNAVAILABLE = Counter(
    "rag_redis_unavailable_total",
    "Redis calls that failed or timed out (degraded mode follows); label is the error class",
    ["error"],
)

LIMIT_REJECTED = Counter(
    "rag_limit_rejected_total",
    "Requests refused with 429 by a rate limit or the daily token cap",
    ["reason"],  # user_rate | tenant_rate | token_cap
)
READINESS_CHECKS = Counter(
    "rag_readiness_checks_total",
    "Readiness dependency checks (real checks, not cached probe hits)",
    ["dependency", "result"],  # postgres | redis | dbadmin ; ok | fail
)
