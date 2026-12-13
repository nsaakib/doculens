import argparse
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time
from threading import Event, Thread

from fastapi.testclient import TestClient
import psutil
from psycopg import connect

from doculens.api import create_app
from doculens.store import database_url, drop_test_schema, new_id
from scripts.fixtures import large_fixture, small_fixtures


@contextmanager
def workers(directory, count, lease=90):
    env = {**os.environ, "DOCULENS_DATA": str(directory), "DOCULENS_LEASE_SECONDS": str(lease)}
    processes = []
    def start():
        process = subprocess.Popen([sys.executable, "-m", "doculens.worker"], env=env)
        processes.append(process)
        return process
    try:
        for _ in range(count):
            start()
        yield processes, start
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            process.wait(timeout=10)


@contextmanager
def test_database():
    schema = "doculens_test_" + new_id()
    previous = os.environ.get("DOCULENS_DB_SCHEMA")
    os.environ["DOCULENS_DB_SCHEMA"] = schema
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("DOCULENS_DB_SCHEMA", None)
        else:
            os.environ["DOCULENS_DB_SCHEMA"] = previous
        drop_test_schema(schema)


@contextmanager
def memory_sample(processes):
    stats = {"peak_process_tree_rss_mib": 0}
    stop = Event()
    def sample():
        while not stop.is_set():
            rss = psutil.Process().memory_info().rss
            for process in list(processes):
                try:
                    worker = psutil.Process(process.pid)
                    rss += worker.memory_info().rss
                    for child in worker.children(recursive=True):
                        try:
                            rss += child.memory_info().rss
                        except psutil.Error:
                            pass
                except psutil.Error:
                    pass
            stats["peak_process_tree_rss_mib"] = round(max(stats["peak_process_tree_rss_mib"], rss / 2 ** 20), 1)
            stop.wait(0.06)
    thread = Thread(target=sample, daemon=True)
    thread.start()
    try:
        yield stats
    finally:
        stop.set()
        thread.join()


def upload(client, path):
    with path.open("rb") as file:
        response = client.post("/api/documents", files={"files": (path.name, file)})
    response.raise_for_status()
    return response.json()["items"][0]["id"]


def wait(client, doc_id, timeout=360):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = client.get(f"/api/documents/{doc_id}").json()
        if row["status"] not in {"queued", "processing"}:
            return row
        time.sleep(0.12)
    raise TimeoutError(f"{doc_id} did not finish")


def fields(number, total):
    return {"number": number, "date": "2026-11-23", "supplier": "Northwind Supply", "customer": "Cedar Studio",
            "subtotal": 100, "tax": 10, "total": total, "currency": "USD"}


def same(actual, target):
    if isinstance(target, int):
        try:
            return Decimal(actual) == target
        except (TypeError, ArithmeticError):
            return False
    return actual == target


def measure_small(directory, labels):
    data_path = directory / "small_data"
    field_hits = Counter()
    field_totals = Counter()
    statuses = Counter()
    per_document = []
    item_hits = item_total = 0
    with test_database(), TestClient(create_app(data_path, token="")) as client, workers(data_path, 2):
        start = time.perf_counter()
        for name, expected in labels.items():
            before = time.perf_counter()
            doc_id = upload(client, directory / name)
            document = wait(client, doc_id)
            actual = [record["data"] for record in client.get(f"/api/documents/{doc_id}/invoices").json()["items"]]
            elapsed = round(time.perf_counter() - before, 3)
            statuses[document["status"]] += 1
            per_document.append({"file": name, "status": document["status"], "seconds": elapsed,
                                 "expected_invoices": len(expected), "actual_invoices": len(actual)})
            for ordinal, (number, total) in enumerate(expected):
                data = actual[ordinal] if ordinal < len(actual) else {}
                for key, target in fields(number, total).items():
                    field_totals[key] += 1
                    field_hits[key] += int(same(data.get(key), target))
                item_total += 1
                line_target = "Office stationery" if number == "DL-1043" else "Freight service"
                line = {"description": line_target, "quantity": 2, "unit_price": 50, "amount": 100}
                items = data.get("line_items", [])
                item_hits += int(len(items) == 1 and all(same(items[0].get(key), value) for key, value in line.items()))
        elapsed = round(time.perf_counter() - start, 3)
    return {
        "documents": per_document, "status_counts": dict(statuses), "elapsed_seconds": elapsed,
        "field_correct": sum(field_hits.values()), "field_total": sum(field_totals.values()),
        "field_accuracy": {key: field_hits[key] / total for key, total in field_totals.items()},
        "line_items_correct": item_hits, "line_items_total": item_total,
        "success_rate": (statuses["completed"] + statuses["needs_review"]) / len(labels),
        "partial_rate": statuses["partial"] / len(labels), "failure_rate": statuses["failed"] / len(labels),
    }


