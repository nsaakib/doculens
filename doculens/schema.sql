CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT UNIQUE NOT NULL,
    size INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'queued', stage TEXT NOT NULL DEFAULT 'queued',
    total INTEGER NOT NULL DEFAULT 0, error TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
    stage TEXT NOT NULL, first_unit INTEGER NOT NULL DEFAULT 0, last_unit INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0, token TEXT, error TEXT,
    UNIQUE(document_id, stage, first_unit)
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, available_at, lease_until);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id),
    stage TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS sources (
    document_id TEXT NOT NULL REFERENCES documents(id), unit INTEGER NOT NULL,
    label TEXT NOT NULL, method TEXT NOT NULL, content TEXT NOT NULL,
    payload TEXT, error TEXT, PRIMARY KEY(document_id, unit)
);
CREATE TABLE IF NOT EXISTS invoices (
    id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id), ordinal INTEGER NOT NULL,
    identity TEXT, data TEXT NOT NULL, source_units TEXT NOT NULL, issues TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1, UNIQUE(document_id, ordinal)
);
CREATE INDEX IF NOT EXISTS invoices_identity ON invoices(identity);
CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY, invoice_id TEXT NOT NULL REFERENCES invoices(id), version INTEGER NOT NULL,
    before_data TEXT NOT NULL, after_data TEXT NOT NULL, reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS comparisons (
    id TEXT PRIMARY KEY, left_ids TEXT NOT NULL, right_ids TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS comparison_results (
    comparison_id TEXT NOT NULL REFERENCES comparisons(id), ordinal INTEGER NOT NULL,
    status TEXT NOT NULL, left_invoices TEXT NOT NULL, right_invoices TEXT NOT NULL,
    differences TEXT NOT NULL, uncertain TEXT NOT NULL,
    PRIMARY KEY(comparison_id, ordinal)
);
CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
    document_id UNINDEXED, unit UNINDEXED, invoice_id UNINDEXED, content, concepts
);
