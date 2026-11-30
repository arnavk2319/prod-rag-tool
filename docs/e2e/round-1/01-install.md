# Layer 1: install (clean clone, README quick start)

Followed README.md literally in a fresh clone of the `dev` tip (commit `23485bb`). Compose project name
`e2er1`. No product code or `.env*` file was edited beyond `cp .env.example .env`.

## Commands, exit codes, timing

| Step | Command | Exit | Time | Result |
| --- | --- | --- | --- | --- |
| Clone | `git clone --branch dev --single-branch <origin>` | 0 | 1 s | PASS |
| Config | `cp .env.example .env` | 0 | 0 s | PASS |
| Doctor (default ports) | `make doctor` | 2 | 2 s | FAIL (port clash, see below) |
| Doctor (override) | `MLFLOW_PORT=15001 OLLAMA_PORT=21434 make doctor` | 0 | 2 s | PASS |
| Up (cold, image build) | `make up` | 0 | 1591 s (26.5 min) | PASS, all 6 services healthy |
| Seed | `make seed` | 0 | 187 s | PASS (18/18 documents) |
| Demo | `make demo` | 0 | 10 s | PASS 7/7 |

### Doctor on a default macOS host

```
FAIL: port 5000 (env MLFLOW_PORT) is already in use; free it or set MLFLOW_PORT
FAIL: port 11434 (env OLLAMA_PORT) is already in use; free it or set OLLAMA_PORT
```

Port 5000 was the macOS Control Center (AirPlay Receiver) listener, port 11434 a host Ollama. Neither belongs to
another project. The override is documented in `docs/running.md` ("Ports and BIND_ADDR come from the shell
environment or .env") and was applied through the shell (no `.env` edit). See bugs 10 and 11.

### `make up`

Cold build dominated: dependency install in the build stage 371 s, `COPY .venv` 428 s, image export 215 s.
Image `rag-platform:dev` is 1.53 GB. Final state:

```
NAME               IMAGE                          SERVICE    STATUS
e2er1-api-1        rag-platform:dev               api        Up (healthy)   127.0.0.1:8000->8000
e2er1-dbadmin-1    rag-platform:dev               dbadmin    Up (healthy)
e2er1-mlflow-1     rag-platform:dev               mlflow     Up (healthy)   127.0.0.1:15001->5000
e2er1-postgres-1   pgvector/pgvector:0.8.0-pg16   postgres   Up (healthy)   127.0.0.1:5432->5432
e2er1-redis-1      redis:7.4.2-alpine             redis      Up (healthy)
e2er1-worker-1     rag-platform:dev               worker     Up (healthy)
```

### `make seed`

Final line: `seed: ingested 18/18 documents, committed iv-c54ccca9... ; 10 seeded users`.
The seed also runs the migration as `rag_owner`. Database after seed:

| Check | Value |
| --- | --- |
| documents | bank-a 9 active, bank-b 9 active |
| index versions | 18 committed (one per document, each carries the previous rows forward); alias `live` -> the last |
| chunks in the live version | 171 rows total in the table across versions; embedding model `hash-384-v1` only |
| seeded users | 10 (`viewer`, `viewer2`, `analyst`, `admin`, `auditor` for each tenant) |

The README and `docs/running.md` say the corpus is loaded "into one committed index version"; there are 18
(bug 6). Seed took 187 s because each document waits on the worker poll (bug 1).

### Logs

| Service | Warnings or errors | Explanation |
| --- | --- | --- |
| api | 29 `rewrite_failed` (chain_exhausted), 10 `request_limited`, 3 `login_limited` | Expected: fake tier cannot rewrite follow-ups; the limit warnings were my rate-limit tests |
| worker | 69 `ingest_worker_error` (one every 7 to 36 s, from startup on, idle) | DEFECT, bug 1: no exception text is logged |
| postgres | 52 `duplicate key ... registered_model_pk`, 2 `audit_log is append-only` (my tamper probe), 2 my own bad queries | The 52 come from mlflow (bug 5) |
| seed (host) | 36 `mlflow register failed: RestException/TimeoutError` | DEFECT, bug 5 |
| dbadmin, mlflow, redis | none | |

## Pass or fail

| Check | Result |
| --- | --- |
| README steps run in order, exit 0 (with port override) | PASS |
| `make doctor` clean on a default macOS host | FAIL (bugs 10, 11) |
| All services healthy | PASS |
| Seed idempotent second run | not exercised |
| Logs free of errors | FAIL (worker and mlflow, bugs 1 and 5) |
