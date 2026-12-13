from io import BytesIO
import json
import time

from fastapi.testclient import TestClient
import pytest

from doculens.api import create_app
from doculens.invoices import ai_extract, clean, from_lines, money, validate
from doculens.parsers import ocr_command
from doculens.store import drop_test_schema, new_id
from doculens.worker import claim, run_one, save_sources
from scripts.fixtures import footer_lines, invoice_text, render_lines, small_fixtures
import pymupdf


@pytest.fixture(autouse=True)
def database_schema(monkeypatch):
    schema = "doculens_test_" + new_id()
    monkeypatch.setenv("DOCULENS_DB_SCHEMA", schema)
    yield
    drop_test_schema(schema)


@pytest.fixture
def workspace(tmp_path):
    app = create_app(tmp_path / "data", token="")
    with TestClient(app) as client:
        yield client, app.state.store


@pytest.fixture
def samples(tmp_path):
    directory = tmp_path / "samples"
    labels = small_fixtures(directory)
    return directory, labels


def upload(client, directory, *names):
    response = client.post("/api/documents", files=[
        ("files", (name, (directory / name).read_bytes())) for name in names
    ])
    assert response.status_code == 202, response.text
    return response.json()["items"]


def drain(store):
    for _ in range(100):
        if not run_one(store):
            return
    pytest.fail("Queue did not drain")


def first_invoice(client, doc_id):
    response = client.get(f"/api/documents/{doc_id}/invoices")
    assert response.status_code == 200
    return response.json()["items"][0]


def test_upload_pipeline_and_failures(workspace, samples):
    client, store = workspace
    directory, _ = samples
    items = upload(client, directory, "invoice_1042.pdf", "damaged.pdf", "supplier_records.xlsx", "legacy_invoices.xls", "invoices.csv")
    drain(store)
    ids = {item["name"]: item["id"] for item in items}
    damaged = client.get("/api/documents/" + ids["damaged.pdf"]).json()
    assert damaged["status"] == "failed"
    retry = client.post("/api/documents/" + damaged["id"] + "/retry")
    assert retry.status_code == 202
    drain(store)
    assert client.get("/api/documents/" + damaged["id"]).json()["status"] == "failed"
    invoice = first_invoice(client, ids["invoice_1042.pdf"])
    assert invoice["data"]["number"] == "DL-1042"
    assert invoice["data"]["line_items"][0]["unit_price"] == "50.00"
    assert {"total_mismatch", "duplicate"} <= {issue["code"] for issue in invoice["issues"]}
    workbook = client.get("/api/documents/" + ids["supplier_records.xlsx"] + "/invoices").json()
    assert workbook["total"] == 2
    reference = workbook["items"][0]["data"]["evidence"]["number"]
    assert reference["cell"] == "A2"
    assert client.get(f"/api/documents/{ids['supplier_records.xlsx']}/sources/{reference['unit']}").json()["label"] == "November · row 2"
    assert first_invoice(client, ids["legacy_invoices.xls"])["data"]["number"] == "DL-1049"
    assert first_invoice(client, ids["invoices.csv"])["data"]["total"] == "110"
    assert upload(client, directory, "invoice_1042.pdf")[0]["status"] == "duplicate"
    rejected = client.post("/api/documents", files={"files": ("renamed.pdf", b"not a pdf")}).json()
    assert rejected["items"][0]["status"] == "rejected"
    assert client.get(f"/api/documents/{ids['invoice_1042.pdf']}/sources/1/preview").headers["content-type"] == "image/png"


@pytest.mark.skipif(not ocr_command(), reason="Tesseract not installed")
def test_ocr_png_jpg_and_tiff_frames(workspace, samples):
    client, store = workspace
    directory, _ = samples
    results = upload(client, directory, "receipt_1044.png", "receipt_1045.jpg", "scanned_invoices.tiff")
    drain(store)
    for item, expected in zip(results, ["DL-1044", "DL-1045", "DL-1046"]):
        assert first_invoice(client, item["id"])["data"]["number"] == expected
        assert client.get(f"/api/documents/{item['id']}/sources/1").json()["method"] == "ocr"
    tiff = client.get(f"/api/documents/{results[-1]['id']}/invoices").json()
    assert tiff["total"] == 2
    assert tiff["items"][1]["data"]["number"] == "DL-1047"