def measure_large(directory):
    path = directory / "annual_invoices_1000.pdf"
    large_fixture(path)
    data_path = directory / "large_data"
    with test_database(), TestClient(create_app(data_path, token="")) as client, workers(data_path, 1, lease=8) as (processes, start_worker):
        store = client.app.state.store
        with memory_sample(processes) as memory:
            started = time.perf_counter()
            doc_id = upload(client, path)
            # Page 1 is an OCR page. Stop the worker inside the first range
            # after it has saved at least one page.
            deadline = time.monotonic() + 20
            checkpoint = []
            while time.monotonic() < deadline:
                with store.session() as conn:
                    checkpoint = conn.execute("""
                        SELECT s.unit,s.content FROM sources s
                        JOIN jobs j ON j.document_id=s.document_id AND j.stage='pages'
                          AND s.unit BETWEEN j.first_unit AND j.last_unit
                        WHERE s.document_id=%s AND j.status='running' AND s.error IS NULL
                    """, (doc_id,)).fetchall()
                if checkpoint:
                    processes[0].kill()
                    processes[0].wait(timeout=5)
                    break
                time.sleep(0.008)
            if not checkpoint:
                raise RuntimeError("Could not kill worker during a page-range job")
            start_worker()
            start_worker()
            doc = wait(client, doc_id)
            elapsed = round(time.perf_counter() - started, 3)
        with store.session() as conn:
            count = conn.execute("SELECT COUNT(*) FROM sources WHERE document_id=%s", (doc_id,)).fetchone()[0]
            status = {row[0]: row[1] for row in conn.execute("SELECT method,count(*) FROM sources WHERE document_id=%s GROUP BY method", (doc_id,))}
            invoice_rows = conn.execute("SELECT data,source_units FROM invoices WHERE document_id=%s", (doc_id,)).fetchall()
            crossed = next((json.loads(row["source_units"]) for row in invoice_rows if json.loads(row["data"])["number"] == "BIG-0020"), None)
            verified = all(conn.execute("SELECT content FROM sources WHERE document_id=%s AND unit=%s", (doc_id, row["unit"])).fetchone()[0]
                           == row["content"] for row in checkpoint)
            reclaimed = conn.execute("SELECT count(*) FROM jobs WHERE document_id=%s AND stage='pages' AND attempts>1", (doc_id,)).fetchone()[0]
            distinct = {json.loads(row["data"])["number"] for row in invoice_rows}
    expected = {f"BIG-{unit:04d}" for unit in range(1, 1001) if unit != 21}
    result = {
        "status": doc["status"], "pages": count, "failed_pages": doc["failed_units"],
        "ocr_pages": status.get("ocr", 0), "digital_pages": status.get("text", 0), "invoice_count": len(invoice_rows),
        "expected_invoices": len(expected), "invoice_numbers_correct": len(expected & distinct),
        "elapsed_seconds_including_restart": elapsed, "file_bytes": path.stat().st_size,
        "worker_processes_after_restart": 2, "saved_pages_before_termination": len(checkpoint),
        "checkpoint_content_retained": verified, "reclaimed_page_ranges": reclaimed,
        "cross_range_invoice_pages": crossed, **memory,
    }
    if count != 1000 or doc["failed_units"] or not verified or reclaimed < 1 or crossed != [20, 21] or len(invoice_rows) != 999 or distinct != expected:
        raise AssertionError(result)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("docs/evaluation-results.json"))
    parser.add_argument("--small-only", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="doculens-eval-") as work:
        directory = Path(work)
        labels = small_fixtures(directory)
        result = {
            "environment": {"platform": platform.platform(), "cpu": platform.processor(), "logical_cores": os.cpu_count(),
                            "ram_gib": round(psutil.virtual_memory().total / 2 ** 30, 1), "python": platform.python_version(),
                            "extractor": "rules + LLM" if os.getenv("DOCULENS_LLM_MODEL") else "local rules"},
            "labeled_sample": measure_small(directory, labels),
        }
        with connect(database_url()) as conn:
            result["environment"]["database"] = conn.execute("SHOW server_version").fetchone()[0]
            result["environment"]["pgvector"] = conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()[0]
        if not args.small_only:
            result["mixed_pdf"] = measure_large(directory)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
