# Layer 1: install (README quick start)

Followed the README quick start in a fresh clone of the integration commit `1ba4bc6` (see [README.md](README.md) for
the SHAs). Compose project `e2er2`. No product code or `.env*` file was edited beyond `cp .env.example .env`.

| Step | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Config | `cp .env.example .env` | 0 | 0 s | PASS |
| Doctor, default ports | `make doctor` | 2 | 2 s | FAIL on this Mac (port clash), now with a hint |
| Doctor, override | `MLFLOW_PORT=15001 OLLAMA_PORT=21434 make doctor` | 0 | 2 s | PASS |
| Up | `make up` | 0 | 1128 s (18.8 min; Docker layer cache from round 1 reused for the npm and base layers) | PASS, 6 services healthy |
| Seed | `make seed` | 0 | 62 s | PASS, `ingested 18/18 documents ... 10 seeded users` |
| Demo | `make demo` | 0 | 27 s | PASS 7/7 |

Doctor output on a default macOS host (round 1 printed only the first line of each pair):

```
FAIL: port 5000 (env MLFLOW_PORT) is already in use; free it or set MLFLOW_PORT
  hint: on macOS port 5000 is the AirPlay Receiver; turn it off or export MLFLOW_PORT=5001 (keep it exported for make up, seed and demo)
FAIL: port 11434 (env OLLAMA_PORT) is already in use; free it or set OLLAMA_PORT
  hint: 11434 is usually a host Ollama; stop it or export OLLAMA_PORT=11435 (keep it exported for later make targets)
```

Final `docker compose ps`: api, dbadmin, mlflow, postgres, redis, worker all `Up (healthy)`.

Demo steps (all PASS): upload and ingest, commit staged version, cited answer, out-of-scope abstain, other-tenant
no leak, kill switch (evidence only), rollback.

## Logs after seed, demo and the layers below

| Source | Round 1 | Round 2 |
| --- | --- | --- |
| worker `ingest_worker_error` | 69 (idle, one every 7 to 36 s) | 0 |
| worker `mlflow register failed` | not counted | 17 (16 `RestException`, 1 `TimeoutError`) |
| seed (host) `mlflow register failed` | 36 | 36 |
| postgres `duplicate key ... registered_model_pk` | 52 | 2 (both at the same millisecond: two writers creating the registered model for the first time) |
| mlflow container errors | 0 | 0 |
| api warnings | `rewrite_failed` 29, rate limits | `rewrite_failed` 31 (fake tier cannot rewrite), rate-limit warnings from my tests, JWT `InsecureKeyLengthWarning` (dev signing key is short, expected for the placeholder) |

## Round 1 vs round 2

| Item | Round 1 | Round 2 |
| --- | --- | --- |
| Doctor hint for the macOS clash | none | present |
| `make up` cold | 1591 s | 1128 s with warm cache (README says about 26 min cold; a truly cold build was not repeated) |
| `make seed` | 187 s | 62 s |
| `make demo` | 10 s | 27 s (host load) |
| Seed docs match behaviour | "one index version" wording wrong | wording now "committed index versions (one per document)", matches the 18 versions seen |
| Seed password discoverable | no | yes, `docs/running.md` names the dev placeholder |
| Image tag shared by every checkout | yes | still `rag-platform:dev`, now documented in `docs/running.md` ("Image tag is shared") |
