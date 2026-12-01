# 5. Web UI: rebuild and walkthrough (T-054 item 5)

Result: build PASS, lint PASS, unit tests 99 of 100 (one failure, R4-7), walkthrough PASS except one blocker-level
gap (R4-8) and two smaller findings (R4-9, R4-10).

## Rebuild from source

```
cd web && npm ci --no-audit --no-fund      -> ok (6.6 s)
npm run build  (tsc -b && vite build)      -> 161 modules, dist/assets/index-CCpdyAn2.js 350.34 kB (gzip 106.20 kB), built in 301 ms
npm run lint   (eslint .)                  -> no output (clean)
npm test       (vitest run)                -> Test Files 1 failed | 10 passed (11); Tests 1 failed | 99 passed (100)
  FAIL src/shell.test.tsx > data from the mock server > renders the footer from GET /v1/config fixture
  Unable to find an element with the text: /local · v1\.0\.0 · Local models and simulated providers\./
```

The shell test fails on every run (4 of 4): the footer renders `local` and the honesty text in separate nodes and
the test expects one text node with `v1.0.0`. `node_modules/` and `dist/` are gitignored; nothing was committed.

## How the UI was driven

`make up` does not serve the UI (documented). The built `web/dist` was served by a throwaway Python static server on
`127.0.0.1:15173` that forwards `/v1/*` to the API (same method as round 3; the session token lives in page memory,
so a full page load signs you out and the walk used the in-app links only). The Browser-pane MCP tools were not
available to this agent, so a real Chrome (`/Applications/Google Chrome.app`, headless) was driven with
`puppeteer-core` installed in the scratchpad (not in the repo, no repo dependency added). Screenshots were taken
into the scratchpad and not committed. The server was stopped by its PID afterwards. Mode is `PROVIDER=fake`.

## Walkthrough as `admin-bank-a`

| Step | Observed | Result |
| --- | --- | --- |
| Open `/` | redirect to `/chat`, sign-in form; one `401 GET /v1/me` in the console before login (expected, no token yet) | PASS |
| Sign in | tabs Chat, Documents, Index versions, Traces, System; `u-admin-bank-a`, `admin . bank-a`; footer `local . v0.1.0 . Answers come from your documents only ...` | PASS |
| Documents: upload `r4-ui-doc.txt` with the prefilled labels (`internal, public, restricted-credit` = the admin's three labels) | request body `acl_labels` the three labels, `POST /v1/documents` 202, row `r4-ui-doc.txt succeeded`, job `73aab25fe031` | PASS |
| Documents: label field | typing `internal` into the prefilled field (my first attempt appended to the prefill) gave `Upload failed. Reason: acl_labels must be within your own labels` (422), shown in the UI | PASS (error shown); tester error, not a bug |
| Index versions: list | all versions with status, parent, gate result and metrics, `Live version: iv-...` header | PASS |
| Index versions: Commit the freshly staged version | `Commit iv-73aab...` is `aria-disabled=true` with the text "The data gate has not passed, so this version cannot be committed." (gate shows `Gate not run`) | FAIL, R4-8 |
| Same version committed through the API | `POST .../commit` 200, `committed`, `gate_passed true` (the API runs the gate at commit) | works, so the UI is the blocker |
| Index versions: Roll back (twice) | dialog "Roll back to iv-1798...? The live index returns to ... and iv-df49... stops serving." Confirm: notice "Roll back of iv-1798... succeeded.", header `Live version` changed; second rollback to `iv-3a63...` also succeeded | PASS |
| System: service health | api, postgres, redis, mlflow, prometheus, grafana, ollama `ok`; `worker` shows `not started: no worker heartbeat is reported yet` although the worker container is healthy and processed jobs | PARTIAL, R4-9 |
| System: "Open MLflow / Prometheus / Grafana" links | open in a new tab, hrefs `http://localhost:5000/`, `:9090`, `:3000`; this stack publishes 15001, 19090, 13000, so the links were dead | PARTIAL, R4-10 (known as R2-3) |
| System: kill switch | Disable dialog "Turn generation_enabled off? No model will be called; users get evidence only." Confirm, then Enable. API afterwards: `generation_enabled` true; two `admin.flag.set` audit rows from the UI | PASS (my text scrape of the state line failed; verified through the API and audit) |
| System: Verify audit chain | API check afterwards `POST /v1/admin/audit:verify` -> `{"ok":true,"checked":61,"first_bad_seq":null}` | PASS |
| Chat: ask "What is the zephyr1 reconciliation window?" | banner "Fallback answer, no LLM", one sentence, citation chip `R4_Outage_Doc_0.txt`, `answered by fake-extractive`. The sentence is about zephyr0 (4 days), not zephyr1: the hash embedder in fake mode matched the wrong near-duplicate document | PASS for the UI; the answer text is a fake-mode limit (README) |
| Citation chip click | drawer `Source`: filename, chunk text, `document doc-a024... . chunk 3de522...` | PASS |
| Traces list | rows with time, outcome (`answered`, `abstained`, `evidence_only`), served model, latency, trace id; note "Question and answer text are never shown here" | PASS |
| Trace view | drawer `Trace`: outcome, served model, cache `miss`, total 50 ms, stages (guard 3, generate 3, retrieve 36 ms), retrieved doc and chunk ids with scores 0.600, 0.200, 0.200, model attempts `1. fake-extractive ok`, fallback reasons `None` | PASS |
| Browser errors | only the pre-login `401 /v1/me` and the one 422 from my label typo | PASS |

Not covered: accessibility audit, mobile layout, the quarantine and registry-pointer panels, delete from the
Documents tab, and any real-model behaviour in the UI (see [06-real-model-quality.md](06-real-model-quality.md)).
