# Ingest safety (parse, redact, quarantine)

Code: `src/rag_platform/services/ingest/`. Pure functions, no DB or network I/O.

## Stored text and citations

Text that is stored and indexed is the redacted text after NFKC normalisation and removal of
zero-width/soft-hyphen characters. Citation spans refer to this stored text. Offsets into the
original document are not preserved (normalisation and placeholders change lengths).

## Limits

- Upload 20 MiB; extracted text over 8,000,000 characters is refused as `resource_limit`
  (never partly scanned, because skipping would leak PII). All regexes are linear-time
  (1 MB adversarial timing tests in `tests/unit/test_ingest_redos.py`).
- PDF: 2000 pages, 200k objects, 32 MiB per decompressed stream, 64 MiB total, 20 s deadline.
- Density: more than 5 redactions per 1,000 tokens (documents of 200+ tokens), or 25+ redactions in any document.

## Reason codes

| Code | Outcome | Meaning |
| ---- | ------- | ------- |
| pii_redacted | accepted | indexed after redaction |
| no_text_layer | quarantined | scanned-like PDF, no text |
| garbled_text | quarantined | mojibake or control characters |
| prompt_injection_suspected | quarantined | injection pattern matched |
| pii_density_high | quarantined | too much PII |
| encrypted_pdf | quarantined | needs a human |
| parse_error | rejected | unreadable or truncated |
| file_too_large | rejected | over upload limit |
| type_mismatch | rejected | extension and content disagree |
| duplicate_hash | rejected | same tenant and content hash already known |
| resource_limit | rejected | zip-bomb-like or oversized text |

## Release and delete (admin API)

`POST /v1/admin/quarantine/{id}:release` is not an override. The pipeline has no admin flag, so the
route re-runs `assess()` on the stored raw bytes (the upload filename is not stored, so the type is
taken from the content). If the file still quarantines or is rejected, the answer is 409 with the
reason code and the item stays pending. If it passes (for example after a rule change), the item is
marked released, the raw object goes back to `raw`, the ingest job is queued again and the worker
runs the same check before anything is indexed. A file that fails again at the worker becomes a
pending item again. `POST /v1/admin/quarantine/{id}:delete` removes the item and the raw object; the
job is kept as `rejected` so the same bytes can be uploaded again later. The raw row is removed only
when no active document and no other queued or running job in the tenant uses the same hash (the
row is keyed by tenant and hash and the job id is derived from the same pair, so in practice one
job owns it; the guard is a backstop).

Release is two steps: commit the database change, then publish to the queue (there is no shared
transaction). If the publish fails the release is undone only while the job is still `queued`; a
late message for a job that is no longer `queued` is a no-op for the worker (terminal jobs are
returned untouched). If the process dies between the commit and the publish, or the undo itself
fails, the item is `released` and the job `queued` with no message. No reconciler republishes such
jobs; uploading the same bytes again republishes a queued job (`submit_upload`). A critical log
with the item and job ids marks the undo failure. Ids of other tenants and
unknown ids give the same 404. Every action is audited with ids and the reason code only.

## Accepted risks

- Personal names are not redacted (no safe regex); the PII eval covers the structured kinds only
  (85 of 100 seeds).
- CSS-hidden HTML text is extracted and indexed (it is injection-scanned).
- Luhn-invalid 10+ digit runs become `[ACCOUNT]` (conservative over-redaction).
- A bare 9-digit SIN without a keyword is not redacted.
- Injection detection is heuristic, not a guarantee.
