"""AI extraction, semantic search, API surface and failure-scenario tests."""
from io import BytesIO
import json
from urllib.error import HTTPError

from fastapi.testclient import TestClient
from openpyxl import Workbook
import pymupdf
import pytest

from doculens import embeddings
from doculens.api import create_app
from doculens.invoices import ai_extract, from_lines, page_groups
from doculens.parsers import ocr_command
from doculens.store import chunks, drop_test_schema, new_id
from doculens.worker import run_one
from scripts.dataset import UNUSUAL_HEADERS, degrade, layout, make_invoice, render, sheet_rows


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


def drain(store):
    for _ in range(300):
        if not run_one(store):
            return
    pytest.fail("Queue did not drain")


def upload(client, name, content):
    response = client.post("/api/documents", files={"files": (name, content)})
    assert response.status_code == 202, response.text
    return response.json()["items"][0]


def pdf_bytes(lines):
    with pymupdf.open() as document:
        page = document.new_page(width=612, height=max(420, 100 + 24 * len(lines)))
        for index, line in enumerate(lines):
            page.insert_text((48, 60 + index * 24), line, fontsize=14)
        return document.tobytes()


def invoice_fixture(number="INV-1", theme="office", currency="USD", seed=7):
    import random
    return make_invoice(random.Random(seed), number, theme, currency=currency)


class FakeProvider:
    """OpenAI-compatible endpoint double: answers by prompt type and records requests."""

    def __init__(self, invoice_reply=None, header_reply=None, failures=()):
        self.invoice_reply = invoice_reply or {"fields": {}, "line_items": []}
        self.header_reply = header_reply
        self.failures = list(failures)
        self.requests = []

    def __call__(self, request, timeout):
        body = json.loads(request.data)
        self.requests.append(body)
        if self.failures:
            code = self.failures.pop(0)
            raise HTTPError(request.full_url, code, "error", {"Retry-After": "0"}, BytesIO(b"{}"))
        system = body["messages"][0]["content"]
        reply = self.header_reply if "spreadsheet column headings" in system else self.invoice_reply
        return BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode())


@pytest.fixture
def llm(monkeypatch):
    monkeypatch.setenv("DOCULENS_LLM_MODEL", "fixture-model")
    monkeypatch.setattr("doculens.invoices.time.sleep", lambda seconds: None)
    def install(provider):
        monkeypatch.setattr("doculens.invoices.urlopen", provider)
        return provider
    return install


# --- Rules on varied layouts -------------------------------------------------

@pytest.mark.parametrize("template,currency", [("labelled", "USD"), ("european", "EUR"), ("stacked", "USD"), ("receipt", "GBP")])
def test_rules_read_each_layout(template, currency):
    expected = invoice_fixture(currency=currency)
    text = "\n".join(layout(expected, template))
    groups = list(page_groups([{"unit": 1, "content": text}]))
    assert len(groups) == 1
    result = ai_extract(from_lines(groups[0]), groups[0])
    for field in ("number", "date", "supplier", "customer", "currency"):
        assert result[field] == expected[field], field
    for field in ("subtotal", "tax", "total"):
        assert float(result[field]) == float(expected[field]), field
    assert len(result["line_items"]) == len(expected["line_items"])
    assert set(result["confidence"].values()) == {"medium"}  # one extractor only


def test_stacked_labels_survive_ocr_blank_lines():
    lines = list(enumerate(["Invoice No.", "", "INV-77", "", "Bill To", "", "Cedar Studio", "Total Due", "", "12.50"], 1))
    result = from_lines(lines)
    assert (result["number"], result["customer"], result["total"]) == ("INV-77", "Cedar Studio", "12.50")


def test_unlabelled_heading_is_not_treated_as_a_value():
    result = from_lines(list(enumerate(["INVOICE", "Northwind Supply", "Total: 10.00"], 1)))
    assert result["number"] is None and result["supplier"] is None


# --- LLM extraction ----------------------------------------------------------

