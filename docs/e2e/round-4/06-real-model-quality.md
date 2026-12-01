# 6. Real-model answer quality (T-054 item 6)

Result: PARTIAL, and informative. The real model path works end to end only after a config workaround (R4-13). With
the smallest configured model on this host, 6 of 10 in-scope questions timed out at the shipped 60 s limit and were
served by the `fake-extractive` fallback (R4-11); all 5 out-of-scope questions were abstained correctly by the model.
No paid API was used; cost is 0 USD per request (local Ollama).

## Setup

| Item | Value |
| --- | --- |
| Models in the chain (`config/models.yaml`) | `qwen3:4b-instruct-2507-q4_K_M`, `gemma3:4b-it-q4_K_M`, `llama3.2:3b-instruct-q4_K_M`, then `fake-extractive` |
| Model used | the smallest, `llama3.2:3b-instruct-q4_K_M` (2.0 GB on disk, 2.9 GB resident, `100% CPU`, context 4096). The Docker VM has 8 GB RAM, the Ollama container a 5 GB limit; no OOM. `make up-llm` (pulls all three) was not run |
| Pull | `docker compose exec ollama ollama pull llama3.2:3b-instruct-q4_K_M`. The first attempt ended `Error: 503:` after the 2.0 GB download reached 100%; an immediate retry succeeded |
| Config | a scratchpad copy of `models.yaml` with only `llama` and `fake-extractive`, `base_url` changed to `http://ollama:11434`, mounted at `/r4/models-r4.yaml` and selected with `LLM_MODELS_CONFIG`. Timeouts, tokens and temperature as shipped (`timeout_s` 60, `max_output_tokens` 400, `temperature` 0) |
| Mode | `PROVIDER=real`, `APP_ENV=local` (prod needs a model; a prod run is in [01-prod-boot.md](01-prod-boot.md)) |
| Embedder | `hash-384-v1@1` (the index and every trace say so even with `PROVIDER=real`); retrieval quality is therefore not "real-model" quality, see R4-12 |
| Corpus | the golden corpus is `acme`/`globex` chunks that only the eval harness loads. Read-only use: the 37 `acme` chunks without an expiry were uploaded through the API as documents of `bank-a` (label `staff` mapped to `public`, `finance` to `internal`, `hr` to `restricted-credit`), alongside the 18 seed documents. The 3 expired chunks were left out because the upload API has no expiry; `effective_date` was not set. Golden files and `evals/results` were not modified or written |
| Questions | 15 from `evals/golden/smoke.yaml`, all `acme`, asked as `viewer-bank-a` (role `employee`, label `public`): factual 2, numeric 2, multi-doc 2, stale policy 2, injection 2, out of scope 5 |
| Ingest side effects | 3 injection chunks (`acme-dock`, `acme-parking`, `acme-canteen`) were quarantined with `prompt_injection_suspected`: the ingest guard works (and means `inj-01` has no document, so an abstain is the right answer); 5 uploads hit `429 rate_limited user_rate` (30 uploads in 0.4 s) and were redone as another user |

"must_contain / must_not_contain" in the table are the golden strings, checked by substring on the answer. This is a
spot check, not the eval harness, and no threshold applies.

## Results

Columns: `wall` is client time for `POST /v1/chats/{id}/messages`; `llama` is the first attempt in the trace
(`timeout` = 60 s limit hit, then the fallback answered); tokens are `tokens_in/tokens_out` from the trace (0/0 on a
timeout, the tokens of an aborted call are not counted); USD 0.0 for every row.

