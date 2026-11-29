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
LLM_FALLBACK = Counter(
    "rag_llm_fallback_total", "Chain steps skipped", ["from_model", "to_model", "reason"]
)
