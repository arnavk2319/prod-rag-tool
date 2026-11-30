# Layer 8: web UI

`make up` does not serve the UI: `GET /` is 404 JSON, as the README and `docs/running.md` say. To still see the built
bundle, I copied `/app/web/dist` out of my own api container (`docker cp`, no download) and served it with a
throwaway Python server on `127.0.0.1:15173` that also forwards `/v1/*` to the API, because the bundle calls the API
on its own origin. The server was stopped afterwards. Tested commit `034ff0439a30`. The Browser pane drove it.

| Step | Observed | Result |
| --- | --- | --- |
| Open `/` | redirects to `/chat`, sign-in form | PASS |
| Sign in as `viewer-bank-a` (dev placeholder password) | Console with tabs Chat, Documents, Traces | PASS |
| Ask "What is the fennel paper statement fee?" | waiting banner ("Local models can take 10 to 60 s", it took about 15 s on the loaded host), then the banner "Fallback answer, no LLM: this text was quoted from your documents.", the exact fact sentence, the citation chip `fennel-statement-fee.md § Policy note`, `answered by fake-extractive`; the page loaded the cited chunk (`GET /v1/documents/{doc}/chunks/{chunk}` 200) | PASS |
| Traces tab | about 30 rows with time, outcome (`answered`, `abstained`, `evidence_only`), served model, latency, trace id; note "Question and answer text are never shown here" | PASS |
| Documents tab | text "Your role can read documents but not upload them"; list with `live` and `indexing`; a failed ingest (probe-0) shows as `indexing` (R3-3) | PASS, with the R3-3 caveat |

A first question asked and then abandoned by switching tabs was not shown again when returning to Chat (chat state is
in memory only, as the sign-in page says). Not exercised: upload and admin screens (a viewer was used), a rebuild of
the bundle from source (`npm ci` downloads packages and was not run), sign out, accessibility checks.

## Round 2 vs round 3

| Item | Round 2 | Round 3 |
| --- | --- | --- |
| UI served by the stack | no, documented | no, documented |
| UI exercised | login, cited answer, documents and traces tabs | same, again through the same-origin proxy; cited chunk fetch seen in the network log |
