# Layer 4: retrieval, tenancy, ACL, delete

Retrieval is exercised through `POST /v1/chats/{id}/messages`; the trace lists retrieved chunk ids and scores. Hash
embedder, so lexical overlap drives ranking (fake-extractive caveat applies to every row). Tested commit `1ba4bc6`.

| # | Case | Observed | Result |
| --- | --- | --- | --- |
| 1 | Ten new documents (layer 3), each asked by its own tenant | `answered`, 1 or 2 citations (document, chunk, span), right text | PASS |
| 2 | bank-b viewer asks the bank-a zephyr question | `abstained`, no citations, no "4:45" anywhere in the response | PASS |
| 3 | bank-a viewer asks the bank-b marigold question | `abstained`, no "7:30" | PASS |
| 4 | Internal-label doc, analyst-bank-a asks | `answered`, cites it, "9 million" present | PASS |
| 5 | Same question by viewer-bank-a (public only) | `answered` without the internal text | PASS |
| 6 | Chunk route: analyst owner / viewer / other-tenant admin / auditor | 200 / 404 / 404 / 403 | PASS |
| 7 | Document route: viewer / other tenant | 404 / 404 | PASS |
| 8 | Trace `retrieved[]` | chunk ids with scores 0.875, 0.25, 0.25 | PASS |

## Delete (`DELETE /v1/documents/{id}`)

| Caller | Result |
| --- | --- |
| viewer-bank-a | 403 |
| analyst-bank-a | 403 |
| admin-bank-b (other tenant) | 404 |
| admin-bank-a | 200 `{"status":"deleted"}` |
| admin-bank-a again | 404 |

After delete: the same question `abstained` with no citation of the deleted document; chunk route 404; document
route 404; absent from `GET /documents`. Deleting `nimbus-cards-r2a` while a same-text `r2b` document exists: the next
answer cites only the remaining document. PASS.

Not exercised: `as_of` (no API surface), re-index after delete, soft-delete retention.

## Round 1 vs round 2

| Item | Round 1 | Round 2 |
| --- | --- | --- |
| Isolation, ACL, delete | all pass | all pass, same behaviour |
| Newly uploaded documents retrievable after commit | only one of several | all |