def test_llm_fills_fields_rules_miss_and_scores_confidence(llm):
    lines = [(1, "NORTHWIND SUPPLY LTD"), (1, "Invoice Number: INV-9"), (1, "Prepared for Cedar Studio"), (1, "Total: 55.00")]
    provider = llm(FakeProvider({"fields": {
        "number": {"value": "INV-9", "unit": 1, "quote": "Invoice Number: INV-9"},
        "supplier": {"value": "NORTHWIND SUPPLY LTD", "unit": 1, "quote": "NORTHWIND SUPPLY LTD"},
        "customer": {"value": "Cedar Studio", "unit": 1, "quote": "Prepared for Cedar Studio"},
        "tax": {"value": "5.00", "unit": 1, "quote": "Total: 55.00"},  # not in the quote: rejected
    }, "line_items": []}))
    result = ai_extract(from_lines(lines), lines)
    assert result["supplier"] == "NORTHWIND SUPPLY LTD" and result["customer"] == "Cedar Studio"
    assert result["tax"] is None
    assert result["confidence"] == {"number": "high", "supplier": "medium", "customer": "medium", "total": "medium"}
    assert result["evidence"]["supplier"]["extractor"] == "llm"
    assert result["extractor"] == "rules + LLM"
    assert provider.requests[0]["response_format"] == {"type": "json_object"}


def test_llm_disagreement_is_low_confidence_and_flagged(llm):
    lines = [(1, "Invoice Number: INV-9"), (1, "Reference INV-10")]
    llm(FakeProvider({"fields": {"number": {"value": "INV-10", "unit": 1, "quote": "Reference INV-10"}}, "line_items": []}))
    result = ai_extract(from_lines(lines), lines)
    assert result["number"] == "INV-9"
    assert result["confidence"]["number"] == "low"
    assert "AI and source rules disagree on number" in result["flags"]


def test_llm_retries_rate_limits_and_json_mode_refusal(llm):
    lines = [(1, "Invoice Number: INV-9")]
    provider = llm(FakeProvider({"fields": {"number": {"value": "INV-9", "unit": 1, "quote": "Invoice Number: INV-9"}},
                                 "line_items": []}, failures=[429, 503, 400]))
    result = ai_extract(from_lines(lines), lines)
    assert result["confidence"]["number"] == "high"
    assert len(provider.requests) == 4
    assert "response_format" in provider.requests[2] and "response_format" not in provider.requests[3]


def test_llm_outage_keeps_rule_values(llm):
    lines = [(1, "Invoice Number: INV-9"), (1, "Total: 10.00")]
    llm(FakeProvider(failures=[500, 500, 500, 500]))
    result = ai_extract(from_lines(lines), lines)
    assert result["number"] == "INV-9" and result["total"] == "10.00"
    assert "AI extraction unavailable or returned invalid JSON" in result["flags"]
    assert result["extractor"] == "rules"


def test_llm_maps_unfamiliar_spreadsheet_headers(workspace, llm):
    client, store = workspace
    expected = invoice_fixture("INV-501", "facility")
    book = Workbook()
    book.active.append(UNUSUAL_HEADERS)
    for row in sheet_rows(expected):
        book.active.append(row)
    stream = BytesIO()
    book.save(stream)
    fields = ["number", "date", "supplier", "customer", "subtotal", "tax", "total", "currency",
              "description", "quantity", "unit_price", "amount"]
    mapping = {str(index): field for index, field in enumerate(fields)}
    mapping.update({"99": "total", "2": "supplier", "3": "not_a_field"})  # invalid entries are ignored
    provider = llm(FakeProvider(header_reply={"columns": mapping}))
    document = upload(client, "erp.xlsx", stream.getvalue())["id"]
    drain(store)
    record = client.get(f"/api/documents/{document}/invoices").json()["items"][0]
    data = record["data"]
    assert data["number"] == "INV-501" and data["supplier"] == expected["supplier"]
    assert data["customer"] is None  # the model's invalid mapping for column 3 was discarded
    assert data["confidence"]["number"] == "medium"
    assert data["evidence"]["number"]["mapped_by"] == "llm"
    assert len(data["line_items"]) == len(expected["line_items"])
    assert any("spreadsheet column headings" in body["messages"][0]["content"] for body in provider.requests)


def test_spreadsheet_without_llm_does_not_guess_headers(workspace):
    client, store = workspace
    book = Workbook()
    book.active.append(UNUSUAL_HEADERS)
    book.active.append(sheet_rows(invoice_fixture())[0])
    stream = BytesIO()
    book.save(stream)
    document = upload(client, "erp.xlsx", stream.getvalue())["id"]
    drain(store)
    assert client.get(f"/api/documents/{document}/invoices").json()["total"] == 0
    assert client.get(f"/api/documents/{document}").json()["status"] == "needs_review"


