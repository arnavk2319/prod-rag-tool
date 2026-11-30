# Layer 2: auth and public endpoints

All calls against `http://127.0.0.1:8000`, `APP_ENV=local`, tested commit `1ba4bc6`. The seed password is the dev
placeholder documented in `docs/running.md` (masked here).

| Check | Observed | Result |
| --- | --- | --- |
| Login, 8 users (viewer, analyst, admin, auditor for both tenants) | 200 for all | PASS |
| `GET /v1/me` analyst-bank-a | `{"tenant_id":"bank-a","roles":["analyst"],"labels":["internal","public"]}` | PASS |
| Wrong password, unknown user | 401 `invalid credentials`, identical bodies | PASS |
| Brute force, 7 bad logins for `viewer2-bank-b` | attempts 1 to 5: 401; 6 and 7: 429 `rate_limited`, `retry-after: 300` | PASS |
| Correct password while locked | 429 (the lockout also blocks the real user, by design) | PASS |
| No token / garbage token on `/v1/me`, `/v1/documents`, `/v1/admin/audit` | 401 each | PASS |
| `/healthz`, `/readyz`, `/metrics` | 200 (7, 5, 10 ms) | PASS |
| `/docs`, `/openapi.json` | 200 (documented: off only with `APP_ENV=prod`) | PASS |
| `GET /v1/config` | 200; `service_links` still shows mlflow `http://localhost:5000` after the port override | PASS, documented caveat |
| `X-Request-ID` echo | echoed | PASS |
| Role probes elsewhere | viewer upload 403, analyst delete 403, analyst and viewer audit 403, auditor chunk read 403 | PASS |

Not exercised: `APP_ENV=prod` behaviour (docs and metrics off, boot guards); the stack runs `APP_ENV=local`.

## Round 1 vs round 2

| Item | Round 1 | Round 2 |
| --- | --- | --- |
| Login, wrong password, lockout, 401s, health | pass | pass, same results |
| Stale statement "no login rate limit yet" in `docs/auth.md` | present | removed (`docs/auth.md` now describes the limit) |
| `service_links` mlflow port | stale after override, undocumented | still stale, now documented in `docs/running.md` |
