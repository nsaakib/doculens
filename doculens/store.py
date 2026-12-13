from collections import defaultdict
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .invoices import concepts, differences, identity, validate


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def unpack(row, *fields):
    record = dict(row)
    for field in fields:
        record[field] = json.loads(record[field])
    return record


def index(conn, document_id, unit, invoice_id, text):
    conn.execute("INSERT INTO search_index VALUES(?,?,?,?,?)",
                 (document_id, unit, invoice_id, text, concepts(text)))


def invoice_text(data):
    values = [value for value in data.values() if isinstance(value, str)]
    for item in data["line_items"]:
        values.extend(value for value in item.values() if isinstance(value, str))
    return " ".join(values)


def add_event(conn, document_id, stage, detail):
    conn.execute("INSERT INTO events(document_id,stage,detail) VALUES(?,?,?)", (document_id, stage, detail))


class Store:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.files = self.directory / "files"
        self.files.mkdir(exist_ok=True)
        with self.session() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))

    @contextmanager
    def session(self, *, write=False):
        conn = sqlite3.connect(self.directory / "doculens.sqlite3", timeout=20)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def file(self, document_id, kind):
        return self.files / f"{document_id}.{kind}"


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
        document_ids.update(row[0] for row in conn.execute("SELECT document_id FROM invoices WHERE identity=?", (item,)))
    for document_id in document_ids:
        rows = conn.execute("SELECT * FROM invoices WHERE document_id=?", (document_id,)).fetchall()
        review = False
        for row in rows:
            duplicate = row["identity"] is not None and conn.execute(
                "SELECT 1 FROM invoices WHERE identity=? AND id<>? LIMIT 1", (row["identity"], row["id"]),
            ).fetchone() is not None
            issues = validate(json.loads(row["data"]), duplicate)
            review |= bool(issues)
            conn.execute("UPDATE invoices SET issues=? WHERE id=?", (encode(issues), row["id"]))
        conn.execute(
            """UPDATE documents SET status=?, updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND status IN ('completed','needs_review')""",
            ("needs_review" if review or not rows else "completed", document_id),
        )


def search(conn, query, mode, filters, limit=50):
    tokens = re.findall(r"[^\W_]+", query.casefold())[:24]
    if not tokens:
        return []
    terms = concepts(query).split() if mode == "semantic" else []
    # Company names and invoice numbers still anchor semantic results.
    text_query = " AND ".join('"' + token + '"' for token in tokens)
    match = "(content : (" + text_query + "))"
    if terms:
        match += " OR (concepts : (" + " OR ".join(terms) + "))"
    clauses = ["search_index MATCH ?"]
    args = [match]
    if filters.get("status"):
        clauses.append("d.status=?")
        args.append(filters["status"])
    if filters.get("kind"):
        clauses.append("d.kind=?")
        args.append(filters["kind"])
    sql = """
        SELECT s.document_id,s.unit,s.invoice_id,d.name,d.kind,d.status,
               snippet(search_index,3,'','',' … ',24) AS excerpt
        FROM search_index s JOIN documents d ON d.id=s.document_id
        WHERE """ + " AND ".join(clauses) + " ORDER BY bm25(search_index,0,0,0,4,1) LIMIT ?"
    return [dict(row) for row in conn.execute(sql, (*args, limit))]


def verify(conn, left_ids, right_ids):
    def side(ids):
        marks = ",".join("?" for _ in ids)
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
    conn.execute("DELETE FROM comparison_results WHERE comparison_id=?", (comparison_id,))
    conn.executemany(
        "INSERT INTO comparison_results VALUES(?,?,?,?,?,?,?)",
        ((comparison_id, ordinal, item["status"], encode([row["id"] for row in item["left"]]),
          encode([row["id"] for row in item["right"]]), encode(item["differences"]), encode(item["uncertain"]))
         for ordinal, item in enumerate(verify(conn, left_ids, right_ids), 1)),
    )


def refresh_comparisons(conn, document_id):
    rows = conn.execute("""SELECT * FROM comparisons c
        WHERE EXISTS (SELECT 1 FROM json_each(c.left_ids) WHERE value=?)
           OR EXISTS (SELECT 1 FROM json_each(c.right_ids) WHERE value=?)""", (document_id, document_id)).fetchall()
    for row in rows:
        save_comparison(conn, row["id"], json.loads(row["left_ids"]), json.loads(row["right_ids"]))


def read_comparison(conn, comparison_id, limit, offset):
    counts = dict.fromkeys(("matched", "mismatch", "unmatched", "ambiguous"), 0)
    counts.update(conn.execute(
        "SELECT status,count(*) FROM comparison_results WHERE comparison_id=? GROUP BY status", (comparison_id,),
    ))
    def details(ids):
        result = []
        for invoice_id in json.loads(ids):
            row = conn.execute("""SELECT i.*,d.name FROM invoices i JOIN documents d ON d.id=i.document_id
                WHERE i.id=?""", (invoice_id,)).fetchone()
            if row is not None:
                result.append(invoice_record(row))
        return result
    items = []
    for row in conn.execute(
        "SELECT * FROM comparison_results WHERE comparison_id=? ORDER BY ordinal LIMIT ? OFFSET ?",
        (comparison_id, limit, offset),
    ):
        items.append({"status": row["status"], "left": details(row["left_invoices"]), "right": details(row["right_invoices"]),
                      "differences": json.loads(row["differences"]), "uncertain": json.loads(row["uncertain"])})
    return {"id": comparison_id, "counts": counts, "total": sum(counts.values()), "items": items}


def new_id():
    return uuid4().hex
