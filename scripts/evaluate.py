"""Measure extraction accuracy, processing time, success rate and search quality.

Runs the real API, PostgreSQL queue, worker processes, OCR and embedding model
against the labeled corpus from scripts/dataset.py. With DOCULENS_LLM_MODEL set,
the same run measures rules + LLM extraction.

    python -m scripts.evaluate              # labeled corpus + search quality
    python -m scripts.evaluate --large      # also the 1,000-page PDF benchmark
"""
import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from threading import Event, Thread

from fastapi.testclient import TestClient
import psutil
from psycopg import connect

from doculens import embeddings
from doculens.api import create_app
from doculens.invoices import ai_model
from doculens.store import database_url, drop_test_schema, new_id
from scripts.dataset import SEARCH_QUERIES, build
from scripts.fixtures import large_fixture


HEADER_FIELDS = ("number", "date", "supplier", "customer", "subtotal", "tax", "total", "currency")
MONEY_FIELDS = {"subtotal", "tax", "total"}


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


def wait(client, doc_id, timeout=600):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = client.get(f"/api/documents/{doc_id}").json()
        if row["status"] not in {"queued", "processing"}:
            return row
        time.sleep(0.1)
    raise TimeoutError(f"{doc_id} did not finish")


def text(value):
    return " ".join(str(value).casefold().split())


def equal(field, actual, expected):
    if actual is None:
        return False
    if field in MONEY_FIELDS or field in {"quantity", "unit_price", "amount"}:
        try:
            return Decimal(str(actual)) == Decimal(str(expected))
        except InvalidOperation:
            return False
    return text(actual) == text(expected)


def item_match(actual, expected):
    return text(actual.get("description") or "") == text(expected["description"]) and all(
        equal(key, actual.get(key), expected[key]) for key in ("quantity", "unit_price", "amount"))


def pair(actual, expected):
    """Match extracted records to labels by invoice number, then by order."""
    pairs, used = [], set()
    for label in expected:
        index = next((i for i, record in enumerate(actual)
                      if i not in used and equal("number", record.get("number"), label["number"])), None)
        if index is None:
            index = next((i for i in range(len(actual)) if i not in used), None)
        if index is not None:
            used.add(index)
        pairs.append((actual[index] if index is not None else None, label))
    return pairs, len(actual) - len(used)


def percent(hits, total):
    return round(100 * hits / total, 1) if total else None


def extraction(directory, corpus, worker_count):
    data_path = directory / "data"
    fields = Counter()
    wrong = Counter()
    missing = Counter()
    by_format = defaultdict(Counter)
    by_template = defaultdict(Counter)
    statuses = Counter()
    items = Counter()
    documents, timings, records = [], [], {}
    with test_database(), TestClient(create_app(data_path, token="")) as client, workers(data_path, worker_count):
        started = time.perf_counter()
        for doc in corpus:
            before = time.perf_counter()
            doc_id = upload(client, directory / doc["file"])
            row = wait(client, doc_id)
            elapsed = time.perf_counter() - before
            timings.append(elapsed)
            invoices = client.get(f"/api/documents/{doc_id}/invoices", params={"limit": 100}).json()["items"]
            actual = [record["data"] for record in invoices]
            failed = row["status"] == "failed"
            statuses[row["status"]] += 1
            correct_failure = failed == doc["expect_failure"]
            pairs, extra = pair(actual, doc["invoices"])
            doc_fields = Counter()
            for record, label in pairs:
                records[label["number"]] = label["theme"]
                for field in HEADER_FIELDS:
                    value = record.get(field) if record else None
                    hit = equal(field, value, label[field])
                    fields[field, "total"] += 1
                    fields[field, "correct"] += hit
                    if not hit:
                        (missing if value is None else wrong)[field] += 1
                    doc_fields["total"] += 1
                    doc_fields["correct"] += hit
                    for bucket in (by_format[doc["format"]], by_template[doc["template"]]):
                        bucket["total"] += 1
                        bucket["correct"] += hit
                extracted = (record or {}).get("line_items", [])
                matched = sum(any(item_match(item, expected) for item in extracted) for expected in label["line_items"])
                items["expected"] += len(label["line_items"])
                items["extracted"] += len(extracted)
                items["matched"] += matched
                items["correct_extracted"] += sum(any(item_match(item, expected) for expected in label["line_items"])
                                                  for item in extracted)
            documents.append({
                "file": doc["file"], "format": doc["format"], "template": doc["template"], "quality": doc["quality"],
                "status": row["status"], "expected_failure": doc["expect_failure"], "failure_handled": correct_failure,
                "seconds": round(elapsed, 3), "pages_or_rows": row["total"],
                "invoices_expected": len(doc["invoices"]), "invoices_extracted": len(actual), "extra_records": extra,
                "field_accuracy": percent(doc_fields["correct"], doc_fields["total"]),
                "issues": sorted({issue["code"] for record in invoices for issue in record["issues"]}),
                "confidence": dict(Counter(level for record in actual for level in record.get("confidence", {}).values())),
            })
        wall = time.perf_counter() - started
        search = search_quality(client, records, {d['file']: {i['number'] for i in d['invoices']} for d in corpus})
    readable = [d for d in documents if not d["expected_failure"]]
    total_fields = sum(fields[f, "total"] for f in HEADER_FIELDS)
    return {
        "files": len(corpus), "labeled_invoices": sum(len(d["invoices"]) for d in corpus),
        "header_field_accuracy": percent(sum(fields[f, "correct"] for f in HEADER_FIELDS), total_fields),
        "header_fields_correct": sum(fields[f, "correct"] for f in HEADER_FIELDS), "header_fields_total": total_fields,
        "wrong_value_rate": percent(sum(wrong.values()), total_fields),
        "missing_value_rate": percent(sum(missing.values()), total_fields),
        "per_field": {f: {"accuracy": percent(fields[f, "correct"], fields[f, "total"]), "wrong": wrong[f], "missing": missing[f]}
                      for f in HEADER_FIELDS},
        "per_format": {k: percent(v["correct"], v["total"]) for k, v in sorted(by_format.items())},
        "per_template": {k: percent(v["correct"], v["total"]) for k, v in sorted(by_template.items())},
        "line_items": {"expected": items["expected"], "extracted": items["extracted"], "matched": items["matched"],
                       "recall": percent(items["matched"], items["expected"]),
                       "precision": percent(items["correct_extracted"], items["extracted"])},
        "status_counts": dict(statuses),
        "document_success_rate": percent(sum(d["status"] in {"completed", "needs_review"} for d in readable), len(readable)),
        "document_partial_rate": percent(sum(d["status"] == "partial" for d in readable), len(readable)),
        "document_failure_rate": percent(sum(d["status"] == "failed" for d in readable), len(readable)),
        "corrupted_files_rejected": f"{sum(d['status'] == 'failed' for d in documents if d['expected_failure'])}"
                                    f"/{sum(d['expected_failure'] for d in documents)}",
        "timing_seconds": {"total_wall": round(wall, 2), "mean": round(statistics.mean(timings), 2),
                           "p50": round(statistics.median(timings), 2),
                           "p95": round(sorted(timings)[max(0, round(0.95 * len(timings)) - 1)], 2),
                           "max": round(max(timings), 2)},
        "documents": documents, "search": search,
    }