# --- Semantic and hybrid search ---------------------------------------------

def test_chunks_split_long_text_on_lines():
    text = "\n".join(f"Line {index} " + "x" * 80 for index in range(40)) + "\n" + "y" * 2000
    parts = chunks(text)
    assert all(len(part) <= 900 for part in parts)
    assert "".join(parts).replace("\n", "").count("x") == 40 * 80


def model_available():
    try:
        import fastembed  # noqa: F401
        return True
    except ImportError:
        return False


@pytest.mark.skipif(not model_available(), reason="fastembed is not installed")
def test_semantic_search_uses_meaning_with_local_model(workspace, monkeypatch):
    monkeypatch.setenv("DOCULENS_EMBEDDINGS", "local")
    client, store = workspace
    freight = invoice_fixture("INV-801", "freight")
    office = invoice_fixture("INV-802", "office")
    ids = {}
    for record in (freight, office):
        ids[record["number"]] = upload(client, record["number"] + ".pdf", pdf_bytes(layout(record, "labelled")))["id"]
    drain(store)
    assert client.get("/api/settings").json()["pending_embeddings"] == 0
    assert client.get("/api/settings").json()["embeddings"]["model"] == embeddings.DEFAULT_LOCAL_MODEL
    def top(query, mode):
        items = client.get("/api/search", params={"q": query, "mode": mode}).json()["items"]
        return items[0]["document_id"] if items else None
    assert top("shipping and logistics costs", "semantic") == ids["INV-801"]
    assert top("stationery supplies", "semantic") == ids["INV-802"]
    assert top("stationery supplies", "keyword") is None  # no shared words
    assert top("stationery supplies", "hybrid") == ids["INV-802"]
    assert top("INV-801", "hybrid") == ids["INV-801"]
    assert client.get("/api/search", params={"q": "weather forecast tomorrow", "mode": "semantic"}).json()["items"] == []
    with store.session() as conn:
        assert conn.execute("SELECT count(DISTINCT embedding_model) FROM search_index").fetchone()[0] == 1


def test_stale_embeddings_are_rebuilt_in_the_background(workspace):
    client, store = workspace
    upload(client, "a.pdf", pdf_bytes(layout(invoice_fixture(), "labelled")))
    drain(store)
    with store.session() as conn:
        conn.execute("UPDATE search_index SET embedding_model='retired-model'")
    assert client.get("/api/settings").json()["pending_embeddings"] > 0
    assert client.get("/api/search", params={"q": "paper", "mode": "semantic"}).json()["items"] == []
    drain(store)
    assert client.get("/api/settings").json()["pending_embeddings"] == 0
    assert client.get("/api/search", params={"q": "Brightdesk Office Co", "mode": "semantic"}).json()["items"]


def test_search_modes_and_degraded_hybrid(workspace, monkeypatch):
    client, store = workspace
    upload(client, "a.pdf", pdf_bytes(layout(invoice_fixture("INV-5"), "labelled")))
    drain(store)
    assert client.get("/api/search", params={"q": "INV-5", "mode": "fuzzy"}).status_code == 422
    assert client.get("/api/search", params={"q": ""}).status_code == 422
    assert client.get("/api/search", params={"q": "INV-5"}).json()["mode"] == "hybrid"
    monkeypatch.setenv("DOCULENS_EMBEDDINGS", "api")
    monkeypatch.delenv("DOCULENS_EMBEDDING_MODEL", raising=False)
    assert client.get("/api/search", params={"q": "INV-5", "mode": "semantic"}).status_code == 503
    degraded = client.get("/api/search", params={"q": "INV-5", "mode": "hybrid"}).json()
    assert degraded["degraded"] is True and degraded["items"]


# --- API surface ------------------------------------------------------------