def test_comparisons_corrections_and_search(workspace, samples):
    client, store = workspace
    directory, _ = samples
    left, pdf_copy, excel = [item["id"] for item in upload(
        client, directory, "invoice_1042.pdf", "supplier_copy_1042.pdf", "supplier_records.xlsx",
    )]
    drain(store)
    compare_ids = [client.post("/api/comparisons", json={"left": [left], "right": [other]}).json()["id"] for other in (pdf_copy, excel)]
    assert all(client.get(f"/api/comparisons/{key}").json()["counts"]["mismatch"] == 1 for key in compare_ids)
    invoice = first_invoice(client, left)
    url = "/api/invoices/" + invoice["id"]
    body = {"version": invoice["version"], "values": {"total": "110.00"}, "reason": "Checked against vendor copy"}
    updated = client.patch(url, json=body)
    assert updated.status_code == 200, updated.text
    assert all(client.get(f"/api/comparisons/{key}").json()["counts"]["matched"] == 1 for key in compare_ids)
    assert client.patch(url, json=body).status_code == 409
    assert client.get(url).json()["history"][0]["before_data"]["total"] == "140.00"
    assert client.get("/api/search", params={"q": "DL-1042", "mode": "keyword"}).json()["items"]
    semantic = client.get("/api/search", params={"q": "logistics", "mode": "semantic"}).json()["items"]
    assert any(item["document_id"] == left for item in semantic)
    assert client.get("/api/search", params={"q": "logistics", "mode": "keyword"}).json()["items"] == []
    with store.session() as conn:
        assert conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()
        assert conn.execute("SELECT vector_dims(embedding) FROM search_index LIMIT 1").fetchone()[0] == 384
        assert "USING hnsw" in conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema() AND indexname='search_vectors'",
        ).fetchone()[0]


def test_worker_lease_reuses_saved_page(workspace, samples):
    client, store = workspace
    directory, _ = samples
    document = upload(client, directory, "supplier_copy_1042.pdf")[0]["id"]
    assert run_one(store)
    job = claim(store)
    assert job["stage"] == "pages"
    text = "\n".join(invoice_text("DL-1042"))
    save_sources(store, job, [(1, "Page 1", "checkpoint-test", text, None, None)])
    with store.session(write=True) as conn:
        conn.execute("UPDATE jobs SET lease_until=%s WHERE id=%s", (time.time() - 1, job["id"]))
    drain(store)
    assert client.get(f"/api/documents/{document}/sources/1").json()["method"] == "checkpoint-test"
    assert client.get(f"/api/documents/{document}/invoices").json()["total"] == 1


def test_partial_document_retries_only_unreadable_pages(workspace, tmp_path, monkeypatch):
    from doculens import parsers

    client, store = workspace
    path = tmp_path / "two_pages.pdf"
    with pymupdf.open() as source:
        render_lines(source.new_page(), invoice_text("DL-5067", footer=False))
        render_lines(source.new_page(), footer_lines())
        source.save(path)
    document = upload(client, tmp_path, path.name)[0]["id"]
    read_page = parsers.read_page
    calls = []
    def count_read(source, kind, unit):
        calls.append(unit)
        if unit == 2 and calls.count(2) == 1:
            raise ValueError("No readable text after OCR")
        return read_page(source, kind, unit)
    monkeypatch.setattr(parsers, "read_page", count_read)
    drain(store)
    row = client.get(f"/api/documents/{document}").json()
    assert row["status"] == "partial"
    assert row["failed_units"] == 1
    assert first_invoice(client, document)["data"]["total"] is None
    assert client.post(f"/api/documents/{document}/retry").status_code == 202
    drain(store)
    result = first_invoice(client, document)
    assert result["data"]["total"] == "110.00"
    assert result["source_units"] == [1, 2]
    assert calls == [1, 2, 2]


def test_financial_validation_and_unknown_values():
    result = from_lines(list(enumerate(invoice_text("DL-8800", total=130), 1)))
    assert result["total"] == "130.00"
    assert "total_mismatch" in {issue["code"] for issue in validate(result)}
    assert clean("date", "01/02/2026") is None
    assert money("EUR 1.250,99") == "1250.99"
    assert money("12%") is None


