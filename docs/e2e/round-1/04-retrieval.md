# Layer 4: retrieval, tenancy, ACL, delete

There is no standalone search route; retrieval is exercised through `POST /v1/chats/{id}/messages`, and the
trace lists retrieved chunk ids with scores. The embedder is the hash embedder, so lexical overlap drives
ranking (fake-extractive caveat applies to every row).

| # | Case | Observed | Result |
| --- | --- | --- | --- |
| 1 | New bank-a doc: "What is the outgoing wire transfer cutoff time?" (viewer-bank-a) | answered, extract "4:45 pm Eastern", 1 citation (doc, chunk, span 153 to 228) | PASS |
| 2 | New bank-b doc: "When is the branch vault opened?" (viewer-bank-b) | answered, "two staff members ... 7:30 am", citation | PASS |
| 3 | Seed corpus: "daily ATM withdrawal limit per card" | bank-a "900 dollars", bank-b "1000 dollars" (each tenant its own version of the fact) | PASS |
| 4 | Cross-tenant: bank-a question about the vault asked by bank-a viewer | abstained, no citations | PASS |
| 5 | Cross-tenant: bank-b viewer asks the bank-a wire question | answered with bank-b's own vault passage; nothing from bank-a leaked | PASS (isolation), see observation A |
| 6 | Cached/identical wire question from the other tenant | no bank-a text appears | PASS |
| 7 | ACL: internal-label doc, analyst-bank-a asks the overdraft ceiling | answered "9 million dollars", cites the internal doc | PASS |
| 8 | ACL: same question by viewer-bank-a (public only) | answered with an unrelated public extract; internal doc not cited | PASS |
| 9 | Chunk route: owner tenant viewer | 200, text, heading path, span 0 to 384 | PASS |
| 10 | Chunk route: other tenant viewer and admin | 404 `chunk not found` | PASS |
| 11 | Chunk route: auditor | 403 `role not allowed` | PASS (by role table) |
| 12 | Chunk and document of the internal doc as viewer-bank-a / viewer-bank-b | 404 / 404 | PASS |
| 13 | Hybrid scores | trace `retrieved[]` shows `score` values 0.875, 0.25, 0.125 (fused score, no per-leg split in the API) | PASS (shown) |
| 14 | `as_of` | not a request parameter on any route; only in the retrieval SQL (`adapters/sql_retrieval.py`) | not exercised (no API surface) |

## Delete a document (`DELETE /v1/documents/{id}`)

| Caller | Result |
| --- | --- |
| viewer-bank-a | 403 |
| analyst-bank-a | 403 |
| admin-bank-b (other tenant) | 404 `not_found` |
| admin-bank-a | 200 `{"id":"doc-4b16...","status":"deleted"}` |
| admin-bank-a again | 404 |

After the delete: the same wire question abstains (no citation of the deleted document); the chunk route returns
404; `GET /v1/documents/{id}` returns 404; the document is absent from `GET /v1/documents`. PASS.
Audit row `admin.document.delete` was written (layer 6).

## Observations

A. Off-topic question answered from a weakly related chunk: bank-b asked the wire-cutoff question and got the
vault passage with a citation instead of an abstention. Expected with the hash embedder and the known
abstain_recall miss (layer 7), but it is the user-visible behaviour of the default stack. Bug 14.
