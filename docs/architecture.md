# Architecture

```mermaid
flowchart LR
    UI["React dashboard"] --> API["FastAPI"]
    API --> Files["Private disk or S3-compatible storage"]
    API --> DB[("PostgreSQL + pgvector · queue, results, audit, search")]
    DB --> I["Inspect upload"]
    I --> P["Page-range jobs · text or OCR"]
    I --> T["Workbook and CSV row jobs"]
    Files --> P
    Files --> T
    P --> C["Save page and row checkpoints"]
    T --> C
    C --> DB
    C --> E["Group invoices and extract structured JSON"]
    E --> V["Validate and index"]
    V --> DB
    API --> R["Compare sources or correct invoice"]
    R --> DB
```

## Processing and recovery

1. The API checks file type and size and computes a SHA-256 hash while streaming each upload to disk. A file record and its initial queue job are inserted together. The batch response reports each file separately.
2. The inspect stage counts PDF pages or image frames. PDF and image jobs use up to 20 pages per job. Workbooks and CSV files are processed row-by-row, with batch commits and sheet/row references. Workers parse the supported formats.
3. Workers claim jobs in short PostgreSQL transactions. A transaction-scoped advisory lock coordinates queue and invoice writes across processes. A token fences writes from expired jobs and a renewable lease allows a different worker to reclaim interrupted work. Page writes are unique per document and page. Reclaiming a range skips successful page checkpoints. A user reprocessing request schedules failed ranges and preserves previously corrected fields when the same record can be linked.
4. Extraction begins after page-range jobs have settled. Invoice headings and numbers define record boundaries independently of the page-range jobs. For a missing page, the resulting record remains flagged for review.
5. Validation uses Decimal, source references stay attached to invoice fields, and duplicate invoice identities are checked across documents. Search indexes original sources and current structured values. Corrections log the previous and new values and refresh affected comparisons.

## Database relationships

```mermaid
erDiagram
    DOCUMENTS ||--o{ JOBS : schedules
    DOCUMENTS ||--o{ EVENTS : records
    DOCUMENTS ||--o{ SOURCES : contains
    DOCUMENTS ||--o{ INVOICES : yields
    INVOICES ||--o{ CORRECTIONS : versions
    COMPARISONS ||--o{ COMPARISON_RESULTS : stores
    DOCUMENTS ||--o{ SEARCH_INDEX : indexes
```

| Entity | Stored values |
| --- | --- |
| documents | File identity, size, type, processing stage, status and timestamps |
| jobs | Stage, page range, attempt count, next availability, lease, token and error |
| events | Enqueue, retry, failure and completion history |
| sources | Page text or spreadsheet row, parser or OCR method, sheet/cell references and errors |
| invoices | Structured JSON, ordered line items, field evidence, issues, normalized identity and correction version |
| corrections | Reason, version and before/after JSON with source provenance |
| comparisons and comparison_results | Selected document IDs and persisted verification results |
| search_index | Full-text source and invoice entries with a GIN tsvector index and a pgvector HNSW cosine index |

PostgreSQL holds the durable queue, extracted values, review history and search indexes. The semantic index stores 384-dimensional invoice-domain vectors. File paths contain generated IDs, source images are rendered on request, and the app is bound to loopback by default. For workers on multiple hosts, each worker needs access to the same original-file storage and PostgreSQL schema.

On the free Render setup, originals are stored in a private S3-compatible bucket before a document job is queued. Workers and previews download originals on cache misses. The local cache can disappear when Render restarts because the database and original files remain external.
