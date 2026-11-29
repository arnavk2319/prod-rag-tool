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
