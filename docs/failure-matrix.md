# Failure matrix

One row per injected failure. Every row names the test that proves it (`tests/chaos/`, marker `chaos`).
`scripts/check_failure_matrix.py` (run by `tests/chaos/test_failure_matrix.py`) fails when a row has no existing test.
Faults are in-process (scripted providers, dead or slow KV, failing writers, a killed worker); no network, no paid API.
Run: `uv run pytest -q tests/chaos` (Postgres rows need `TEST_DATABASE_URL`, otherwise they skip).

Every failure that reaches the client uses the T-002 envelope `{"error": {code, message, request_id}}` with a code from the contract enum.
Degraded successes are visible in the response (`answer_status`, `served_model`, `cache`, banner) and in metrics.

| ID | Failure (trigger) | Expected behaviour | User-visible signal / metric | Test id |
| --- | --- | --- | --- | --- |
| F-01 | LLM provider read timeout | Not retried; chain moves to the next model | `attempts[].outcome=timeout`; `rag_llm_requests_total{outcome=timeout}`, `rag_llm_fallback_total` | `tests/chaos/test_llm_faults.py::test_provider_timeout_falls_through_to_next_model` |
| F-02 | Provider unreachable (refused, reset, connect timeout) | One jittered retry, then next model | outcome `unreachable` | `tests/chaos/test_llm_faults.py::test_provider_unreachable_retries_once_then_falls_through` |
| F-03 | Provider health probe down | Model skipped without a chat call | outcome `unreachable`, no call | `tests/chaos/test_llm_faults.py::test_provider_health_down_skips_model_without_calling_it` |
| F-04 | Provider 5xx | One retry, then next model | outcome `error` | `tests/chaos/test_llm_faults.py::test_provider_5xx_retries_once_then_falls_through` |
| F-05 | Provider 429 | One retry (a success on retry is served by the same model), else next model | outcome `error` | `tests/chaos/test_llm_faults.py::test_provider_429_retries_once_then_falls_through` |
| F-06 | Provider 4xx (not 429) | Permanent: no retry, next model | outcome `error` | `tests/chaos/test_llm_faults.py::test_provider_4xx_is_permanent_and_not_retried` |
| F-07 | HTTP-level faults (503, 429, bad body, no choices, read/connect timeout, refused) on every model | Mapped to timeout/unreachable/error; chain ends in fake-extractive | `mode=fallback`, `served_model=fake-extractive` | `tests/chaos/test_llm_faults.py::test_http_fault_maps_to_outcome_and_chain_ends_in_fake_extractive` |
| F-08 | Circuit breaker opens (N consecutive failures) | Model skipped with no call while open | outcome `breaker_open` | `tests/chaos/test_llm_faults.py::test_breaker_opens_after_threshold_and_skips_the_model` |
| F-09 | Breaker half-open after cool-down, probe succeeds | Exactly one probe; success closes the breaker | `served_model` is the recovered model | `tests/chaos/test_llm_faults.py::test_breaker_half_open_probe_recovers_and_closes` |
| F-10 | Breaker half-open, probe fails | Breaker reopens; no second probe until next cool-down | outcome `timeout` then `breaker_open` | `tests/chaos/test_llm_faults.py::test_breaker_half_open_failed_probe_reopens` |
| F-11 | Concurrent callers while half-open | Only one probe admitted | second `allow()` is False | `tests/chaos/test_llm_faults.py::test_breaker_half_open_admits_exactly_one_concurrent_probe` |
| F-12 | Provider returns malformed JSON or wrong schema | One repair attempt on the same model, then next model | outcome `schema_invalid` | `tests/chaos/test_llm_faults.py::test_malformed_provider_json_gets_one_repair_then_next_model` |
| F-13 | Provider JSON well-formed but quote unsupported by the context | Rejected by the verifier, never served | outcome `verify_failed`; fake-extractive | `tests/chaos/test_llm_faults.py::test_unsupported_claim_from_provider_is_rejected_not_served` |
| F-14 | Every provider fails | Fake-extractive tier answers with citations, never cached | `answer_status=answered`, `served_model=fake-extractive`, `rag_generation_total{mode=fallback}` | `tests/chaos/test_llm_faults.py::test_all_providers_down_serves_fake_extractive_and_reports_it` |
| F-15 | Every provider unhealthy | Fake-extractive with zero provider calls | `mode=fallback` | `tests/chaos/test_llm_faults.py::test_all_providers_unhealthy_serves_fake_extractive_without_any_call` |
| F-16 | Chain exhausted and no fake tier configured | Abstain, never guess | `outcome=abstained`, `reason=chain_exhausted` | `tests/chaos/test_llm_faults.py::test_chain_exhausted_without_fake_tier_abstains_never_guesses` |
| F-17 | Unexpected exception inside the LLM client | Degrades to fake-extractive; log has error class only | `mode=fallback` | `tests/chaos/test_llm_faults.py::test_client_internal_error_degrades_to_fallback_tier` |
| F-18 | Kill switch off (evidence-only mode), service level | No model call; evidence with banner; not cached | `outcome=evidence_only`, `banner`, `rag_generation_total{mode=evidence_only}` | `tests/chaos/test_llm_faults.py::test_kill_switch_runs_evidence_only_with_no_model_call` |
| F-19 | Kill switch off, through the API | Evidence-only message, cache bypass, no model call | `answer_status=evidence_only`, `cache=bypass` | `tests/chaos/test_api_faults.py::test_kill_switch_evidence_only_reports_banner_and_metric` |
| F-20 | All providers down, through the API | 200 with fake-extractive answer; trace shows the failed attempts | `served_model=fake-extractive`, trace `attempts` | `tests/chaos/test_api_faults.py::test_providers_all_down_chat_answers_via_fake_extractive_and_says_so` |
| F-21 | Fallback answer repeated | Degraded answers are never cached | `cache!=hit` | `tests/chaos/test_api_faults.py::test_fallback_answer_is_never_cached` |
| F-22 | Malformed provider JSON, through the API | User sees a fake-extractive answer, no provider text | 200, no raw output | `tests/chaos/test_api_faults.py::test_malformed_provider_json_never_reaches_the_user` |
| F-23 | Redis down: answer cache | Lookup is a miss, store is a no-op, no error | `rag_cache_total{result=miss}` | `tests/chaos/test_kv_faults.py::test_redis_down_cache_is_a_miss_and_put_is_silent` |
| F-24 | Redis down, then back | One failed call, cooldown skips Redis, recovers after cooldown | `degraded` flag, log `redis_unavailable` | `tests/chaos/test_kv_faults.py::test_redis_down_is_skipped_during_cooldown_then_retried_and_recovers` |
| F-25 | Corrupt cache entry | Treated as a miss | `rag_cache_total{result=miss}` | `tests/chaos/test_kv_faults.py::test_garbled_cache_entry_is_a_miss` |
| F-26 | Redis down: rate limit | In-process bucket at half rate; still rejects (fail closed) | 429 `rate_limited`, `Retry-After`, `rag_limit_rejected_total` | `tests/chaos/test_kv_faults.py::test_redis_down_rate_limit_falls_back_to_half_rate_and_still_rejects` |
| F-27 | Redis down: per-user isolation of the fallback bucket | One user's burst does not throttle another | no 429 for other user | `tests/chaos/test_kv_faults.py::test_redis_down_rate_limit_is_per_user_not_global` |
| F-28 | Redis down: daily token cap | In-process counter at half the cap | 429 `token_cap` | `tests/chaos/test_kv_faults.py::test_redis_down_token_cap_uses_a_halved_in_process_counter` |
| F-29 | Clock: day boundary for the token cap | New day, new counter; `Retry-After` is seconds to midnight | `retry_after` | `tests/chaos/test_kv_faults.py::test_token_cap_rolls_over_at_the_day_boundary_with_an_injected_clock` |
| F-30 | Redis down: idempotency keys | In-process replay of the stored response | same body on retry | `tests/chaos/test_kv_faults.py::test_redis_down_idempotency_replays_in_process` |
| F-31 | Redis down: idempotency abort | Key is freed after a failure | retry runs again | `tests/chaos/test_kv_faults.py::test_redis_down_idempotency_abort_frees_the_key` |
| F-32 | Redis failure details | Log carries the error class, never the URL or password | log `error` | `tests/chaos/test_kv_faults.py::test_redis_failure_log_has_error_class_only` |
| F-33 | Redis down, through the API | Chat answers (cache miss); limits still enforced; 429 uses the envelope | 200 `cache=miss`; 429 `rate_limited` | `tests/chaos/test_api_faults.py::test_redis_down_chat_still_answers_cache_misses_and_limits_hold` |
| F-34 | MLflow unreachable | Mirror returns None/False, never raises | none (best effort) | `tests/chaos/test_mlflow_faults.py::test_mlflow_unreachable_mirror_returns_failure_not_exception` |
| F-35 | MLflow hangs | Abandoned after the timeout | returns None within bound | `tests/chaos/test_mlflow_faults.py::test_mlflow_hang_is_abandoned_within_the_timeout` |
| F-36 | Registry pointer fetch fails | Last known good value; TTL restarts so the DB is not hammered | none | `tests/chaos/test_mlflow_faults.py::test_pointer_cache_survives_a_failing_registry_and_keeps_last_good` |
| F-37 | Registry pointer lookup fails during a request | Answer is served | `answered` | `tests/chaos/test_mlflow_faults.py::test_answers_are_served_while_the_registry_pointer_lookup_fails` |
| F-38 | MLflow down during ingest | Job completes; mirror sync is retried later | job `done` | `tests/chaos/test_worker_faults.py::test_mlflow_down_does_not_fail_ingest` |
| F-39 | Trace write raises | Request succeeds; failure counted and logged by class | `rag_trace_write_failed_total`, log `trace_write_failed` | `tests/chaos/test_llm_faults.py::test_trace_write_failure_does_not_fail_the_request_and_is_counted` |
| F-40 | Trace write hangs | Abandoned after `TRACE_WRITE_TIMEOUT_S` | `rag_trace_write_failed_total{reason=timeout}` | `tests/chaos/test_llm_faults.py::test_trace_write_hang_is_abandoned_after_the_timeout` |
| F-41 | Trace write fails, through the API | 200 with a trace id | `rag_trace_write_failed_total` | `tests/chaos/test_api_faults.py::test_trace_write_failure_does_not_fail_the_chat_request` |
| F-42 | Provider/trace failures with sensitive text | No question, passage or exception text in logs | none | `tests/chaos/test_llm_faults.py::test_failure_logs_carry_no_question_or_document_text` |
| F-43 | Postgres unreachable | Error envelope, no internals or DSN in body or logs (status: see F-44) | T-002 envelope | `tests/chaos/test_api_faults.py::test_database_unavailable_returns_the_envelope_without_internals` |
| F-44 | Postgres unreachable: status code | 503 `dependency_unavailable` with `Retry-After` (D-1, fixed) | 503 | `tests/chaos/test_api_faults.py::test_database_unavailable_is_503_dependency_unavailable` |
| F-45 | Postgres statement timeout | Cancelled by Postgres in bounded time; envelope, no stack trace | T-002 envelope, log `database_unavailable` (`QueryCanceled`) | `tests/chaos/test_api_faults.py::test_postgres_statement_timeout_returns_the_envelope_quickly` |
| F-46 | Postgres statement timeout: status code | 504 `dependency_unavailable` (D-1, fixed) | 504 | `tests/chaos/test_api_faults.py::test_postgres_statement_timeout_is_504_dependency_unavailable` |
| F-47 | Retrieval raises | 500 envelope; no exception text in body or logs | `internal_error` envelope | `tests/chaos/test_api_faults.py::test_retrieval_failure_is_the_envelope_and_logs_class_not_text` |
| F-48 | Request fails after an Idempotency-Key was reserved | Key is released; the client's retry runs | retry returns 200 | `tests/chaos/test_api_faults.py::test_failed_chat_request_is_retryable_with_the_same_idempotency_key` |
| F-49 | Worker killed before ack (unit) | Message stays pending; restart redelivers and acks | pending then acked | `tests/chaos/test_worker_faults.py::test_worker_crash_leaves_message_pending_and_restart_redelivers` |
| F-50 | Ack fails after processing | Redelivered; pipeline is idempotent | acked after retry | `tests/chaos/test_worker_faults.py::test_worker_ack_failure_redelivers_and_pipeline_is_idempotent` |
| F-51 | Queue (Redis) down for the worker loop | Exponential backoff 1,2,4 s, no crash, secrets not logged | log `ingest_worker_error` | `tests/chaos/test_worker_faults.py::test_worker_loop_survives_queue_down_with_exponential_backoff` |
| F-52 | Pipeline raises inside the loop | Loop keeps running; message redelivered | none | `tests/chaos/test_worker_faults.py::test_worker_loop_keeps_running_after_a_pipeline_exception` |
| F-53 | Worker killed mid-ingest (real pipeline) | Restart completes the job once: one document, one version, no duplicate chunks | job `done` | `tests/chaos/test_worker_faults.py::test_kill_worker_mid_ingest_then_restart_completes_the_job_once` |
| F-54 | Embedder fails on a later batch | Job `failed` with the exception class only; nothing goes live; worker continues | job `failed` | `tests/chaos/test_worker_faults.py::test_partial_embedder_failure_fails_the_job_cleanly_and_worker_moves_on` |
| F-55 | Queue down at upload submit | Job row survives as `queued`; the client's retry republishes it | retry succeeds | `tests/chaos/test_worker_faults.py::test_queue_down_at_submit_then_client_retry_publishes_and_completes` |
| F-56 | Provider 200 whose message content is prose, not JSON | Schema-invalid, repaired once, then fake-extractive | outcome `schema_invalid`, `mode=fallback` | `tests/chaos/test_llm_faults.py::test_http_malformed_choice_content_is_schema_invalid` |
| F-57 | Redis hangs (accepts, never answers) | Call abandoned after `KV_CALL_TIMEOUT_S` (default 0.4); outage degradation as F-23/F-26/F-28/F-30 | log `redis_unavailable`, `rag_redis_unavailable_total{error}` | `tests/chaos/test_kv_faults.py::test_hung_redis_is_abandoned_and_degrades_like_an_outage` |
| F-58 | Idempotency: request genuinely in flight | Never double-executed: 409 while the lease is live | 409 `in progress` | `tests/chaos/test_kv_faults.py::test_live_inflight_request_is_never_double_executed` |
| F-59 | Idempotency: owner died, lease expired | Retry takes over; exactly one taker wins | retry runs, log `idempotency_takeover` | `tests/chaos/test_kv_faults.py::test_other_process_takes_over_only_after_the_lease_and_only_one_wins` |
| F-60 | Idempotency: single takeover winner | Racing retriers of one stale reservation: one wins | second gets 409 | `tests/chaos/test_kv_faults.py::test_takeover_has_a_single_winner_for_one_stale_reservation` |
| F-61 | Idempotency: Redis down at abort | Marker stays but is abandoned; retry after recovery runs at once, no 409 until TTL | retry 200 | `tests/chaos/test_kv_faults.py::test_failure_during_outage_leaves_marker_but_retry_recovers_after` |
| F-62 | Idempotency: Redis down at completion | Result stored in-process and replayed, not re-run | same body | `tests/chaos/test_kv_faults.py::test_completion_written_during_outage_is_replayed_not_rerun` |
| F-63 | Idempotency: slow owner whose lease was taken over fails | Its abort does not free the new owner's reservation | 409 for others | `tests/chaos/test_kv_faults.py::test_abort_does_not_delete_a_reservation_taken_over_by_another` |
| F-64 | Idempotency: same key, different body | Conflict regardless of lease state | 409 | `tests/chaos/test_kv_faults.py::test_different_body_is_still_a_conflict_during_takeover_window` |
| F-65 | Idempotency: retry while the done write is pending | Still in flight: 409, no takeover, one execution | 409 then replay | `tests/chaos/test_kv_faults.py::test_retry_during_the_done_write_does_not_take_over_or_rerun` |
| F-66 | Idempotency: outage-time completion, then another body under the key | Conflict, not executed | 409 | `tests/chaos/test_kv_faults.py::test_outage_completion_then_different_body_is_a_conflict` |
| F-67 | Privileged-ops service (`dbadmin`) stopped: commit, audit verify or staging needs it | Refused before any work: 503 `dependency_unavailable` with `Retry-After: 5`; nothing enqueued, alias and audit untouched, retry is safe | 503 envelope, `Retry-After` | `tests/chaos/test_privileged_faults.py::test_dbadmin_stopped_is_503_with_retry_after_and_nothing_is_enqueued` |
| F-68 | `dbadmin` alive but slow (no reply within `ADMIN_RPC_TIMEOUT_S`) | 504 `dependency_unavailable`; the request was enqueued but the route has changed nothing (the swap comes after the gate reply) | 504 envelope | `tests/chaos/test_privileged_faults.py::test_dbadmin_slow_is_504_dependency_unavailable` |
| F-69 | Redis down while an admin call needs `dbadmin` | 503 with `Retry-After: 5`, no stack trace | 503 envelope | `tests/chaos/test_privileged_faults.py::test_redis_down_is_503_with_retry_after` |
| F-70 | `dbadmin` outage during a commit gate | `measure` fails before the alias swap; alias unchanged, a retry writes a fresh `gate_runs` row | commit 503 | `tests/chaos/test_privileged_faults.py::test_commit_during_dbadmin_outage_leaves_the_alias_untouched` |
| F-71 | Postgres unreachable for the API role (the API's own DSN login) | `/readyz` 503 `{"status":"not_ready","checks":{...}}` with `Retry-After: 5`, no DSN, host or exception text; `/healthz` stays 200 | 503 probe body | `tests/chaos/test_readyz_faults.py::test_postgres_down_makes_readyz_503_without_leaking_the_dsn` |
| F-72 | Redis down while the probe runs | `/readyz` stays 200 (degraded mode: cache miss, in-process limits); check counted `fail` in `rag_readiness_checks_total` | 200 `ready` | `tests/chaos/test_readyz_faults.py::test_redis_down_only_degrades_readiness` |
| F-73 | `dbadmin` heartbeat missing while the probe runs | `/readyz` stays 200 (only admin writes need it and they answer 503 themselves, F-69) | 200 `ready` | `tests/chaos/test_readyz_faults.py::test_dbadmin_heartbeat_missing_only_degrades_readiness` |

## Known defects

None open. D-1 (DB errors surfaced as 500) is fixed in `api/errors.py`: `psycopg.OperationalError` maps to 503 and its subclass `QueryCanceled` to 504, both `dependency_unavailable` with fixed phrases (no DSN, no exception text) and the error class only in the log.

## Known gaps (not defects, by design)

- Idempotency (chat messages) is at-least-once in two narrow cases: a request that outlives its lease (`IDEMPOTENCY_PENDING_LEASE_S`, default 60 s, no heartbeat) can be taken over and run again; and an owner on another process that died is only recovered after the lease. A takeover race between two retriers has one winner (nx lock per stale owner token), but a stale owner finishing late may overwrite the result.
- Idempotency lease details: the `lease_until` wall-clock check only matters for a reservation that outlives its Redis TTL (cross-host clock skew, or the TTL boundary); the Redis TTL equals the lease, so normally the key simply expires. F-59, F-60 and F-63 force that state by stretching the TTL. With skew, a takeover happens early or late by the skew. `idem_abort` is read-then-delete (not atomic): a takeover between the read and the delete can lose the new owner's reservation (narrow, the cost is one extra execution); an abort with no local reservation deletes nothing.
- `domain/kv.py` imports `rag_platform.metrics` for `rag_redis_unavailable_total` (a domain-to-metrics dependency, accepted for one counter next to the failure it counts).
- `/readyz` fails only for Postgres. A Redis or `dbadmin` outage is a degraded mode the API serves through (cache miss, in-process limits, admin writes answer 503), so it is visible in `rag_readiness_checks_total{dependency,result}` and the log but does not take the API out of rotation.
