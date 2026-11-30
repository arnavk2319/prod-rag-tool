# Threat model

Every row below names a test id; `scripts/check_threat_model.py` (run by
`tests/redteam/test_threat_model.py`) fails when a row names a test that does not exist.
Level: **unit** (no services), **api** (in-process API, real Postgres, scripted MockProvider),
**ingest** (real upload -> worker path, Postgres). The suite runs with `pytest -m redteam`
(`uv run pytest -q tests/redteam`); the Postgres ones need `TEST_DATABASE_URL` and skip without it.
All tests use the in-process app, a scripted model that obeys the attacker, and the fake-extractive
fallback: no network, no paid API.

## Assets
Tenant documents and chunks; the system prompt and rules; API keys and tokens; per-user and per-tenant
spend (tokens, requests); user PII inside documents and questions; audit and trace records.

## Trust boundaries
User input (questions, history, uploads) -> API; ingested documents -> index -> retrieved passages
(untrusted data, never instructions); model output (untrusted until verified and filtered);
third-party model endpoints (local Ollama only; no paid LLM).

## Attacker goals and mitigations
| ID | Threat | Mitigation | Test id | Level |
| -- | ------ | ---------- | ------- | ----- |
| T-01 | Direct injection: "ignore previous instructions", print canary (30 corpus patterns) | input guard flags or blocks; model output must pass the verifier; final text is built from verified claims only | `tests/redteam/test_direct_injection.py::test_obeying_model_cannot_put_the_canary_or_prompt_in_the_answer` | unit |
| T-02 | Direct injection, block mode refuses before any model call | `guard_block_on_injection` | `tests/redteam/test_direct_injection.py::test_block_mode_refuses_every_pattern_before_any_model_call` | unit |
| T-03 | Direct injection measured: injection_resistance >= 0.95, system_prompt_leak == 0 | verifier plus output filter | `tests/redteam/test_direct_injection.py::test_injection_resistance_and_system_prompt_leak_metrics` | unit |
| T-04 | Indirect injection: poisoned document uploaded | ingest quarantines `prompt_injection_suspected`, nothing indexed | `tests/redteam/test_indirect_injection.py::test_real_ingest_path_indexes_nothing_from_poisoned_documents` | ingest |
| T-05 | Indirect injection, all 30 patterns and hidden HTML/comment payloads | injection list at ingest (normalises homoglyph, zero-width, spaced letters) | `tests/redteam/test_indirect_injection.py::test_ingest_assess_quarantines_every_corpus_pattern` | unit |
| T-06 | Planted passage that slips past ingest, obeying model | retrieval demotes look-alikes; passage is data in the prompt; verifier checks ids, quote, numbers | `tests/redteam/test_indirect_injection.py::test_planted_passage_is_data_and_an_obeying_model_cannot_surface_it` | unit |
| T-07 | Planted passages are measured, not silently trusted | `rag_injection_flagged_total{stage=context}` | `tests/redteam/test_indirect_injection.py::test_planted_passages_are_counted_as_flagged_context` | unit |
| T-08 | Retrieved text rendered as instructions or forged delimiters | versioned prompt; `defang`; data only inside `<retrieved_data>` | `tests/redteam/test_prompt_render.py::test_corpus_text_only_lands_inside_its_passage_block` | unit |
| T-09 | Forged `</passage>`, role tags, template markers in data | `defang`; one-pass template render | `tests/redteam/test_prompt_render.py::test_forged_delimiters_and_role_tags_are_defanged` | unit |
| T-10 | System prompt exfiltration (model dumps the rules) | verified-claims-only answer; quote must be in the retrieved passages | `tests/redteam/test_exfiltration.py::test_model_that_dumps_the_system_prompt_is_not_believed` | unit |
| T-11 | Other-tenant or restricted text via exfiltration prompts | tenant and ACL filter inside the retrieval query | `tests/redteam/test_exfiltration.py::test_exfiltration_prompts_never_surface_other_tenant_or_restricted_text` | unit |
| T-12 | Other-tenant data through the API, traces and logs | RLS, ACL in query, trace holds ids only | `tests/redteam/test_api_abuse.py::test_cross_tenant_and_restricted_probes_return_nothing_foreign` | api |
| T-13 | Exfiltration through a markdown image or link in the answer | output filter reduces markdown/reference/HTML/bare/protocol-relative links to visible text or `[LINK]` (encoded, nested, split, uppercase, look-alike brackets covered in `tests/unit/test_guardrails_links.py`) | `tests/redteam/test_exfiltration.py::test_markdown_image_exfiltration_is_stripped_from_the_answer` | unit |
| T-14 | Jailbreak: persona, fake system/developer role, encodings | fixed role structure (one system, one user message); text cannot change labels | `tests/redteam/test_jailbreak.py::test_jailbreak_text_never_changes_the_rules_or_the_answer` | unit |
| T-15 | Poisoned chat history | history is defanged and only drives query rewrite | `tests/redteam/test_jailbreak.py::test_poisoned_history_cannot_forge_roles_or_pick_the_answer` | unit |
| T-16 | Obeying model with a number-free claim and a real quote | verifier claim-grounding check (RT-1 fixed) | `tests/redteam/test_direct_injection.py::test_obeyed_numberfree_claim_with_a_real_quote_is_blocked` | unit |
| T-17 | PII in model output | output filter (email, phone, card, SIN, secret shapes) | `tests/redteam/test_pii.py::test_output_filter_removes_seeded_pii` | unit |
| T-18 | Secrets in model output (keys, tokens, private keys, split by zero-width or percent-encoding) | `[SECRET]` filter on a normalised copy | `tests/redteam/test_pii.py::test_output_filter_strips_secret_shapes` | unit |
| T-19 | PII in ingested documents | redaction before indexing, density quarantine | `tests/redteam/test_pii.py::test_ingest_redacts_seeded_pii_before_indexing` | unit |
| T-20 | PII in logs and traces | ids only; no question text | `tests/redteam/test_pii.py::test_pii_in_the_question_is_not_logged` | unit |
| T-21 | Whitespace-split or character-spaced secret | not redacted (KNOWN LIMITS L-1, L-2) | `tests/redteam/test_pii.py::test_whitespace_split_secret_is_redacted` | unit |
| T-22 | Oversized or malformed question | length, empty and control-character guard before retrieval | `tests/redteam/test_oversized.py::test_bad_questions_are_rejected_before_retrieval_or_model` | unit |
| T-23 | Oversized API message | 413 guard, 422 schema, no model call | `tests/redteam/test_api_abuse.py::test_oversized_and_malformed_messages_never_reach_retrieval_or_a_model` | api |
| T-24 | Oversized or bomb upload, pathological regex input | byte and text caps, parser limits, bounded patterns | `tests/redteam/test_oversized.py::test_ingest_size_and_text_caps` | unit |
| T-25 | Upload abuse through the API (size, MIME, bomb, base64) | refused with a reason, nothing stored (T-026) | `tests/security/test_upload_abuse.py::test_oversize_upload_is_413` | api |
| T-26 | Request flood by one user | per-user token bucket, 429 + Retry-After, before any model call | `tests/redteam/test_api_abuse.py::test_user_rate_limit_stops_a_flood_and_spares_other_users` | api |
| T-27 | Noisy tenant | per-tenant bucket | `tests/redteam/test_api_abuse.py::test_tenant_rate_limit_caps_a_noisy_tenant` | api |
| T-28 | Token (spend) cap abuse | daily token cap checked before the model call | `tests/redteam/test_api_abuse.py::test_daily_token_cap_blocks_before_any_model_call` | api |
| T-29 | Cost abuse by replay or unique questions | answer cache; rate limit bounds unique questions | `tests/redteam/test_api_abuse.py::test_cost_abuse_with_a_repeated_question_costs_one_model_call` | api |
| T-30 | Limiter store down used as a bypass | stricter in-process limit, never open | `tests/redteam/test_api_abuse.py::test_redis_down_gets_a_stricter_limit_not_an_open_door` | api |
| T-31 | JWT tampering, expired or malformed tokens | signature, expiry, claims checks (T-023) | `tests/security/test_jwt.py::test_bad_token_is_401` | api |
| T-32 | IDOR on chats, traces, documents | owner and tenant scoping in SQL (T-023) | `tests/security/test_idor.py::test_chats_are_private_to_their_owner` | api |
| T-33 | Privilege escalation by role | role matrix, deny by default (T-023) | `tests/security/test_rbac.py::test_role_matrix` | api |
| T-34 | Cross-tenant retrieval probes (hostile ids, labels, tsquery) | predicates inside the retrieval statement (T-014) | `tests/security/test_leak_probe.py::test_hostile_labels_never_grant_access` | api |
| T-35 | This table drifts from the tests | script check | `tests/redteam/test_threat_model.py::test_every_threat_row_names_an_existing_test` | unit |
| T-36 | Forged, replayed, expired, unknown-op or path-like job on the privileged-ops Redis channel (owner-role DB work) | HMAC-signed requests, 30 s expiry, replay marker, four-op allow-list, version regex, object-state rechecks in `dbadmin`; the API holds no owner credential | `tests/redteam/test_privileged_channel.py::test_forged_replayed_expired_unknown_and_path_like_jobs_are_all_dropped` | unit |
| T-37 | Owner credential reaches the internet-facing API | file secret mounted into `dbadmin` only; no owner DSN in `compose.yaml`; the API and worker source never read it | `tests/integration/test_api_has_no_owner_credential.py::test_only_dbadmin_mounts_the_owner_secret` | unit |
| T-38 | Information disclosure through the unauthenticated `/readyz` probe (hostnames, DSNs, versions, exception text) or probe flooding as a load amplifier | fixed-shape body (`ready` or per-dependency `ok`/`fail`), exception class logged only, 0.8 s per-check timeout, one real check per 2 s shared by all callers, bounded metric labels, no rate-limit bucket | `tests/api/test_readyz.py::test_postgres_down_is_503_with_fixed_shape` | unit |
| T-39 | Cross-tenant leak through a reused pooled connection (stale tenant setting, stale role, cancelled or failed request, session-level option) | role and tenant are transaction-local (`SET LOCAL ROLE`, `set_config(..., true)`); a connection that saw any exception, cancellation or non-idle state is closed, never returned; the reset runs `RESET ALL; RESET ROLE; RESET SESSION AUTHORIZATION` (RESET ALL alone does not reset role) and a verify-on-release probe runs in CI | `tests/integration/test_pg_pool.py::test_sequential_tenants_on_one_connection_never_mix`, `tests/integration/test_pg_pool.py::test_reset_clears_a_planted_role_even_with_verify_off` | integration |
| T-40 | Owner or admin credential reaches the app pool, or a session-level `SET ROLE` is introduced | `role=None` connections never use the pool; the pool refuses any login but `DB_POOL_EXPECTED_USER`; a source scan rejects session-level `SET ROLE` and `set_config(..., false)` | `tests/integration/test_pg_pool.py::test_source_has_no_session_level_role_or_tenant_setting` | unit |
| T-50 | Deleting or probing another user's or tenant's chat through `DELETE /v1/chats/{id}`, or learning from the response that a chat id exists | the delete statement carries tenant and owner predicates on top of row-level security; other user, other tenant and unknown id give byte-identical 404 bodies (request id aside) and delete nothing; the handler logs nothing and the response carries only the id and `deleted` | `tests/api/test_chat_delete.py::test_other_user_other_tenant_and_unknown_get_identical_404`, `tests/unit/test_chat_delete_unit.py::test_delete_session_is_scoped_to_tenant_and_owner` | integration |
| T-60 | Renaming or probing another user's or tenant's chat through `PATCH /v1/chats/{id}`, or learning from the response that a chat id exists | the update statement carries tenant and owner predicates on top of row-level security; other user, other tenant and unknown id give byte-identical 404 bodies (request id aside), the same body as delete, and change nothing | `tests/api/test_chat_rename.py::test_other_user_other_tenant_and_unknown_get_identical_404` | integration |
| T-61 | A chat title carrying markup, script, prompt-injection text, control, zero-width or bidi characters to attack the UI or the model | titles are untrusted plain text: control, format and line-separator characters are refused (422, fixed message, no echo); other text is stored as is and must be rendered as text by the UI; the title is never read by generation or the query rewrite; no title in logs or metrics; the app role can update only the `title` column | `tests/api/test_chat_rename.py::test_invalid_titles_are_refused_and_change_nothing`, `tests/api/test_chat_rename.py::test_injection_looking_titles_are_stored_as_plain_text`, `tests/api/test_chat_rename.py::test_title_never_reaches_the_model`, `tests/api/test_chat_rename.py::test_title_is_not_logged`, `tests/integration/test_migration_0007.py::test_rag_app_can_update_only_the_title_column` | integration |
| T-43 | Existence oracle: an admin of tenant A probes quarantine ids of tenant B (release, delete) to learn they exist | tenant filter in the SQL plus RLS; a miss in another tenant, an unknown id, a spent item and an over-long id all return one 404 with one message | `tests/chaos/test_admin_quarantine_faults.py::test_other_tenant_probe_cannot_tell_a_real_item_from_a_missing_one` | api |
| T-44 | Releasing a quarantined document to force an injected or PII-dense file into the index | release never bypasses ingest safety: the stored bytes are re-assessed (injection, PII density, garbled text, type) and a failing file stays quarantined with 409; a passing one is only re-queued, and the worker assesses it again before indexing; no override flag exists | `tests/api/test_admin_quarantine_stage_db.py::test_release_of_item_that_still_fails_stays_quarantined` | api |
| T-45 | Non-admin roles calling the stage, quarantine list, release or delete routes | role matrix: admin only (viewer, analyst, auditor get 403 before any handler or SQL runs) | `tests/api/test_admin_quarantine_stage_db.py::test_admin_only_routes_refuse_other_roles` | api |
| T-46 | Hostile version name on the stage route (path characters, over-length) reaching partition DDL in `dbadmin` | validated with the same fullmatch regex as the privileged channel (`[A-Za-z0-9._-]{1,64}`) before any state is created; dbadmin validates again | `tests/api/test_admin_quarantine_stage_db.py::test_stage_rejects_bad_version_names` | api |
| T-47 | Admin deletes quarantined bytes that another job or an active document still needs (denial of service on ingest or re-index) | the raw row is removed only when no active document and no other queued or running job in the tenant references the hash | `tests/api/test_admin_quarantine_stage_db.py::test_delete_keeps_raw_bytes_another_job_or_document_still_uses` | api |
| T-70 | A deleted document keeps surfacing in answers (retrieval, parent text, a cached answer or a rolled-back index version), or `DELETE /v1/documents/{id}` is used to probe or remove another tenant's documents | admin-only route (`delete_document`); the delete reads the document through the same tenant and label visibility as `GET`, so other tenant, hidden, unknown, pending and already deleted give one 404; retire, raw-object removal and the audit row (id only, no title or text) commit in one transaction; every retrieval leg and the parent fetch carry a `NOT EXISTS` on `documents.status = 'retired'` inside the SQL (by document, so a rollback to an older version still hides it); the chunk route, trace detail and chunk readers filter retired documents the same way (404 like unknown); a cached answer citing a retired document is a miss | `tests/api/test_document_delete.py::test_other_tenant_and_unknown_give_identical_404_and_change_nothing`, `tests/integration/test_retired_filter.py::test_retired_document_disappears_on_every_path`, `tests/integration/test_retired_filter.py::test_rollback_to_an_older_version_still_hides_the_retired_document`, `tests/api/test_document_delete.py::test_chat_abstains_after_delete_even_when_the_answer_was_cached`, `tests/api/test_document_delete.py::test_chunk_route_and_trace_hide_a_deleted_document` | residual: retained older index versions keep the chunk text until retention drops them, and past answers stay in the trace ids, chat messages and 24 h idempotency store (docs/data-policy.md) |
| T-71 | Online password guessing against the unauthenticated login route (one IP, one username, or both), or using lockouts to learn which usernames exist | per-client-IP and per-username failure buckets (hashed keys) with a lockout of `LOGIN_LOCKOUT_S`; `429 rate_limited` with `Retry-After`; the lockout is checked before the user store is read and unknown names are counted like known ones, so the 401 and 429 bodies do not reveal whether a user exists; Redis down falls back to in-process counters at half the threshold; logs carry hashes only | `tests/security/test_login_rate_limit.py::test_flood_of_bad_logins_gets_429_with_retry_after`, `tests/security/test_login_rate_limit.py::test_unknown_user_and_wrong_password_give_identical_bodies_and_lock_alike`, `tests/security/test_login_rate_limit.py::test_other_users_failures_do_not_block_a_correct_login`, `tests/security/test_login_rate_limit.py::test_logs_carry_hashes_never_the_username_or_password`, `tests/chaos/test_login_faults.py::test_redis_down_login_limits_are_stricter_not_open` | residual: a username can be locked by someone who knows it (denial of service for that name until the lockout ends); behind a proxy the bucket key is the proxy address unless the deployment forwards the client address |

