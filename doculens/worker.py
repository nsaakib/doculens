from contextlib import contextmanager
import json
import os
import sys
from threading import Event, Thread
import time

from . import parsers
from .invoices import FIELDS, ai_extract, ai_map_headers, from_lines, from_rows, identity, key_for, money, page_groups
from .embeddings import EmbeddingUnavailable
from .store import (Store, add_event, embed_pending, encode, index, invoice_text, new_id, reconcile_validation,
                    refresh_comparisons)


LEASE = max(5, int(os.getenv("DOCULENS_LEASE_SECONDS", "90")))
MAX_ATTEMPTS = 3
PAGE_BATCH = 20


class LeaseLost(Exception):
    pass


def schedule(conn, document_id, stage, first=0, last=0):
    conn.execute("INSERT INTO jobs(document_id,stage,first_unit,last_unit) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                 (document_id, stage, first, last))


def claim(store):
    now = time.time()
    with store.session(write=True) as conn:
        abandoned = conn.execute(
            "SELECT * FROM jobs WHERE status='running' AND lease_until<%s AND attempts>=%s", (now, MAX_ATTEMPTS),
        ).fetchall()
        for job in abandoned:
            record_failure(conn, job, "Worker stopped before completing this job")
        row = conn.execute(
            """SELECT j.*, d.kind FROM jobs j JOIN documents d ON j.document_id=d.id
               WHERE (j.status='queued' AND j.available_at<=%s) OR (j.status='running' AND j.lease_until<%s)
               ORDER BY j.attempts, j.id LIMIT 1""", (now, now),
        ).fetchone()
        if row is None:
            return None
        job = dict(row) | {"token": new_id(), "attempts": row["attempts"] + 1}
        conn.execute(
            "UPDATE jobs SET status='running',token=%s,attempts=%s,lease_until=%s WHERE id=%s",
            (job["token"], job["attempts"], now + LEASE, job["id"]),
        )
        conn.execute("UPDATE documents SET status='processing', stage=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                     (job["stage"], job["document_id"]))
        if job["attempts"] > 1:
            add_event(conn, job["document_id"], job["stage"], f"Resuming job at attempt {job['attempts']}")
        return job


def require_owner(conn, job):
    if not conn.execute("SELECT 1 FROM jobs WHERE id=%s AND token=%s AND status='running'",
                        (job["id"], job["token"])).fetchone():
        raise LeaseLost


@contextmanager
def heartbeat(store, job):
    stop = Event()
    def renew():
        while not stop.wait(LEASE / 3):
            with store.session(write=True) as conn:
                count = conn.execute(
                    "UPDATE jobs SET lease_until=%s WHERE id=%s AND token=%s AND status='running'",
                    (time.time() + LEASE, job["id"], job["token"]),
                ).rowcount
            if not count:
                return
    thread = Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def save_sources(store, job, rows):
    if not rows:
        return
    document_id = job["document_id"]
    with store.session(write=True) as conn:
        require_owner(conn, job)
        for unit, label, method, content, payload, error in rows:
            conn.execute(
                """INSERT INTO sources VALUES(%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT(document_id,unit) DO UPDATE SET
                   label=excluded.label,method=excluded.method,content=excluded.content,payload=excluded.payload,error=excluded.error""",
                (document_id, unit, label.replace("\0", ""), method, content.replace("\0", ""), payload, error),
            )
            conn.execute("DELETE FROM search_index WHERE document_id=%s AND unit=%s AND invoice_id IS NULL", (document_id, unit))
            if content:
                index(conn, document_id, unit, None, content)
        conn.execute("UPDATE documents SET updated_at=CURRENT_TIMESTAMP WHERE id=%s", (document_id,))


def inspect(store, job, path):
    kind, document_id = job["kind"], job["document_id"]
    total = parsers.page_count(path, kind) if kind not in parsers.TABLES else 0
    with store.session(write=True) as conn:
        require_owner(conn, job)
        conn.execute("UPDATE documents SET total=%s WHERE id=%s", (total, document_id))
        if kind in parsers.TABLES:
            schedule(conn, document_id, "sheets")
        else:
            for start in range(1, total + 1, PAGE_BATCH):
                schedule(conn, document_id, "pages", start, min(start + PAGE_BATCH - 1, total))
        finish(conn, job)


def read_pages(store, job, path):
    document_id = job["document_id"]
    with store.session() as conn:
        seen = {row[0] for row in conn.execute(
            "SELECT unit FROM sources WHERE document_id=%s AND error IS NULL AND unit BETWEEN %s AND %s",
            (document_id, job["first_unit"], job["last_unit"]),
        )}
    with parsers.open_pages(path, job["kind"]) as document:
        for unit in range(job["first_unit"], job["last_unit"] + 1):
            if unit in seen:
                continue
            try:
                content, method = parsers.read_page(document, job["kind"], unit)
                error = None
            except Exception as exc:
                content, method, error = "", "failed", failure_message(exc)
            save_sources(store, job, [(unit, f"Page {unit}", method, content, None, error)])
    with store.session(write=True) as conn:
        require_owner(conn, job)
        finish(conn, job)


def column_name(index):
    value = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        value = chr(65 + remainder) + value
    return value


MAX_HEADER_LOOKUPS = 5


def header_candidate(values):
    """A row of at least three text cells with no amounts can be a header row."""
    filled = [value for value in values if value]
    return len(filled) >= 3 and all(money(value) is None and len(value) <= 60 for value in filled)


def read_sheets(store, job, path):
    pending = []
    unit = 0
    for sheet, rows in parsers.sheets(path, job["kind"]):
        headers, mapped_by, lookups = None, None, 0
        for number, row in enumerate(rows, 1):
            if number > parsers.MAX_ROWS or len(row) > 1024:
                raise ValueError("Spreadsheet row or column limit exceeded")
            values = [parsers.display(value) for value in row]
            if not any(values):
                continue
            unit += 1
            if unit > parsers.MAX_ROWS:
                raise ValueError("Spreadsheet exceeds 100,000 nonempty rows")
            candidate = [key_for(value.replace("_", " ")) for value in values]
            recognised = "number" in candidate and sum(key is not None for key in candidate) >= 2
            from_llm = False
            if not recognised and headers is None and lookups < MAX_HEADER_LOOKUPS and header_candidate(values):
                lookups += 1
                if mapped := ai_map_headers(values):
                    candidate, recognised, from_llm = mapped, True, True
            if recognised:
                headers = candidate
                mapped_by = "llm" if from_llm else "rules"
                fields, cells = {}, {}
            elif headers:
                fields = {key: value for key, value in zip(headers, values) if key and value}
                cells = {key: f"{column_name(idx)}{number}" for idx, key in enumerate(headers, 1) if key}
            else:
                fields, cells = {}, {}
            content = " | ".join(value for value in values if value)[:parsers.MAX_TEXT]
            pending.append((unit, f"{sheet} · row {number}", "sheet", content, encode({
                "sheet": sheet, "row": number, "fields": fields, "cells": cells, "mapped_by": mapped_by,
            }), None))
            if len(pending) >= 100:
                save_sources(store, job, pending)
                pending.clear()
    save_sources(store, job, pending)
    with store.session(write=True) as conn:
        require_owner(conn, job)
        conn.execute("UPDATE documents SET total=%s WHERE id=%s", (unit, job["document_id"]))
        finish(conn, job)


def extract(store, job):
    document_id = job["document_id"]
    with store.session() as conn:
        failed = conn.execute("SELECT unit FROM sources WHERE document_id=%s AND error IS NOT NULL", (document_id,)).fetchall()
        usable = conn.execute(
            "SELECT 1 FROM sources WHERE document_id=%s AND error IS NULL AND content<>'' LIMIT 1", (document_id,),
        ).fetchone() is not None
        sources = conn.execute(
            "SELECT unit,content,payload FROM sources WHERE document_id=%s AND error IS NULL ORDER BY unit", (document_id,),
        )
        if job["kind"] in parsers.TABLES:
            records = from_rows(sources)
        else:
            records = []
            for lines in page_groups(sources):
                data = ai_extract(from_lines(lines), lines)
                if not any(data[field] is not None for field in FIELDS) and not data["line_items"]:
                    continue
                units = sorted({unit for unit, _ in lines})
                if failed:
                    data["flags"].append("Source has unreadable pages. Check invoice completeness.")
                records.append((data, units))
    with store.session(write=True) as conn:
        require_owner(conn, job)
        old = conn.execute(
            """SELECT i.*, EXISTS(SELECT 1 FROM corrections c WHERE c.invoice_id=i.id) AS corrected
               FROM invoices i WHERE i.document_id=%s""", (document_id,),
        ).fetchall()
        affected = {row["identity"] for row in old}
        corrected = [row for row in old if row["corrected"]]
        conn.execute("UPDATE invoices SET ordinal=-ordinal WHERE document_id=%s", (document_id,))
        conn.execute("DELETE FROM invoices WHERE document_id=%s AND id NOT IN (SELECT invoice_id FROM corrections)", (document_id,))
        conn.execute("DELETE FROM search_index WHERE document_id=%s AND invoice_id IS NOT NULL", (document_id,))
        preserved = set()
        for ordinal, (data, units) in enumerate(records, 1):
            key = identity(data)
            matching = [row for row in corrected if row["id"] not in preserved and (
                row["source_units"] == encode(units) or (key is not None and key == row["identity"])
            )]
            if len(matching) == 1:
                previous = matching[0]
                invoice_id = previous["id"]
                preserved.add(invoice_id)
                saved = json.loads(previous["data"])
                audited = conn.execute("SELECT before_data,after_data FROM corrections WHERE invoice_id=%s", (invoice_id,))
                edited = set()
                for change in audited:
                    before, after = (json.loads(change[field]) for field in ("before_data", "after_data"))
                    edited.update(field for field in after if field not in {"flags", "extractor", "evidence"} and before[field] != after[field])
                for field in edited:
                    data[field] = saved[field]
                    if field in saved["evidence"]:
                        data["evidence"][field] = saved["evidence"][field]
                conn.execute("UPDATE invoices SET ordinal=%s,identity=%s,data=%s,source_units=%s,version=version+1 WHERE id=%s",
                             (ordinal, identity(data), encode(data), encode(units), invoice_id))
            else:
                invoice_id = new_id()
                conn.execute("INSERT INTO invoices VALUES(%s,%s,%s,%s,%s,%s,%s,1)",
                             (invoice_id, document_id, ordinal, key, encode(data), encode(units), "[]"))
            affected.add(identity(data))
            index(conn, document_id, units[0], invoice_id, invoice_text(data))
        for ordinal, row in enumerate((row for row in corrected if row["id"] not in preserved), len(records) + 1):
            data = json.loads(row["data"])
            data["flags"].append("Previously corrected record could not be linked after reprocessing")
            conn.execute("UPDATE invoices SET ordinal=%s,data=%s,version=version+1 WHERE id=%s", (ordinal, encode(data), row["id"]))
            index(conn, document_id, json.loads(row["source_units"])[0], row["id"], invoice_text(data))
        status = "partial" if failed and usable else "failed" if failed else "completed" if records else "needs_review"
        error = f"{len(failed)} source pages failed" if failed else "No invoices found" if not records else None
        conn.execute("UPDATE documents SET status=%s,stage='done',error=%s,updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                     (status, error, document_id))
        reconcile_validation(conn, [document_id], affected)
        refresh_comparisons(conn, document_id)
        add_event(conn, document_id, "done", f"Extracted {len(records)} invoice records")
        finish(conn, job)


def finish(conn, job):
    conn.execute("UPDATE jobs SET status='done',token=NULL,error=NULL WHERE id=%s", (job["id"],))
    if job["stage"] in {"pages", "sheets"}:
        pending = conn.execute(
            """SELECT 1 FROM jobs WHERE document_id=%s AND stage IN ('pages','sheets')
               AND status IN ('queued','running') LIMIT 1""", (job["document_id"],),
        ).fetchone()
        if not pending:
            schedule(conn, job["document_id"], "extract")


def record_failure(conn, job, message):
    document_id = job["document_id"]
    conn.execute("UPDATE jobs SET status='failed',token=NULL,error=%s WHERE id=%s", (message, job["id"]))
    if job["stage"] == "pages":
        for unit in range(job["first_unit"], job["last_unit"] + 1):
            conn.execute("INSERT INTO sources VALUES(%s,%s,%s,'failed','',NULL,%s) ON CONFLICT DO NOTHING",
                         (document_id, unit, f"Page {unit}", message))
        pending = conn.execute(
            "SELECT 1 FROM jobs WHERE document_id=%s AND stage='pages' AND status IN ('queued','running')", (document_id,),
        ).fetchone()
        if not pending:
            schedule(conn, document_id, "extract")
    else:
        conn.execute("UPDATE documents SET status='failed',error=%s,updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                     (message, document_id))
    add_event(conn, document_id, job["stage"], message)


def failure_message(error):
    value = str(error)
    if isinstance(error, (RuntimeError, ValueError)) and value.startswith((
        "No readable", "Password-protected", "Document must", "Tesseract", "Image exceeds",
        "Spreadsheet", "Expanded workbook",
    )):
        return value
    return f"Could not process the source ({type(error).__name__})"


def embed_some(store):
    try:
        return embed_pending(store)
    except EmbeddingUnavailable as exc:
        print(f"DocuLens embeddings unavailable: {exc}", file=sys.stderr, flush=True)
        return False


def run_one(store):
    job = claim(store)
    if not job:
        # Idle workers attach vectors to new or stale search passages.
        return embed_some(store)
    try:
        with heartbeat(store, job):
            if job["stage"] == "extract":
                extract(store, job)
            else:
                handler = {"inspect": inspect, "pages": read_pages, "sheets": read_sheets}[job["stage"]]
                with store.originals.materialize(job["document_id"], job["kind"]) as path:
                    handler(store, job, path)
    except LeaseLost:
        pass
    except Exception as exc:
        message = failure_message(exc)
        with store.session(write=True) as conn:
            try:
                require_owner(conn, job)
            except LeaseLost:
                return True
            if job["attempts"] < MAX_ATTEMPTS and not isinstance(exc, (ValueError, parsers.pymupdf.FileDataError)):
                conn.execute("UPDATE jobs SET status='queued',token=NULL,error=%s,available_at=%s WHERE id=%s",
                             (message, time.time() + 2 ** job["attempts"], job["id"]))
                add_event(conn, job["document_id"], job["stage"], message + ". Retry scheduled.")
            else:
                record_failure(conn, job, message)
    return True


def main(stop=None):
    store = Store(os.getenv("DOCULENS_DATA", "data"))
    idle = 0.3
    try:
        while stop is None or not stop.is_set():
            if run_one(store):
                idle = 0.3
                continue
            if "--drain" in sys.argv:
                return
            time.sleep(idle)
            idle = min(idle * 2, 2.0)
    finally:
        store.close()


if __name__ == "__main__":
    main()
