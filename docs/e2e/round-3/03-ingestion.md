# Layer 3: ingestion

Tested commit `034ff0439a30`. All documents are synthetic text written for this run (a one-line fact repeated six
times, so each is retrievable by its own question). Helper scripts were throwaway Python using only the public API.

## Batch 1: eight uploads, no waits, both tenants (3 + 3 + 2)

```
upload Heron Wire Cutoff       analyst-bank-a 202  +1.93 s   (first call includes a login-cold start)
upload Lynx Card Reissue       analyst-bank-a 202  +2.29 s
upload Basil Escrow Fees       analyst-bank-a 202  +2.39 s
upload Cobalt Remit Window     analyst-bank-b 202  +2.44 s
upload Sorrel Overdraft Grace  analyst-bank-b 202  +2.65 s
upload Tamarind Audit Cycle    analyst-bank-b 202  +2.76 s
upload Quince Branch Hours     analyst-bank-a 202  +2.86 s
upload Umber Dispute Limit     analyst-bank-b 202  +2.92 s
```

All eight accepted in 2.9 s. Worker (serial): first job `running` at +3.3 s (pickup about 1 s after `created_at`
17:23:20.85 to `updated_at` 17:23:21.8), the rest `queued` until their turn:

```
+11.2 s Heron succeeded     +14.3 s Lynx succeeded      +16.3 s Basil succeeded     +18.4 s Cobalt succeeded
+19.3 s Sorrel succeeded    +20.4 s Tamarind succeeded  +22.7 s Quince succeeded    +25.5 s Umber succeeded
```

Eight staged versions appeared, all with the same parent (the live seed version). Before any commit every new
document listed as not live (`received`, then `indexing`). Commits in a scrambled order, mixing tenants, by admin-bank-a
(the commit route is global, not per tenant):

```
commit #3 (Cobalt)  200 committed  iv-9ab91c8b...         5.4 s  (parent was live, no rebase)
commit #0 (Heron)   200 committed  iv-a8a6c587...-r1      4.9 s
commit #6 (Quince)  200 committed  iv-2604710c...-r1      6.4 s
commit #1 (Lynx)    200 committed  iv-cf34b8fe...-r1      3.0 s
commit #7 (Umber)   200 committed  iv-6ce03a48...-r1      4.5 s
commit #2 (Basil)   200 committed  iv-52e23091...-r1      4.2 s
commit #5 (Tamarind) 200 committed iv-42454151...-r1      2.3 s
commit #4 (Sorrel)  200 committed  iv-e86d52e6...-r1      1.5 s
```

No 409 anywhere. After the last commit the four bank-a documents list as `live` (the status check I scripted for the bank-b
documents matched on the wrong field, so bank-b is shown by retrieval only) and all eight questions are answered
with the right fact (layer 4).

## Batch 2: four uploads, commits in upload order, status after every commit

```
before commit:   Sable indexing, Ochre indexing, Fennel indexing, Indigo indexing
commit 1 (Sable)  200 committed (no rebase)   4.0 s   Sable live, others indexing
commit 2 (Ochre)  200 committed ...-r1        3.5 s   Sable, Ochre live
commit 3 (Fennel) 200 committed ...-r1        1.6 s   three live
commit 4 (Indigo) 200 committed ...-r1        1.4 s   all four live
```

All four answered with their own document cited (first citation is the uploaded document).

## Idempotent re-upload

Same bytes, same title, same user after commit: 202, same `document_id` and same `job_id` as the first upload, job
`succeeded`, document `live`, staged-version count unchanged (10 before and after). PASS.

## Delete and re-index

