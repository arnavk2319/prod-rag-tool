# Metric contract

Every metric the dashboard (`observability/grafana/dashboards/overview.json`) and the rules
(`observability/prometheus/rules.yml`) reference must be exported by the api on `/metrics`.
`tests/unit/test_obs_metric_contract.py` enforces it, and enforces that each metric below is documented here.
Outside prod `/metrics` is open and reachable only inside the `ragnet` network. With `APP_ENV=prod` it
answers 404 unless the scraper sends an admin or auditor bearer token (`authorization: credentials_file:`
in `observability/prometheus/prometheus.yml`), or `METRICS_ENABLED_PUBLIC=true` is set and `/metrics` is
blocked at the ingress.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `http_requests_total` | counter | method, path, status | HTTP requests |
| `http_request_duration_seconds` | histogram | method, path | HTTP latency |
| `rag_generation_total` | counter | outcome, mode | answered, abstained, evidence_only, rejected |
| `rag_llm_requests_total` | counter | model, outcome | attempts; outcome `breaker_open` means the breaker skipped the model |
| `rag_llm_fallback_total` | counter | from, to, reason | chain steps skipped |
| `rag_llm_latency_seconds` | histogram | model | attempt latency |
| `rag_llm_tokens_total` | counter | model, dir | tokens in/out |
| `rag_cache_total` | counter | layer, result | answer cache lookups (layer `answer`, result hit or miss) |
| `rag_limit_rejected_total` | counter | reason | 429s from rate limits (`user_rate`, `tenant_rate`) and the daily token cap (`token_cap`) |
| `rag_redis_unavailable_total` | counter | error | Redis calls that failed or hit `KV_CALL_TIMEOUT_S` (degraded mode follows); label is the exception class only |
| `rag_injection_flagged_total` | counter | stage | injection heuristics hits |
| `rag_rewrite_failed_total` | counter | reason | follow-up rewrite fallbacks |
| `rag_trace_write_failed_total` | counter | reason | request_traces write failures |
| `rag_readiness_checks_total` | counter | dependency, result | `/readyz` real dependency checks (postgres, redis, dbadmin; ok, fail); cached probe hits are not counted |

Labels never carry user text, tenant content or identifiers beyond model and fixed enums.

## Alerts (visible at :9090/alerts, not delivered)

| Alert | Condition |
|---|---|
| RagLlmFallbackRateHigh | fallback steps / LLM attempts above 20% for 5m |
| RagLlmBreakerOpen | any `breaker_open` attempts for 2m |
| RagHttpErrorRateHigh | 5xx ratio above 5% (and over 0.05 req/s) for 5m |
| RagHttpLatencyP95High | API p95 above 5 s for 10m |
| RagApiDown | api scrape down for 1m |

## Grafana access

Anonymous Viewer is on for dev only. The admin password is generated into `.env` by
`scripts/bootstrap-env.sh` (run by `make up-obs`); the compose fallback is a dev-only value, not `admin/admin`.
Datasource and dashboards are provisioned from `observability/grafana/provisioning` and `dashboards`.
