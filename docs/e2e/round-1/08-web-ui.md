# Layer 8: web UI

Not exercised as a user flow. `make up` does not serve the web UI.

| Check | Command | Observed | Result |
| --- | --- | --- | --- |
| Page at the API root | `curl -i http://127.0.0.1:8000/` | 404 JSON `route not found`; `/index.html` and `/app` also 404 | not served |
| UI assets present in the image | `docker compose exec api ls /app/web/dist` | `assets`, `index.html`, `mockServiceWorker.js` exist but no route serves them | see bug 16 |
| Documented position | `docs/running.md` | "The web UI is a separate app (`web/`) and is not part of the compose stack" | consistent with the observation |
| Browser screenshot of login and a cited answer | not attempted | the UI needs `npm ci` (package downloads) and `npm run dev` against the API; not run in this round | not exercised |

The login and cited-answer API flows that the UI would call are covered in layers 2 and 5.