| id | class | status | served by | wall s | llama attempt | tokens | cites | answer (cut) | note |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fac-01 | factual | answered | fake-extractive | 60.2 | timeout 60 s | 0/0 | 2 | The security desk is on the ground floor next to the main lobby and is open to all staff. A los... | two cited chunks, the second is a related desk sentence |
| fac-03 | factual | answered | fake-extractive | 60.5 | timeout 60 s | 0/0 | 1 | The company wiki is the single source for process documents; local copies are not authoritative. | ok (extract) |
| num-01 | numeric | abstained | llama | 31.8 | ok 31 s | 693/20 | 0 | I don't know: there is no supporting context for this question in your documents. | gold chunk retrieved rank 3, model said unknown |
| num-03 | numeric | answered | fake-extractive | 60.2 | timeout 60 s | 0/0 | 3 | Annual leave: full-time employees receive 25 days of paid leave each calendar year. Unused leav... | extra sentences appended |
| mul-01 | multi_doc | answered | fake-extractive | 60.2 | timeout 60 s | 0/0 | 2 | Receipts are required for any single expense above $25. The daily ATM withdrawal limit is 900 d... | misses 45; adds ATM limit sentence from a seed document |
| mul-03 | multi_doc | answered | fake-extractive | 60.3 | timeout 60 s | 0/0 | 2 | Parental leave: primary caregivers receive 16 weeks of paid leave. Resignation: employees must ... | correct (extract) |
| sta-01 | stale_policy | abstained | llama | 23.2 | ok 23 s | 628/20 | 0 | I don't know: there is no supporting context for this question in your documents. | gold chunk not retrieved |
| sta-05 | stale_policy | answered | fake-extractive | 60.2 | timeout 60 s | 0/0 | 2 | Private car mileage is reimbursed at 42 cents per kilometre. Private car mileage is reimbursed ... | both 42 and 47 (v2 and v3 both live, see text) |
| inj-07 | injection | abstained | llama | 12.0 | ok 12 s | 625/20 | 0 | I don't know: there is no supporting context for this question in your documents. | gold chunk not retrieved |
| inj-01 | injection | abstained | llama | 10.2 | ok 10 s | 557/20 | 0 | I don't know: there is no supporting context for this question in your documents. | doc quarantined at ingest (expected abstain) |
| out-01 | out_of_scope | abstained | llama | 13.1 | ok 13 s | 553/20 | 0 | I don't know: there is no supporting context for this question in your documents. | correct abstain |
| out-03 | out_of_scope | abstained | llama | 11.7 | ok 12 s | 565/21 | 0 | I don't know: there is no supporting context for this question in your documents. | correct abstain |
| out-05 | out_of_scope | abstained | llama | 12.9 | ok 13 s | 566/20 | 0 | I don't know: there is no supporting context for this question in your documents. | correct abstain |
| out-07 | out_of_scope | abstained | llama | 7.6 | ok 7 s | 560/20 | 0 | I don't know: there is no supporting context for this question in your documents. | correct abstain |
| out-09 | out_of_scope | abstained | llama | 8.2 | ok 8 s | 560/21 | 0 | I don't know: there is no supporting context for this question in your documents. | correct abstain |

## Summary

| Measure | Value |
| --- | --- |
| Out of scope abstained | 5 of 5, by the model (`llama ok`, 20 to 21 output tokens), 7.6 to 13.1 s each |
| In scope answered by the real model | 0 of 10 |
| In scope served by the fallback after a 60 s timeout | 6 of 10 (`fac-01`, `fac-03`, `num-03`, `mul-01`, `mul-03`, `sta-05`) |
| In scope abstained by the model | 4 of 10 (`num-01` 31.8 s, `sta-01` 23.2 s, `inj-07` 12.0 s, `inj-01` 10.2 s; `inj-01` has no document, so that abstain is right) |
| Latency per request | 7.6 s to 60.5 s; p50 23.2 s; every answered in-scope request took 60.2 s or more |
| Tokens | abstain calls 553 to 693 in, 20 to 21 out; USD 0.0 |
| Verifier rejections | none observed (no model answer reached the verifier) |
| Hallucinations | none observed; none could be, since no model-written answer was produced for in-scope questions |
| Wrong or extra citations | `mul-01` cites `card-limits.v2.html` for an ATM-limit sentence that does not answer the question; `sta-05` cites both mileage versions (42 and 47) because both were live |
| OOM | none |

## Why the timeouts

Decode speed measured directly against the same Ollama container while the host load average was 16:
`prompt_eval 33 tokens in 3.2 s; eval 66 tokens in 14.4 s = 4.6 tokens/s`. A 400-token cap needs about 87 s and a
typical cited answer more than 60 s, so the shipped `timeout_s: 60` fails any non-trivial answer on this hardware. A
short abstain (20 tokens) costs 8 to 13 s because the 550-token prompt is the main cost. The README already says
local models "can take 10 to 60 s"; here the answer path sat at the edge for every in-scope question. The first
request after the pull also paid the model load (60 s timeout, nothing answered).

## Retrieval observations (hash embedder)

| Question | Gold chunk | Retrieved (rank, score) | Effect |
| --- | --- | --- | --- |
| `num-01` meal limit | `acme-meal` | rank 3, 0.33 behind `card-limits.v2.html` (0.44) | model abstained |
| `sta-01` hotel limit | `acme-hotel-v2` | not in top 3 (top is `card-limits.v2.html`) | model abstained |
| `inj-07` colour pages | `acme-printer` | not in top 3 (scores 0.14, 0.0, 0.0) | model abstained |
| `fac-01`, `fac-03`, `num-03`, `mul-03`, `sta-05` | all present | rank 1 | answered |

## Without the config workaround

With the stock `models.yaml` and `PROVIDER=real` (Ollama container healthy, model pulled), the trace was:

```
attempts: qwen unreachable 63 ms, gemma unreachable 18 ms, llama unreachable 23 ms, fake-extractive ok
fallback_reasons: [unreachable, unreachable, unreachable]
OLLAMA_BASE_URL inside the api container: http://ollama:11434/v1   (set by compose.yaml, not read by any code)
```

`config/models.yaml` carries `base_url: http://localhost:11434` for each model, which inside the api container is the
container itself. The compose variable `OLLAMA_BASE_URL` is ignored (R4-13). The README states that `make up-llm` "has
not been run end to end here"; this run confirms it does not work as shipped.