def test_document_listing_filters_and_not_found(workspace):
    client, store = workspace
    first = upload(client, "one.pdf", pdf_bytes(layout(invoice_fixture("INV-1"), "labelled")))["id"]
    upload(client, "two.csv", b"Invoice Number,Supplier,Total\nINV-2,Northwind,10\n")
    drain(store)
    assert client.get("/api/documents").json()["total"] == 2
    assert [d["name"] for d in client.get("/api/documents", params={"kind": "csv"}).json()["items"]] == ["two.csv"]
    assert client.get("/api/documents", params={"q": "ONE"}).json()["items"][0]["id"] == first
    assert client.get("/api/documents", params={"status": "bogus"}).status_code == 422
    assert client.get("/api/documents", params={"limit": 0}).status_code == 422
    overview = client.get("/api/overview").json()
    assert sum(overview["counts"].values()) == 2 and len(overview["activity"]) == 7
    detail = client.get(f"/api/documents/{first}").json()
    assert detail["events"][0]["stage"] == "done" and "sha256" not in detail
    for path in ("/api/documents/missing", "/api/documents/missing/invoices", "/api/invoices/missing",
                 f"/api/documents/{first}/sources/99", "/api/comparisons/missing"):
        assert client.get(path).status_code == 404, path
    assert client.post("/api/documents/missing/retry").status_code == 404
    assert client.patch("/api/invoices/missing", json={"version": 1, "values": {"total": "1"}, "reason": "x"}).status_code == 404


def test_correction_validation(workspace):
    client, store = workspace
    document = upload(client, "one.pdf", pdf_bytes(layout(invoice_fixture("INV-1"), "labelled")))["id"]
    drain(store)
    record = client.get(f"/api/documents/{document}/invoices").json()["items"][0]
    url = "/api/invoices/" + record["id"]
    assert client.patch(url, json={"version": 1, "values": {"total": "abc"}, "reason": "x"}).status_code == 422
    assert client.patch(url, json={"version": 1, "values": {"secret": "1"}, "reason": "x"}).status_code == 422
    assert client.patch(url, json={"version": 1, "values": {"total": "1"}, "reason": ""}).status_code == 422
    saved = client.patch(url, json={"version": 1, "values": {"customer": "Zenith Partners"}, "reason": "Typo"}).json()
    assert saved["data"]["confidence"]["customer"] == "manual"
    assert client.get("/api/search", params={"q": "Zenith", "mode": "keyword"}).json()["items"][0]["invoice_id"] == record["id"]


def test_health_ignores_internal_host_but_api_does_not(tmp_path):
    with TestClient(create_app(tmp_path / "secure", token="secret"), base_url="http://10.0.0.7:10000") as client:
        health = client.get("/api/health")
        assert health.status_code == 200 and health.json()["database"] == "postgresql"
        assert client.get("/api/settings", headers={"Authorization": "Bearer secret"}).status_code == 400


# --- Failure scenarios ------------------------------------------------------

def test_rejects_bad_uploads(workspace):
    client, _ = workspace
    cases = {"empty.pdf": b"", "notes.docx": b"PK\x03\x04data", "fake.png": b"GIF89a", "binary.csv": b"a,b\x00c"}
    for name, content in cases.items():
        item = upload(client, name, content)
        assert item["status"] == "rejected", name
    too_many = [("files", (f"{index}.csv", b"a,b\n")) for index in range(51)]
    assert client.post("/api/documents", files=too_many).status_code == 422


def test_unreadable_documents_fail_cleanly_and_can_be_retried(workspace, tmp_path):
    client, store = workspace
    with pymupdf.open() as document:
        document.new_page().insert_text((50, 50), "Invoice Number: INV-1")
        locked = document.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    png = BytesIO()
    render(["Invoice Number: INV-1"]).save(png, format="PNG")
    ids = [upload(client, "locked.pdf", locked)["id"], upload(client, "cut.png", png.getvalue()[:300])["id"]]
    drain(store)
    locked_doc, cut_doc = (client.get(f"/api/documents/{doc}").json() for doc in ids)
    assert locked_doc["status"] == "failed" and locked_doc["error"] == "Password-protected PDF"
    assert cut_doc["status"] == "failed"
    assert client.post(f"/api/documents/{ids[0]}/retry").json()["status"] == "queued"
    drain(store)
    assert client.get(f"/api/documents/{ids[0]}").json()["status"] == "failed"
    stages = [event["detail"] for event in client.get(f"/api/documents/{ids[0]}").json()["events"]]
    assert "Retry requested" in stages


