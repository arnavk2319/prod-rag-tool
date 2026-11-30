# Layer 8: web UI

`make up` does not serve the UI: `GET /` is 404 JSON, as the README and `docs/running.md` now say. To still see the
built bundle, I copied `/app/web/dist` out of my own api container (`docker cp`, no download) and served it with a
throwaway Python server on `127.0.0.1:15173` that also forwards `/v1/*` to the API, because the bundle calls the API on
its own origin (`baseUrl: window.location.origin`). The server was stopped afterwards. Tested commit `1ba4bc6`.

| Step | Observed | Result |
| --- | --- | --- |
| Open `/` | redirects to `/chat`, shows the sign-in form ("session is kept in memory only") | PASS |
| Sign in as `viewer-bank-a` (dev placeholder password) | Console with tabs Chat, Documents, Traces; badge `viewer . bank-a` | PASS |
| Ask "What is the daily ATM withdrawal limit per card?" | answer card with the banner "Fallback answer, no LLM: this text was quoted from your documents.", two citation chips (`card-limits.v2.html`, `nimbus-cards-r2b.md`) and `answered by fake-extractive` | PASS (the extract also appended a weakly related Nimbus sentence, see bugs.md R2-5) |
| Documents tab | text "Your role can read documents but not upload them"; list with `live` and `indexing` statuses (uncommitted idle probes show `indexing`) | PASS |
| Traces tab | rows with outcome, served model, latency, trace id; note "Question and answer text are never shown here" | PASS |

Not exercised: upload and admin screens (a viewer was used), a rebuild of the bundle from source (`npm ci` downloads
packages and was not run), sign out, accessibility checks.

## Round 1 vs round 2

| Item | Round 1 | Round 2 |
| --- | --- | --- |
| UI served by the stack | no, not exercised | still no; documented in README and `docs/running.md` |
| UI exercised | no | yes, login, a cited answer, documents and traces tabs, using the prebuilt bundle behind a same-origin proxy |
