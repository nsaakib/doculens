# REST API

Interactive OpenAPI documentation is available at /api/docs. Requests to an instance with DOCULENS_TOKEN configured use Authorization: Bearer followed by that token. The dashboard keeps the token in its current browser session.

| Method and path | Purpose |
| --- | --- |
| GET /api/health | Service readiness, PostgreSQL and pgvector backend, and authentication mode. Exempt from the token and host checks so platform probes work. |
| GET /api/settings | OCR, LLM model, embedding backend and model, passages awaiting embeddings, access mode, upload limits |
| GET /api/overview | Status totals and seven-day activity |
| POST /api/documents | Multipart upload. Repeat the files field for each file. Returns 202 and per-file status. |
| GET /api/documents | Filter by filename, type, or statuses. Supports limit and offset. |
| GET /api/documents/{id} | Progress, status, counts and processing history |
| GET /api/documents/{id}/invoices | Paginated invoices, line items, field evidence and issues |
| GET /api/documents/{id}/sources | Page or row metadata. Use errors=true to list failed sources. |
| GET /api/documents/{id}/sources/{unit} | Extracted text and spreadsheet references |
| GET /api/documents/{id}/sources/{unit}/preview | PNG preview of a page or image frame |
| POST /api/documents/{id}/retry | Failed or partial: requeue failed work and reuse successful pages. Completed or needs review: reprocess with the current rules and LLM settings, reusing page text and OCR (spreadsheets are re-read). Corrections are kept. |
| GET /api/invoices/{id} | Invoice, evidence, issues and correction history |
| PATCH /api/invoices/{id} | Save version, values and reason. A stale version returns 409. |
| GET /api/search | Pass q, mode=hybrid (default), keyword or semantic, optional status, kind and limit. Semantic returns 503 if the embedding model is unavailable; hybrid then falls back to keyword results with degraded=true. |
| POST /api/comparisons | Start a comparison with left and right arrays of document IDs |
| GET /api/comparisons | Recent saved comparisons |
| GET /api/comparisons/{id} | Paginated comparison results and status counts |

Each extracted invoice carries `confidence` per field: `high` when rules and the LLM extracted the same value, `medium` when one extractor found it (or a spreadsheet column mapped by the LLM), `low` when they disagree, and `manual` after a correction. Field `evidence` records the source unit and verbatim quote, and `extractor: "llm"` when only the model supplied it.

The invoice correction request uses this shape.

```json
{
  "version": 1,
  "values": {"total": "110.00"},
  "reason": "Confirmed against the supplier ledger."
}
```

The document status moves through queued and processing before reaching completed, needs_review, partial or failed. Progress counts are based on committed source units. Spreadsheet totals are finalized after the available rows have been enumerated. A comparison can be matched, mismatch, unmatched or ambiguous. Match keys are normalized supplier and invoice number. Missing comparison fields and duplicate match candidates are exposed for review.