@pytest.mark.skipif(not ocr_command(), reason="Tesseract not installed")
@pytest.mark.parametrize("quality", ["noisy", "skewed", "low-res"])
def test_ocr_reads_degraded_scans(workspace, quality):
    import random
    client, store = workspace
    expected = invoice_fixture("INV-640")
    image = degrade(render(layout(expected, "labelled")), quality, random.Random(3))
    stream = BytesIO()
    image.save(stream, format="PNG")
    document = upload(client, f"{quality}.png", stream.getvalue())["id"]
    drain(store)
    data = client.get(f"/api/documents/{document}/invoices").json()["items"][0]["data"]
    assert data["number"] == "INV-640"
    assert float(data["total"]) == float(expected["total"])


# --- Real-world layouts -----------------------------------------------------

TWO_COLUMN = [
    "                                          Invoice",
    "                                                     Invoice Number         INV-3337",
    "From:",
    "Acme Web Studio                                      Order Number          12345",
    "Suite 5A-1204                                        Invoice Date            January 25, 2016",
    "123 Somewhere Street                                 Due Date               January 31, 2016",
    "To:",
    "Test Business",
    "                                                     Sub Total                  $85.00",
    "                                                     Tax                    $8.50",
    "                                                     Total                  $93.50",
]


def test_side_by_side_columns_are_read_separately():
    lines = list(enumerate(TWO_COLUMN, 1))
    groups = list(page_groups([{"unit": 1, "content": "\n".join(TWO_COLUMN)}]))
    assert len(groups) == 1
    result = from_lines(lines)
    assert result["number"] == "INV-3337"
    assert result["supplier"] == "Acme Web Studio"  # not "... Order Number 12345"
    assert result["customer"] == "Test Business"
    assert result["date"] == "2016-01-25"  # the due date is not the invoice date
    assert (result["subtotal"], result["tax"], result["total"]) == ("85.00", "8.50", "93.50")
    assert result["currency"] is None  # "$" alone does not identify the currency


def test_label_is_never_taken_as_a_value():
    lines = list(enumerate(["Bill to Address:", "Invoice Date:      August 3 , 2014", "Customer: Supplier"], 1))
    result = from_lines(lines)
    assert result["customer"] is None
    assert result["date"] == "2014-08-03"


def test_customer_after_glued_amount_and_attn_label():
    # Text as PyMuPDF reads the AWS sample invoice: the amount runs into the ATTN label.
    lines = list(enumerate(["Bill to Address:", "        TOTAL AMOUNT DUE ON August 3 , 2014",
                            "$4.11ATTN: iViveLabs Limited", "93B Sai Yu Chung"], 1))
    assert from_lines(lines)["customer"] == "iViveLabs Limited"


ODOO_STYLE = [
    "Invoice INV/2023/03/0008",
    "Invoice Date:                    Due Date:                            Reference:",
    "03/20/2023                        04/04/2023                     CUSTREF123",
    " Description                                 Quantity       Unit Price     Disc.% Taxes          Amount",
    "[17589684] Beeswax XL                         1.00 kg          42.00       0.00 15.00%          $ 42.00",
    "                                                                     Subtotal $ 42.00",
    "[LUX_TRF] Luxury Truffles                      15.00 g          10.00       0.00                $ 150.00",
    "                                                                     Subtotal $ 150.00",
    "                                                  Subtotal                              $ 192.00",
    "                                           Tax 15% on $ 42.00                     $ 6.30",
    "                                                  Total                                $ 198.30",
]


def test_column_tables_section_subtotals_and_label_rows():
    groups = list(page_groups([{"unit": 1, "content": "\n".join(ODOO_STYLE)}]))  # the worker's path
    assert len(groups) == 1 and groups[0] == [(1, line) for line in ODOO_STYLE]  # whole lines, not column pieces
    result = from_lines(groups[0])
    assert result["date"] == "2023-03-20"  # label row above a value row
    assert (result["subtotal"], result["tax"], result["total"]) == ("192.00", "6.30", "198.30")
    assert result["flags"] == []
    items = [(i["description"], i["quantity"], i["unit_price"], i["amount"]) for i in result["line_items"]]
    assert items == [("[17589684] Beeswax XL", "1.00", "42.00", "42.00"),
                     ("[LUX_TRF] Luxury Truffles", "15.00", "10.00", "150.00")]


