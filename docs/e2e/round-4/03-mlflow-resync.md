# 3. MLflow re-sync after an outage (T-054 item 3, issue #103)

Result: PASS (sync catches up, no duplicates), with two findings (R4-3, R4-4).

Setup: default dev stack (`PROVIDER=fake`, project `r4stack`), `make seed` (18 documents, 19 index versions, all
`mlflow_synced=true`) and `make demo` (7 of 7). Registry before: 19 `READY` versions of `rag-index-policy`, aliases
`candidate=19`, `champion=18`.

| Step | Command or action | Observed |
| --- | --- | --- |
| 1 | `docker compose stop mlflow` (only that container) | stopped 19:56:23 local |
| 2 | upload 3 documents as analyst-bank-a, commit as admin-bank-a (first and second commit succeeded; MLflow down) | upload 202 each; ingest jobs `succeeded`; commit 200 `committed`; worker and api log `mlflow register failed: TimeoutError` |
| 3 | `GET /v1/admin/index/versions` | 21 versions, `mlflow_synced` false on 2 (19 true) |
| 4 | `docker compose start mlflow` | started 20:06:35 (about 10 min after the stop) |
| 5 | poll every 15 s | +0 s false 2; +15 s true 20, false 2 (one new version staged); +30 s `{True: 22}` |
| 6 | MLflow REST `model-versions/search?filter=name='rag-index-policy'` | 22 versions, all `READY`; `index_version` tag distinct on 22 of 22: no duplicates |

The restart needed no manual action: the worker's periodic sync registered the missing versions within 30 s of
MLflow becoming reachable. Ingest and commit stayed available for the whole outage (MLflow is not on the api request
path), as designed.

Findings:

- R4-3: while MLflow is down every ingest job is slowed by serial `mlflow register failed: TimeoutError` retries in the
  single worker. Job 1 of the outage took 11 s, but job 3 stayed `running` for more than 5 minutes (01:03:15 to after
  01:06:26 UTC) and finished only after MLflow came back. Uploads queue behind it.
- R4-4: after the catch-up the aliases read `candidate=21, champion=21` while version 22 (`iv-df49560e0ac5`) is the
  newest staged one, so the `candidate` alias lags a late-synced version.
