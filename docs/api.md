# REST API

Interactive OpenAPI documentation is available at /api/docs. Requests to an instance with DOCULENS_TOKEN configured use Authorization: Bearer followed by that token. The dashboard keeps the token in its current browser session.

| Method and path | Purpose |
| --- | --- |
| GET /api/health | Service readiness, PostgreSQL and pgvector backend, and authentication mode |
| GET /api/settings | OCR and LLM capability, access mode, upload limits |
| GET /api/overview | Status totals and seven-day activity |
| POST /api/documents | Multipart upload. Repeat the files field for each file. Returns 202 and per-file status. |
| GET /api/documents | Filter by filename, type, or statuses. Supports limit and offset. |
| GET /api/documents/{id} | Progress, status, counts and processing history |
| GET /api/documents/{id}/invoices | Paginated invoices, line items, field evidence and issues |
| GET /api/documents/{id}/sources | Page or row metadata. Use errors=true to list failed sources. |
| GET /api/documents/{id}/sources/{unit} | Extracted text and spreadsheet references |
| GET /api/documents/{id}/sources/{unit}/preview | PNG preview of a page or image frame |
| POST /api/documents/{id}/retry | Requeue failed work and reuse successful pages |
| GET /api/invoices/{id} | Invoice, evidence, issues and correction history |
| PATCH /api/invoices/{id} | Save version, values and reason. A stale version returns 409. |
| GET /api/search | Pass q, mode=keyword or semantic, and optional status and kind. |
| POST /api/comparisons | Start a comparison with left and right arrays of document IDs |
| GET /api/comparisons | Recent saved comparisons |
| GET /api/comparisons/{id} | Paginated comparison results and status counts |

The invoice correction request uses this shape.

```json
{
  "version": 1,
  "values": {"total": "110.00"},
  "reason": "Confirmed against the supplier ledger."
}
```

The document status moves through queued and processing before reaching completed, needs_review, partial or failed. Progress counts are based on committed source units. Spreadsheet totals are finalized after the available rows have been enumerated. A comparison can be matched, mismatch, unmatched or ambiguous. Match keys are normalized supplier and invoice number. Missing comparison fields and duplicate match candidates are exposed for review.