def test_table_summary_rows_and_inline_notes_are_not_items():
    lines = ["Product   Title   Qty   Price   Tax(%)   Tax   Total",
             "Memory cards   SanDisk 16 GB   1   278.61   14.50%   40.39   319.00",
             "Tax: 0.2%",
             "Service B   Cleaning   5   1.50   0%   0.00   7.50",
             "Total   2   280.11   40.39   326.50"]
    items = from_lines(list(enumerate(lines, 1)))["line_items"]
    assert [(i["description"], i["amount"]) for i in items] == [("Memory cards", "319.00"), ("Service B", "7.50")]


def test_supplier_name_matching_the_documents_website():
    lines = [(1, "                    Global Wholesaler"), (1, "Azure Interior"), (1, "4557 De Silva St"),
             (1, "Invoice INV/7"), (1, "Total: 5.00"), (1, "(870)-931-0505 sales@example.com http://www.azure-interior.com")]
    assert from_lines(lines)["supplier"] == "Azure Interior"  # not the tagline above it
    # A free mail domain says nothing about who issued the invoice.
    assert from_lines([(1, "Gmail Services"), (1, "Total: 5.00"), (1, "contact: shop@gmail.com")])["supplier"] is None


def test_ambiguous_summary_columns_are_left_alone():
    # HT, TVA and TTC side by side: the rules must not guess which one is the total.
    result = from_lines([(1, "Total facture        24.99          5.00            29.99"), (1, "Total EUR      ")])
    assert result["total"] is None
    assert from_lines([(1, "Total EUR                         34,73")])["total"] == "34.73"


def test_llm_text_value_may_follow_a_digit_in_the_quote(llm):
    lines = [(1, "$4.11ATTN: iViveLabs Limited"), (1, "Total: 4.11")]
    llm(FakeProvider({"fields": {
        "customer": {"value": "iViveLabs Limited", "unit": 1, "quote": "$4.11ATTN: iViveLabs Limited"},
    }, "line_items": []}))
    result = ai_extract(from_lines([(1, "Total: 4.11")]), lines)
    assert result["customer"] == "iViveLabs Limited"


def test_columns_do_not_break_line_item_tables():
    lines = list(enumerate(["Description   Quantity   Unit Price   Amount", "Window cleaning   2   75.00   150.00"], 1))
    item = from_lines(lines)["line_items"][0]
    assert (item["description"], item["quantity"], item["amount"]) == ("Window cleaning", "2", "150.00")


def test_reprocess_applies_current_rules_and_keeps_corrections(workspace):
    client, store = workspace
    expected = invoice_fixture("INV-900")
    pdf = upload(client, "a.pdf", pdf_bytes(layout(expected, "labelled")))["id"]
    book = Workbook()
    book.active.append(["Invoice Number", "Supplier", "Total"])
    book.active.append(["INV-901", "Northwind", 10])
    stream = BytesIO()
    book.save(stream)
    sheet = upload(client, "b.xlsx", stream.getvalue())["id"]
    drain(store)
    record = client.get(f"/api/documents/{pdf}/invoices").json()["items"][0]
    # Simulate a record produced by older rules, then a reviewer's correction.
    with store.session(write=True) as conn:
        data = json.loads(conn.execute("SELECT data FROM invoices WHERE id=%s", (record["id"],)).fetchone()[0])
        data["date"], data["customer"] = None, "Address:"
        conn.execute("UPDATE invoices SET data=%s WHERE id=%s", (json.dumps(data), record["id"]))
    corrected = client.patch("/api/invoices/" + record["id"], json={
        "version": record["version"], "values": {"total": "1.00"}, "reason": "Checked"}).json()
    assert client.post(f"/api/documents/{pdf}/retry").json()["status"] == "queued"
    assert client.post(f"/api/documents/{pdf}/retry").status_code == 409  # already queued
    assert client.post(f"/api/documents/{sheet}/retry").json()["status"] == "queued"
    drain(store)
    refreshed = client.get("/api/invoices/" + record["id"]).json()
    assert refreshed["data"]["date"] == expected["date"] and refreshed["data"]["customer"] == expected["customer"]
    assert refreshed["data"]["total"] == "1.00" and refreshed["version"] > corrected["version"]
    assert client.get(f"/api/documents/{sheet}/invoices").json()["items"][0]["data"]["number"] == "INV-901"
    events = [event["detail"] for event in client.get(f"/api/documents/{pdf}").json()["events"]]
    assert "Reprocessing requested" in events
