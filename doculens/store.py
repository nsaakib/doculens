from collections import defaultdict
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from psycopg import connect, errors, sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import embeddings
from .invoices import differences, validate
from .storage import OriginalFiles


DEFAULT_DATABASE_URL = "postgresql://doculens:doculens@127.0.0.1:5432/doculens"


def database_url():
    return os.getenv("DOCULENS_DATABASE_URL") or os.getenv("DATABASE_URL") or (
        "" if os.getenv("PGHOST") else DEFAULT_DATABASE_URL
    )


class Record(dict):
    """Allow named fields and positional access for small SQL aggregates."""

    def __getitem__(self, key):
        return tuple(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


def record_row(cursor):
    make_row = dict_row(cursor)
    return lambda values: Record(make_row(values))


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def unpack(row, *fields):
    record = dict(row)
    for field in fields:
        record[field] = json.loads(record[field])
    return record


CHUNK_CHARS = 900


def chunks(text, size=CHUNK_CHARS):
    """Split text on line boundaries into passages that fit the embedding model."""
    parts, current = [], ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        while len(line) > size:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:size])
            line = line[size:]
        if current and len(current) + len(line) + 1 > size:
            parts.append(current)
            current = ""
        current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


def index(conn, document_id, unit, invoice_id, text):
    """Add searchable passages. Workers attach embeddings outside write locks."""
    passages = chunks(text.replace("\0", ""))
    if not passages:
        return
    with conn.cursor() as cursor:
        cursor.executemany("INSERT INTO search_index(document_id,unit,invoice_id,content) VALUES(%s,%s,%s,%s)",
                           [(document_id, unit, invoice_id, passage) for passage in passages])


def embed_pending(store, batch=32):
    """Embed passages that have no vector for the configured model. Returns True if work was done."""
    model = embeddings.model_id()
    with store.session() as conn:
        rows = conn.execute(
            """SELECT id,content FROM search_index WHERE embedding_model IS DISTINCT FROM %s
               ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED""", (model, batch),
        ).fetchall()
        if not rows:
            return False
        vectors = embeddings.embed_passages([row["content"] for row in rows])
        with conn.cursor() as cursor:
            cursor.executemany("UPDATE search_index SET embedding=%s::vector,embedding_model=%s WHERE id=%s",
                               [(vector, model, row["id"]) for vector, row in zip(vectors, rows)])
    return True


def pending_embeddings(conn):
    return conn.execute("SELECT count(*) FROM search_index WHERE embedding_model IS DISTINCT FROM %s",
                        (embeddings.model_id(),)).fetchone()[0]


def invoice_text(data):
    values = [value for value in data.values() if isinstance(value, str)]
    for item in data["line_items"]:
        values.extend(value for value in item.values() if isinstance(value, str))
    return " ".join(values)


def add_event(conn, document_id, stage, detail):
    conn.execute("INSERT INTO events(document_id,stage,detail) VALUES(%s,%s,%s)", (document_id, stage, detail))


class Store:
    def __init__(self, directory, *, schema=None):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.files = self.directory / "files"
        self.files.mkdir(exist_ok=True)
        self.schema = schema or os.getenv("DOCULENS_DB_SCHEMA", "doculens")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,60}", self.schema) or self.schema in {"public", "extensions"}:
            raise ValueError("Use a dedicated lowercase PostgreSQL schema for DocuLens")
        self.originals = OriginalFiles(self.files, self.schema)
        self._search_path = sql.SQL("SET LOCAL search_path TO {}, extensions, public").format(sql.Identifier(self.schema))
        self.pool = ConnectionPool(database_url(), kwargs={
            "row_factory": record_row, "prepare_threshold": None, "connect_timeout": 5,
        }, min_size=1, max_size=6, timeout=8, open=False)
        try:
            self.pool.open(wait=True, timeout=8)
            with self.session() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(184173295)")
                conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
                conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self.schema)))
                conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        except BaseException:
            self.pool.close()
            raise

    @contextmanager
    def session(self, *, write=False):
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(self._search_path)
            conn.execute("SET LOCAL TIME ZONE 'UTC'")
            if write:
                # Coordinate queue transitions, duplicate checks, and finalizers
                # across workers. OCR and LLM calls run outside this transaction.
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema()), 184173296)")
            yield conn

    def close(self):
        self.pool.close()

    def file(self, document_id, kind):
        return self.originals.path(document_id, kind)


