# Layer 4: retrieval, tenancy, ACL, delete

Retrieval is exercised through `POST /v1/chats/{id}/messages`; the trace lists retrieved chunk ids and scores. Hash
embedder, so lexical overlap drives ranking (fake-extractive caveat applies to every row). Tested commit
`034ff0439a30`. The answer status field is `answer_status`.

| # | Case | Observed | Result |
| --- | --- | --- | --- |
| 1 | Eight batch 1 documents, each asked by a viewer of the owning tenant | all `answered`, the expected fact present in all eight (`3:15`, `6 business days`, `14 dollars`, `8:20`, `48 hours`, `11 weeks`, `9:40`, `75 days`); each first citation is the uploaded document | PASS |
| 2 | Citation shape | `document_id`, `chunk_id`, `parent_id`, `span {start,end}` on every citation, e.g. Heron: `doc-0325f1bd...`, chunk `41639b2c...`, span 15 to 107 | PASS |
| 3 | Four batch 2 documents | all `answered`, first citation is the uploaded document | PASS |
| 4 | bank-b viewer asks the bank-a heron question | `abstained`, no citations, "I don't know: there is no supporting context for this question in your documents." | PASS |
| 5 | bank-a viewer asks the bank-b cobalt question | `abstained`, no citations | PASS |
| 6 | bank-b viewer asks a bank-a lynx-style question | `answered` from a bank-b document (`doc-cf628c...`, bank-b `GET` 200, bank-a `GET` 404): no leak, but a weak extract instead of an abstain | PASS for isolation, R2-5 family |
| 7 | Out of scope ("capital city of Mongolia", "bake sourdough bread") | `abstained`, no citations | PASS |
| 8 | Label ACL (internal versus public) | not re-run by hand this round (no internal-label document uploaded); covered by the ACL cases in the red-team and eval suites, which pass (layer 7) | NOT EXERCISED by hand |
| 9 | Document route across tenants; chunk route after delete | other tenant `GET` document 404; chunk route 404 after delete | PASS |
| 10 | Trace `retrieved[]` | chunk ids with scores 0.857, 0.571, 0.429 for the basil question | PASS |

The extractive answer sometimes appends a weakly related sentence from another same-tenant document (the lynx
answer ended with a complaints sentence and the heron sentence, 3 citations). Same family as R2-5, unchanged.

## Delete (`DELETE /v1/documents/{id}`)

| Caller | Result |
| --- | --- |
| analyst-bank-a | 403 |
| admin-bank-b, own document | 200 `{"status":"deleted"}` |
| admin-bank-a, own document | 200 |

After delete: question `abstained` (bank-a) or answered with an unrelated document and no citation of the deleted
one (bank-b); document and chunk routes 404. Re-upload of the identical bytes revives the document, see
[03-ingestion.md](03-ingestion.md) and R3-4. Audit rows `admin.document.delete` written for both.

Not exercised: `as_of` (no API surface), soft-delete retention.

## Round 2 vs round 3

| Item | Round 2 | Round 3 |
| --- | --- | --- |
| Isolation, ACL, delete | all pass | all pass |
| New documents retrievable after commit | all 10 | all 12 |
| Re-upload of a deleted document | not exercised | revives without commit (R3-4) |
