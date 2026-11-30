# Layer 2: auth and public endpoints

All calls against `http://127.0.0.1:8000`, `APP_ENV=local`, tested commit `034ff0439a30`. The seed password is the
dev placeholder documented in `docs/running.md` (masked here).

| Check | Observed | Result |
| --- | --- | --- |
| Login, 8 users (viewer, analyst, admin, auditor for both tenants) | 200 for all (0.3 to 2 s under load) | PASS |
| `GET /v1/me` analyst-bank-a | `{"tenant_id":"bank-a","roles":["analyst"],"labels":["internal","public"]}` | PASS |
| Wrong password, unknown user | 401 `invalid credentials`, same body shape | PASS |
| Brute force, 7 bad logins for `viewer2-bank-b` | attempts 1 to 5: 401; 6 and 7: 429 `rate_limited`, `Retry-After: 300` | PASS |
| Correct password while locked | 429, `Retry-After: 300` (lockout also blocks the real user, by design) | PASS |
| No token / garbage token on `/v1/me`, `/v1/documents`, `/v1/admin/audit` | 401 each | PASS |
| `/healthz`, `/readyz`, `/metrics` | 200 (357, 661, 146 ms on a loaded host) | PASS |
| `/docs`, `/openapi.json`, `/v1/config` | 200 (documented: off only with `APP_ENV=prod`) | PASS |
| `GET /` | 404 JSON `route not found` (UI is not served, documented) | PASS |
| `X-Request-ID` echo | echoed | PASS |
| Tenant isolation, document lists | viewer-bank-a sees 4 documents, viewer-bank-b 3, no shared id; bank-b `GET` of a bank-a document id: 404 | PASS |
| Role probes | viewer upload 403, viewer audit 403, analyst audit 403 | PASS |

Not exercised: `APP_ENV=prod` behaviour (docs and metrics off, boot guards); the stack runs `APP_ENV=local`.

## Round 2 vs round 3

| Item | Round 2 | Round 3 |
| --- | --- | --- |
| Login, wrong password, lockout (429 at the 6th, `Retry-After` 300), 401s, health | pass | pass, identical results |
| Isolation and role probes | pass | pass |
| `service_links` mlflow port | stale after override (documented) | still `http://localhost:5000` in `/v1/admin/system/health` after `MLFLOW_PORT=15001` (documented, unchanged) |