DOCUMENT_SELECT = """
    SELECT d.*,
           (SELECT COUNT(*) FROM sources s WHERE s.document_id=d.id) AS processed,
           (SELECT COUNT(*) FROM sources s WHERE s.document_id=d.id AND s.error IS NOT NULL) AS failed_units,
           (SELECT COUNT(*) FROM invoices i WHERE i.document_id=d.id) AS invoice_count
    FROM documents d
"""


def document_record(row):
    result = dict(row)
    result.pop("sha256", None)
    return result


def invoice_record(row):
    result = unpack(row, "data", "source_units", "issues")
    result.pop("identity", None)
    return result


def reconcile_validation(conn, document_ids=(), identities=()):
    document_ids = set(document_ids)
    for item in set(identities) - {None}:
        document_ids.update(row[0] for row in conn.execute("SELECT document_id FROM invoices WHERE identity=%s", (item,)))
    for document_id in document_ids:
        rows = conn.execute("SELECT * FROM invoices WHERE document_id=%s", (document_id,)).fetchall()
        review = False
        for row in rows:
            duplicate = row["identity"] is not None and conn.execute(
                "SELECT 1 FROM invoices WHERE identity=%s AND id<>%s LIMIT 1", (row["identity"], row["id"]),
            ).fetchone() is not None
            issues = validate(json.loads(row["data"]), duplicate)
            review |= bool(issues)
            conn.execute("UPDATE invoices SET issues=%s WHERE id=%s", (encode(issues), row["id"]))
        conn.execute(
            """UPDATE documents SET status=%s, updated_at=CURRENT_TIMESTAMP
               WHERE id=%s AND status IN ('completed','needs_review')""",
            ("needs_review" if review or not rows else "completed", document_id),
        )


SEARCH_COLUMNS = """
    SELECT s.document_id,s.unit,s.invoice_id,d.name,d.kind,d.status,left(s.content, 300) AS excerpt, {score} AS score
    FROM search_index s JOIN documents d ON d.id=s.document_id WHERE
"""


def _filters(filters):
    clauses, args = [], []
    if filters.get("status"):
        clauses.append("d.status=%s")
        args.append(filters["status"])
    if filters.get("kind"):
        clauses.append("d.kind=%s")
        args.append(filters["kind"])
    return clauses, args


def _distinct(rows, limit):
    """Keep the best passage for each document unit and invoice."""
    results, seen = [], set()
    for row in rows:
        key = (row["document_id"], row["unit"], row["invoice_id"])
        if key in seen:
            continue
        seen.add(key)
        results.append(dict(row))
        if len(results) == limit:
            break
    return results


def keyword_search(conn, query, filters, limit=50):
    tokens = re.findall(r"[^\W_]+", query.casefold())[:24]
    if not tokens:
        return []
    clauses, args = _filters(filters)
    query_text = " ".join(tokens)
    statement = (SEARCH_COLUMNS.format(score="ts_rank(s.tokens, plainto_tsquery('simple', %s))")
                 + " AND ".join(["s.tokens @@ plainto_tsquery('simple', %s)", *clauses])
                 + " ORDER BY score DESC, s.document_id, s.unit LIMIT %s")
    return _distinct(conn.execute(statement, (query_text, query_text, *args, limit * 4)), limit)


def semantic_search(conn, query, filters, limit=50):
    if not query.strip():
        return []
    vector = embeddings.embed_query(query)
    clauses, args = _filters(filters)
    # A wider HNSW candidate list keeps filtered queries from returning too few rows.
    conn.execute("SET LOCAL hnsw.ef_search = 200")
    try:
        with conn.transaction():  # Iterative scans need pgvector 0.8 or newer.
            conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
    except errors.Error:
        pass
    statement = (SEARCH_COLUMNS.format(score="1 - (s.embedding <=> %s::vector)")
                 + " AND ".join(["s.embedding_model=%s", *clauses])
                 + " ORDER BY s.embedding <=> %s::vector LIMIT %s")
    rows = conn.execute(statement, (vector, embeddings.model_id(), *args, vector, limit * 4)).fetchall()
    threshold = 1 - embeddings.max_distance()
    if rows and embeddings.margin() is not None:
        # Keep results close to the best match: absolute distances drift between queries.
        threshold = max(threshold, rows[0]["score"] - embeddings.margin())
    return _distinct((row for row in rows if row["score"] >= threshold), limit)