def test_llm_only_accepts_source_supported_values(monkeypatch):
    lines = [(1, "Account displayed: Cedar Studio"), (1, "Invoice Number: DL-0012"), (2, "A description")]
    monkeypatch.setenv("DOCULENS_LLM_MODEL", "fixture-model")
    def mock_provider(request, timeout):
        sent = json.loads(request.data)
        assert sent["response_format"]["type"] == "json_object"
        reply = {"fields": {
            "customer": {"value": "Cedar Studio", "unit": 1, "quote": "Account displayed: Cedar Studio"},
            "total": {"value": "600", "unit": 1, "quote": "Total: 600"},
            "supplier": {"value": "Invented", "unit": 1, "quote": "Account displayed: Cedar Studio"},
        }, "line_items": []}
        return BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode())
    monkeypatch.setattr("doculens.invoices.urlopen", mock_provider)
    result = ai_extract(from_lines(lines), lines)
    assert result["customer"] == "Cedar Studio"
    assert result["total"] is None
    assert result["supplier"] is None


def test_auth_and_cross_origin_boundary(tmp_path):
    with TestClient(create_app(tmp_path / "secure", token="test-token")) as client:
        assert client.get("/api/settings").status_code == 401
        headers = {"Authorization": "Bearer test-token"}
        assert client.get("/api/settings", headers=headers).status_code == 200
        assert client.post("/api/documents", headers=headers | {"Origin": "https://example.org"},
                           files={"files": ("x.csv", b"a,b")}).status_code == 403


def test_vercel_origin_and_preflight(tmp_path, monkeypatch):
    origin = "https://doculens.example"
    monkeypatch.setenv("DOCULENS_ALLOWED_ORIGINS", origin)
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "api.example")
    with TestClient(create_app(tmp_path / "cors", token="test-token"), base_url="https://api.example") as client:
        preflight = client.options("/api/documents", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        })
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == origin
        response = client.post("/api/documents", headers={"Origin": origin, "Authorization": "Bearer test-token"},
                               files={"files": ("invoice.csv", b"Invoice Number,Supplier\nDL-8,Northwind\n")})
        assert response.status_code == 202
        assert response.json()["items"][0]["status"] == "queued"
        assert response.headers["access-control-allow-origin"] == origin
        denied = client.post("/api/documents", headers={"Origin": "https://other.example", "Authorization": "Bearer test-token"},
                             files={"files": ("invoice.csv", b"Invoice Number,Supplier\nDL-8,Northwind\n")})
        assert denied.status_code == 403
        assert "access-control-allow-origin" not in denied.headers


def test_object_storage_survives_lost_local_cache(tmp_path, samples, monkeypatch):
    import boto3
    from moto import mock_aws

    directory, _ = samples
    monkeypatch.setenv("DOCULENS_S3_BUCKET", "doculens-test-originals")
    monkeypatch.setenv("DOCULENS_S3_REGION", "us-east-1")
    monkeypatch.setenv("DOCULENS_S3_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("DOCULENS_S3_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("DOCULENS_S3_ENDPOINT_URL", raising=False)
    monkeypatch.setenv("DOCULENS_REQUIRE_OBJECT_STORAGE", "1")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="doculens-test-originals")
        app = create_app(tmp_path / "cloud", token="")
        with TestClient(app) as client:
            store = app.state.store
            document_id = upload(client, directory, "invoice_1042.pdf")[0]["id"]
            reference = f"doculens/{store.schema}/{document_id}.pdf"
            assert s3.head_object(Bucket=store.originals.bucket, Key=reference)["ContentLength"] > 0
            cache = store.file(document_id, "pdf")
            cache.unlink()
            drain(store)
            assert first_invoice(client, document_id)["data"]["number"] == "DL-1042"
            cache.unlink()
            preview = client.get(f"/api/documents/{document_id}/sources/1/preview")
            assert preview.headers["content-type"] == "image/png"
            assert upload(client, directory, "invoice_1042.pdf")[0]["status"] == "duplicate"
            assert s3.list_objects_v2(Bucket=store.originals.bucket)["KeyCount"] == 1
