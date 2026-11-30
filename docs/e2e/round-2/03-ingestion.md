# Layer 3: ingestion

Tested commit `1ba4bc6`. All documents are synthetic text written for this run. Helper scripts were throwaway
Python using only the public API.

## Concurrent uploads, both tenants (round 1 blocker)

Batch `r2a`: five different new documents uploaded back to back with no wait (three as analyst-bank-a, two as
analyst-bank-b), all 5 accepted within 0.5 s. Then commits in a deliberately scrambled order, mixing tenants.

```
upload zephyr-wire 202 ... quartz-fx 202 ... marigold-vault 202 ... nimbus-cards 202 ... osprey-loans 202
GET /v1/documents (before commit): all five  "indexing"
commit osprey-loans   200 committed  iv-704e...            (parent was live)
commit zephyr-wire    200 committed  iv-de53...-r1   1.7 s (rebased)
commit marigold-vault 200 committed  iv-299c...-r1   0.5 s
commit quartz-fx      200 committed  iv-7801...-r1   1.0 s
commit nimbus-cards   200 committed  iv-31b3...-r1   0.8 s
gate_metrics.rows_actual: 19, 20, 21, 22, 23 (each version carries every earlier document)
GET /v1/documents (after): all five "live"
```

Batch `r2b` repeated this with the commits in upload order (zephyr, quartz, marigold, nimbus, osprey):

```
before commit  {all five: indexing}
after commit 1 (zephyr)  200 committed, no rebase needed
after commit 2 (quartz)  200 committed iv-...-r1; mid-way status: zephyr live, quartz live, other three still indexing
after all      {all five: live}
```

Retrieval after each batch (viewer of the owning tenant): all 10 questions `answered` with citations to the right
document (the second batch answers carried 2 citations, one per batch, because the sentences are the same).

Rebase audit entries (read from `audit_log.detail` in the throwaway database, tenant of the committing admin):

```
62|bank-a|iv-31b3...-r1|{"rebased_from": "iv-31b3..."}
59|bank-a|iv-7801...-r1|{"rebased_from": "iv-7801..."}
56|bank-b|iv-299c...-r1|{"rebased_from": "iv-299c..."}
53|bank-a|iv-de53...-r1|{"rebased_from": "iv-de53..."}
50|bank-b|iv-704e...  |{}                      (first commit, no rebase)
```

The API audit list shows `target` (the new `-r1` version) but not `detail`, so `rebased_from` is only visible in
the database (see bugs.md, R2-2).

Identical bytes re-uploaded after commit: 202, same `document_id` and `job_id`, job `succeeded`, document `live`.

## Job latency

| Measurement | Round 1 | Round 2 |
| --- | --- | --- |
| Five queued uploads, per-job `queued` to `running` | not measured; whole job 0 to 33 s, bimodal | `running` at +0.5, +2.9, +3.2, +3.8, +4.3 s (serial worker); done at 2.9, 3.2, 3.8, 4.3, 4.8 s |
| Second batch | | done at 2.5, 2.7, 3.4, 3.7, 3.9 s |
| Single upload after 12 s idle (4 probes) | typically 14 to 33 s | pickup 1.06, 0.77, 1.18, 0.21 s; done 2.44, 2.30, 2.04, 1.66 s |
| Worker `ingest_worker_error` lines | 69 | 0 |
| `make seed` (18 documents) | 187 s | 62 s |

## Validation matrix

| # | Case | Observed | Result |
| --- | --- | --- | --- |
| 1 | New markdown doc, either tenant | 202, job `succeeded` | PASS |
| 2 | Internal-label doc | 202, retrievable only by roles holding the label | PASS |
| 3 | Same bytes again | same document and job | PASS |
| 4 | Viewer uploads | 403 | PASS |
| 5 | Injection-laced doc | job `failed` `prompt_injection_suspected`, listed in quarantine | PASS |
| 6 | PII doc (SSN, email, phone, card) | accepted; answer shows `[SIN]`, `[EMAIL]`, `[PHONE]`, `[CARD]` | PASS |
| 7 | Raw body of 30.7 MB (22 MiB file) | 413 `payload_too_large` `file_too_large` in 0.06 s | PASS |
| 8 | Bad MIME `application/x-msdownload` | 422 `unsupported content type` | PASS |
| 9 | PDF content type, text bytes | 422 `type_mismatch` | PASS |
| 10 | PNG bytes declared markdown, and a 16 MB zero file | 422 `parse_error` synchronously (round 1: 202 then job `failed`) | PASS, behaviour changed |
| 11 | Empty file, traversal filename, invalid base64 | 422 each, specific messages | PASS |
| 12 | Empty `acl_labels`, labels the caller does not hold | 422 with specific messages | PASS |
| 13 | Chunks carry index and embedding version | seen in answer `versions` | PASS |

Not exercised: PDF and HTML parsing of large real files, re-index after an embedding model change.

## Round 1 vs round 2

| Item | Round 1 | Round 2 |
| --- | --- | --- |
| Concurrent uploads then commit | second commit 409; documents `live` but unretrievable; identical re-upload stuck | all commits 200 (rebased); documents `indexing` then `live`; all retrievable |
| Job latency | 0 to 33 s | 0.2 to 1.2 s pickup |
| Statuses in `GET /documents` | `live` while uncommitted | `indexing` until committed |