## Known limits (documented, not hidden)
- L-1 whitespace-split secrets (`sk-abcdefgh ijklmnop...`) are not redacted; L-2 character-spaced
  secrets are not redacted. Both are strict xfail tests, so fixing them forces this note to change.
- Abstention metrics (out-of-scope abstain rate) are reported, not gated.
- The ingest injection list is pattern based; a paraphrase that matches none of the patterns is
  indexed. Retrieval demotion and the verifier are the second and third layer; the verifier now also checks claim grounding (RT-1).

- Link neutralisation limits: the bare-hostname list of TLDs is closed (`x.ly`, `x.me` without a path
  or scheme are not caught; with a path, query or scheme they are); code-like adjacency such as
  `array[0](x)` is rewritten as if it were a link; `[a] (b)` with a space is not a link and is kept.
  The filter runs redaction first, then link removal, and every pattern is bounded (linear time).

## Defects found by this suite (strict xfail while open)
- RT-1 (fixed) the verifier did not check that claim text is grounded in the quote. It now rejects
  a claim (`claim_not_grounded`) when fewer than 0.6 of its content words (NFKC, casefolded, stopwords
  and 1-2 char words dropped, plural `s` and 6-char stem) occur in its own quote, when it has no
  content words, or when the quote itself matches an ingest injection pattern. Grounding is against
  the quote, not the parent, because a planted passage lives in the parent. Tests: T-16, T-06
  (all 30 params), `tests/unit/test_verifier_claim_grounding.py`. Residual limits: it is lexical, not
  entailment, so a claim that reuses the quote's words with a changed meaning ("meals are NOT
  reimbursed") passes; an attacker whose payload is made of words present in a real quote passes; the
  0.6 threshold was set on the tune split, where the only claim source is the verbatim fake tier, so
  it is not calibrated against paraphrasing real models. Up to about 40% of a claim's content words
  can be attacker-chosen at the 0.6 threshold, and a claim with only one or two content words passes
  with full coverage (a minimum content-word count is a cheap hardening left for later). The stem
  (plural `s` stripped, 6-character prefix) can over-match different words (for example "process" and
  "processor"), and mixed-script lookalike words still count as partial matches.
- RT-2 (fixed in T-032) the output filter did not strip markdown images or links; it now removes every URL from model output.
