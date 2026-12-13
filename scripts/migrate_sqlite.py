"""One-time import of the original DocuLens database into PostgreSQL."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import shutil
import sqlite3

from psycopg import sql

from doculens.parsers import FORMATS
from doculens.store import Store, index, invoice_text


TABLES = (
    "documents", "jobs", "events", "sources", "invoices", "corrections", "comparisons", "comparison_results",
)


def migrate(source, store):
    if store.originals.client is not None:
        raise ValueError("Import legacy SQLite workspaces into local disk storage")
    source_directory = Path(source).resolve()
    source_db = source_directory / "doculens.sqlite3"
    if not source_db.is_file():
        raise ValueError(f"Legacy database not found in {source_directory}")
    copied = []
    counts = {}
    try:
        with closing(sqlite3.connect(source_db.as_uri() + "?mode=ro", uri=True)) as legacy, store.session(write=True) as conn:
            legacy.row_factory = sqlite3.Row
            legacy.execute("BEGIN")
            if any(conn.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(table))).fetchone()
                   for table in TABLES):
                raise ValueError("Choose an empty target PostgreSQL schema")
            for doc in legacy.execute("SELECT id,kind FROM documents"):
                if not re.fullmatch(r"[a-f0-9]{32}", doc["id"]) or doc["kind"] not in FORMATS:
                    raise ValueError("Unexpected document file identifier in legacy data")
                target = store.file(doc["id"], doc["kind"])
                original = source_directory / "files" / target.name
                if not original.is_file():
                    raise ValueError(f"Legacy file missing: {target.name}")
                if original != target:
                    with original.open("rb") as inbound, target.open("xb") as outbound:
                        copied.append(target)
                        shutil.copyfileobj(inbound, outbound)
            for table in TABLES:
                # Table names come from the fixed schema above. Quote column
                # names read from the source metadata before using them in SQL.
                rows = legacy.execute(f"SELECT * FROM {table}")
                columns = [desc[0] for desc in rows.description]
                command = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier(table), sql.SQL(",").join(map(sql.Identifier, columns)),
                    sql.SQL(",").join(sql.Placeholder() for _ in columns),
                )
                total = 0
                with conn.cursor() as cursor:
                    while batch := rows.fetchmany(250):
                        values = []
                        for item in batch:
                            record = dict(item)
                            if table == "jobs" and record["status"] == "running":
                                record.update(status="queued", attempts=0, available_at=0, lease_until=0, token=None)
                            values.append(tuple(
                                record[key].replace("\0", "") if isinstance(record[key], str) else record[key]
                                for key in columns
                            ))
                        cursor.executemany(command, values)
                        total += len(values)
                counts[table] = total
            for table in ("jobs", "events", "corrections"):
                conn.execute(
                    sql.SQL("SELECT setval(pg_get_serial_sequence(%s,'id'), COALESCE(max(id),1), count(*)>0) FROM {}")
                    .format(sql.Identifier(table)), (table,),
                )
            for row in conn.execute("SELECT document_id,unit,content FROM sources WHERE content<>'' AND error IS NULL"):
                index(conn, row["document_id"], row["unit"], None, row["content"])
            for row in conn.execute("SELECT id,document_id,data,source_units FROM invoices"):
                index(conn, row["document_id"], json.loads(row["source_units"])[0], row["id"],
                      invoice_text(json.loads(row["data"])))
        return counts
    except BaseException:
        for target in copied:
            target.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="Directory containing the legacy database and files")
    parser.add_argument("--data", required=True, help="Directory to use for the new application's files")
    args = parser.parse_args()
    store = Store(args.data)
    try:
        print(json.dumps(migrate(args.source, store), indent=2))
    finally:
        store.close()


if __name__ == "__main__":
    main()
