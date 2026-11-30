# Layer 2: auth and public endpoints

Seeded users `<role>-<tenant>` log in with the dev placeholder password (masked here; it is not written in
`docs/auth.md`, see bug 8). All calls against `http://127.0.0.1:8000`, `APP_ENV=local`.

| Check | Command (abridged) | Observed | Result |
| --- | --- | --- | --- |
| Login, 7 users, both tenants | `POST /v1/auth/login` | 200, JWT returned for viewer/analyst/admin/auditor of bank-a and bank-b | PASS |
| `GET /v1/me` | analyst-bank-a | `{"tenant_id":"bank-a","roles":["analyst"],"labels":["internal","public"]}` | PASS |
| Wrong password | known user | 401 `invalid credentials` | PASS |
| Unknown user | `ghost` | 401, identical body | PASS |
| Brute force | 7 bad logins for `viewer2-bank-b` | attempts 1 to 5: 401; 6 and 7: 429 `rate_limited`, `Retry-After: 300`, `details.reason=login_user` | PASS |
| Correct password while locked | same user | 429, `Retry-After: 300` | PASS (note: lockout also blocks the real user) |
| No token / garbage token | `/v1/me`, `/v1/documents`, `/v1/admin/audit` | 401 | PASS |
| `GET /healthz` | | 200 in 0.07 s | PASS |
| `GET /readyz` | | 200 `{"status":"ready"}` in 0.9 s | PASS |
| `GET /metrics` | no auth, local env | 200 Prometheus text | PASS (documented: open outside prod) |
| `GET /docs`, `GET /openapi.json` | default env | 200, 28 paths | PASS (documented: only off with `APP_ENV=prod`; prod mode not exercised here) |
| `GET /v1/config` | anonymous | 200; `service_links` shows mlflow `http://localhost:5000` although the host port was overridden to 15001 | PASS with note, bug 10 |
| `X-Request-ID` echo | `X-Request-ID: e2e-req-1` | echoed in response header | PASS |

Roles probed elsewhere: viewer upload 403, analyst delete 403, analyst audit 403, viewer audit 403, auditor
chunk read 403 (see layers 3 to 6).

Not exercised: `APP_ENV=prod` behaviour (docs and `/metrics` 404, boot guard); the stack runs `APP_ENV=local`.