| Step | Result |
| --- | --- |
| analyst deletes Ochre | 403 |
| admin-bank-b deletes Ochre | 200 `{"status":"deleted"}` |
| viewer-bank-b asks the Ochre question | `answered`, but with an unrelated bank-b document (`doc-cf628c...`); no citation of the deleted document and the "10:05" text is absent (fake mode returns weak extracts instead of abstaining, see R2-5) |
| `GET` document, `GET` chunk after delete | 404, 404 |
| analyst re-uploads the same bytes | 202, same `document_id` (id is derived from the bytes), job `succeeded` in 2.4 s, status `live` |
| ask again before any commit | answered with the re-uploaded document and the right text |
| admin commit of the staged version | 200 `committed` in 1.2 s |

Second run on a bank-a document (Sable): before delete `live`, after delete listing 404 and the question `abstained`;
after the analyst re-upload the job finished and the document was `live` and answered before any commit; the commit
then changed nothing visible. So an analyst can bring back a document an admin deleted, without an admin commit.
Logged as R3-4 in [bugs.md](bugs.md).

## Worker pickup and job latency

| Measurement | Round 1 | Round 2 | Round 3 |
| --- | --- | --- | --- |
| Eight queued uploads, first `running` | not measured | +0.5 s (five uploads) | +1 s after creation; all eight done in 25.8 s (round 2: five done in 4.8 s) |
| Per-job run time in the queue | 0 to 33 s, bimodal | 0.3 to 0.6 s | 0.8 to 7.9 s (median 2.1 s) |
| Single upload after 12 s idle, 4 probes | 14 to 33 s | pickup 1.06, 0.77, 1.18, 0.21 s; done 2.0 to 2.4 s | pickup 1.79, 2.26, 0.17, 0.37 s; done 24.2 (failed), 11.7, 3.7, 11.6 s |
| Commit | | 0.5 to 1.7 s | 1.2 to 6.4 s |
| Worker `ingest_worker_error` | 69 | 0 | 1 |

Host load average was 9 to 18 (round 2: 11 to 13). Each job now waits for a real MLflow model-version creation
(`Waiting up to 300 seconds for model version to finish creation` in the worker log), which round 2 never did because
the registration failed immediately, so part of the increase is the mirror working. The idle-poll error storm of
round 1 is gone; pickup stays near 1 s.

### One ingest job failed under load

Probe 0 (an idle upload at 17:35:35) failed after 24 s with `UpstreamUnavailable`. At the same moment the api logged
`redis_unavailable ... TimeoutError` (17:35:33) and the worker logged `mlflow register failed: TimeoutError`; the
Docker VM was stalled (the Redis, dbadmin and healthcheck timeouts all cluster there). The job is `failed` in
`ingest_jobs`, there is no retry, and `GET /v1/documents` lists the document as `indexing` forever (the web UI shows
`probe-0.md` as `indexing`). Re-uploading was not tried. Logged as R3-3.

## Validation matrix (unchanged code paths, spot check)

| # | Case | Observed | Result |
| --- | --- | --- | --- |
| 1 | New markdown doc, either tenant | 202, job `succeeded` | PASS |
| 2 | Viewer uploads | 403 | PASS |
| 3 | PII-like digits in text (probe documents) | accepted, `reason=pii_redacted redactions=8` in the worker log | PASS |
| 4 | Same bytes again | same document and job | PASS |
| 5 | Injection-laced document, 22 MiB body, bad MIME, mismatched type, empty, traversal filename | covered by the red-team suite, 409 passed (layer 7); not repeated by hand | PASS (via suite) |

Not exercised by hand: PDF and HTML parsing of large real files, re-index after an embedding model change.

## Round 2 vs round 3

| Item | Round 2 | Round 3 |
| --- | --- | --- |
| Concurrent uploads then commit | 10 documents, all commits 200 (rebased) | 12 documents (8 in scrambled order, 4 in order), all commits 200, none stuck |
| Statuses | `indexing` until committed, then `live` | same |
| Worker pickup | 0.2 to 1.2 s | 0.2 to 2.3 s (loaded host) |
| Failed job | none | 1 under a Docker stall, no retry (R3-3) |
| Delete then re-upload | not exercised | analyst re-upload revives the document without a commit (R3-4) |