def search_quality(client, themes, labels_by_file):
    """hit@1, precision@5 and MRR for labeled queries in each search mode."""
    deadline = time.monotonic() + 600
    while client.get("/api/settings").json()["pending_embeddings"] and time.monotonic() < deadline:
        time.sleep(0.5)
    number_of = {}
    for doc in client.get("/api/documents", params={"limit": 100}).json()["items"]:
        for record in client.get(f"/api/documents/{doc['id']}/invoices", params={"limit": 100}).json()["items"]:
            number_of[record["id"]] = record["data"]["number"]
            for unit in record["source_units"]:
                number_of.setdefault((doc["id"], unit), set()).add(record["data"]["number"])
    def numbers(item):
        if item["invoice_id"]:
            return {number_of.get(item["invoice_id"])}
        # Sources without an extracted invoice fall back to the labels of their file.
        return number_of.get((item["document_id"], item["unit"])) or labels_by_file.get(item["name"], set())
    results = {}
    positives = [case for case in SEARCH_QUERIES if case["theme"]]
    for mode in ("keyword", "semantic", "hybrid"):
        hit1, p5, rr, per_query, false_hits = 0, 0.0, 0.0, [], 0
        for case in SEARCH_QUERIES:
            if not case["theme"]:
                items = client.get("/api/search", params={"q": case["query"], "mode": mode, "limit": 10}).json()["items"]
                false_hits += bool(items)
                per_query.append({"query": case["query"], "type": "negative", "results": len(items)})
                continue
            relevant = {number for number, theme in themes.items() if theme == case["theme"]}
            started = time.perf_counter()
            items = client.get("/api/search", params={"q": case["query"], "mode": mode, "limit": 10}).json()["items"]
            latency = time.perf_counter() - started
            flags = [bool(numbers(item) & relevant) for item in items]
            hit1 += bool(flags and flags[0])
            p5 += sum(flags[:5]) / 5
            first = next((rank for rank, flag in enumerate(flags, 1) if flag), None)
            rr += 1 / first if first else 0
            per_query.append({"query": case["query"], "type": case["kind"], "results": len(items),
                              "first_relevant_rank": first, "latency_ms": round(latency * 1000, 1)})
        count = len(positives)
        negatives = len(SEARCH_QUERIES) - count
        results[mode] = {"hit_at_1": percent(hit1, count), "precision_at_5": round(100 * p5 / count, 1),
                         "mrr": round(rr / count, 3),
                         "unrelated_queries_with_results": f"{false_hits}/{negatives}", "queries": per_query}
    return results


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
    parser.add_argument("--large", action="store_true", help="also run the 1,000-page PDF benchmark")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="doculens-eval-") as work:
        directory = Path(work)
        corpus = build(directory)
        result = {
            "environment": {"platform": platform.platform(), "cpu": platform.processor(), "logical_cores": os.cpu_count(),
                            "ram_gib": round(psutil.virtual_memory().total / 2 ** 30, 1), "python": platform.python_version(),
                            "extractor": f"rules + LLM ({ai_model()})" if ai_model() else "local rules (no LLM configured)",
                            "embeddings": embeddings.model_id(), "workers": args.workers},
            "labeled_corpus": extraction(directory, corpus, args.workers),
        }
        with connect(database_url()) as conn:
            result["environment"]["database"] = conn.execute("SHOW server_version").fetchone()[0]
            result["environment"]["pgvector"] = conn.execute(
                "SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()[0]
        if args.large:
            result["mixed_pdf"] = measure_large(directory)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
        summary = {key: value for key, value in result["labeled_corpus"].items() if key not in {"documents", "search"}}
        summary["search"] = {mode: {k: v for k, v in data.items() if k != "queries"}
                             for mode, data in result["labeled_corpus"]["search"].items()}
        print(json.dumps({"environment": result["environment"], "labeled_corpus": summary,
                          "mixed_pdf": result.get("mixed_pdf")}, indent=2))


if __name__ == "__main__":
    main()