def search(conn, query, mode, filters, limit=50):
    if mode == "keyword":
        return keyword_search(conn, query, filters, limit)
    if mode == "semantic":
        return semantic_search(conn, query, filters, limit)
    # Hybrid: reciprocal rank fusion of keyword and semantic rankings.
    fused, rows = defaultdict(float), {}
    for ranking in (keyword_search(conn, query, filters, limit), semantic_search(conn, query, filters, limit)):
        for rank, row in enumerate(ranking, 1):
            key = (row["document_id"], row["unit"], row["invoice_id"])
            fused[key] += 1 / (60 + rank)
            rows.setdefault(key, row)
    ordered = sorted(fused, key=fused.get, reverse=True)[:limit]
    return [rows[key] | {"score": round(fused[key], 6)} for key in ordered]


def verify(conn, left_ids, right_ids):
    def side(ids):
        marks = ",".join("%s" for _ in ids)
        grouped = defaultdict(list)
        for row in conn.execute(
            f"""SELECT i.*, d.name FROM invoices i JOIN documents d ON d.id=i.document_id
                WHERE i.document_id IN ({marks}) ORDER BY i.document_id,i.ordinal""", ids,
        ):
            grouped[row["identity"] or row["id"]].append(invoice_record(row))
        return grouped
    left, right = side(left_ids), side(right_ids)
    results = []
    for key in sorted(left.keys() | right.keys()):
        a, b = left.get(key, []), right.get(key, [])
        diff, unknown = [], []
        if len(a) > 1 or len(b) > 1:
            status = "ambiguous"
        elif not a or not b:
            status = "unmatched"
        else:
            diff, unknown = differences(a[0]["data"], b[0]["data"])
            status = "mismatch" if diff else "ambiguous" if unknown else "matched"
        results.append({"status": status, "left": a, "right": b, "differences": diff, "uncertain": unknown})
    return results


def save_comparison(conn, comparison_id, left_ids, right_ids):
    conn.execute("DELETE FROM comparison_results WHERE comparison_id=%s", (comparison_id,))
    results = verify(conn, left_ids, right_ids)
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO comparison_results VALUES(%s,%s,%s,%s,%s,%s,%s)",
            ((comparison_id, ordinal, item["status"], encode([row["id"] for row in item["left"]]),
              encode([row["id"] for row in item["right"]]), encode(item["differences"]), encode(item["uncertain"]))
             for ordinal, item in enumerate(results, 1)),
        )


def refresh_comparisons(conn, document_id):
    rows = conn.execute("""SELECT * FROM comparisons c
        WHERE EXISTS (SELECT 1 FROM jsonb_array_elements_text(c.left_ids::jsonb) AS entry(id) WHERE id=%s)
           OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(c.right_ids::jsonb) AS entry(id) WHERE id=%s)""",
                        (document_id, document_id)).fetchall()
    for row in rows:
        save_comparison(conn, row["id"], json.loads(row["left_ids"]), json.loads(row["right_ids"]))


def read_comparison(conn, comparison_id, limit, offset):
    counts = dict.fromkeys(("matched", "mismatch", "unmatched", "ambiguous"), 0)
    counts.update((row[0], row[1]) for row in conn.execute(
        "SELECT status,count(*) FROM comparison_results WHERE comparison_id=%s GROUP BY status", (comparison_id,),
    ))
    def details(ids):
        result = []
        for invoice_id in json.loads(ids):
            row = conn.execute("""SELECT i.*,d.name FROM invoices i JOIN documents d ON d.id=i.document_id
                WHERE i.id=%s""", (invoice_id,)).fetchone()
            if row is not None:
                result.append(invoice_record(row))
        return result
    items = []
    for row in conn.execute(
        "SELECT * FROM comparison_results WHERE comparison_id=%s ORDER BY ordinal LIMIT %s OFFSET %s",
        (comparison_id, limit, offset),
    ):
        items.append({"status": row["status"], "left": details(row["left_invoices"]), "right": details(row["right_invoices"]),
                      "differences": json.loads(row["differences"]), "uncertain": json.loads(row["uncertain"])})
    return {"id": comparison_id, "counts": counts, "total": sum(counts.values()), "items": items}


def new_id():
    return uuid4().hex


def drop_test_schema(schema):
    if not re.fullmatch(r"doculens_test_[a-f0-9]+", schema):
        raise ValueError("Refusing to drop a non-test schema")
    with connect(database_url(), connect_timeout=5) as conn:
        conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
