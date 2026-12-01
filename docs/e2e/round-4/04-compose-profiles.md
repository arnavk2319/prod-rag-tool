# 4. Compose profiles `llm` (Ollama) and `obs` (Grafana), `make doctor` (T-054 item 4)

Result: PASS. Note the real profile names are `llm` and `obs` (the ticket says `ollama` and `grafana`); the make
targets are `make up-llm` and `make up-obs`.

Brought up on top of the running core stack with
`docker compose --profile obs --profile llm up -d --wait grafana prometheus ollama` (ports 13000, 19090, 21434):

```
grafana Up (healthy)   prometheus Up (healthy)   ollama Up (healthy)   + api, worker, dbadmin, mlflow, postgres, redis (healthy)
```

| Check | Command | Result |
| --- | --- | --- |
| `make doctor` with the ports free | `API_PORT=28000 GRAFANA_PORT=23000 ... make doctor` | `doctor: all checks passed`, rc 0 |
| `make doctor` while the stack itself is up | `make doctor` | `FAIL: port 18000 (env API_PORT) is already in use ...` for every published port, rc 1 (R4-5, nit) |
| Anonymous Viewer | `curl $G/api/org` (no credentials) | 200 `Main Org.`; `/api/search` lists the dashboard; `/api/admin/settings` and `/api/users` 403 |
| Anonymous user object | `curl $G/api/user` | 401 (anonymous is not a logged-in user) |
| Dashboard provisioned | `GET /api/search?type=dash-db` | `RAG Platform overview` (`rag-overview`, folder `RAG Platform`); 9 panels: API scrape up, request rate, outcome mix, latency p95 by model, HTTP latency p95, fallback rate, tokens per second, cache hit ratio, guardrail and trace signals |
| Datasource | `GET /api/datasources` | `Prometheus` default, `http://prometheus:9090` |
| Prometheus target | `GET :19090/api/v1/targets` | `api http://api:8000/metrics up`; `sum(http_requests_total)` returns data |
| Admin password | `make up-obs` runs `scripts/bootstrap-env.sh` first | with `ENV_FILE` in the scratchpad it generated a 24-char `GRAFANA_ADMIN_PASSWORD`; on a fresh Grafana volume the default `dev-only-grafana-password` returns 401 and the generated one 200 |

Observation (R4-6, nit): `GF_SECURITY_ADMIN_PASSWORD` only applies when the Grafana volume is first created. In this
run Grafana was first started with the compose default; recreating the container with a generated password kept the
old one (default 200, generated 401) until the `grafanadata` volume was removed. `make up-obs` on a fresh clone is
unaffected; anyone who ran plain `make up` with `--profile obs` first keeps the dev default silently.

The shipped `observability/prometheus/prometheus.yml` scrapes `/metrics` without credentials (the token block is a
comment), so with `APP_ENV=prod` (anonymous `/metrics` is 404, see [01-prod-boot.md](01-prod-boot.md)) the `api`
target would be down until the comment is edited. That is documented in the file and not counted as a bug.

`make up-llm` was not run as written because it pulls every model in `config/models.yaml` (several GB each and
three downloads on an 8 GB Docker VM); only the smallest model was pulled, see [06-real-model-quality.md](06-real-model-quality.md).
