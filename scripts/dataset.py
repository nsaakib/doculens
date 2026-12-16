"""Labeled evaluation corpus with varied layouts, formats and scan quality.

The corpus is synthetic but deliberately heterogeneous: four text layouts
(labelled, European "bill" style, stacked label-above-value, and till receipt),
digital and scanned PDFs, clean and degraded images, multi-frame TIFF,
spreadsheets with standard and non-standard headers, a semicolon CSV with
decimal commas, a multi-invoice PDF, and three files that must fail.

Every invoice's ground truth is what is printed on the document. An invoice
whose printed total is wrong keeps that printed total as its label, so
extraction accuracy is measured separately from arithmetic validation.
"""
import argparse
import csv
from decimal import Decimal, ROUND_HALF_UP
import io
import json
from pathlib import Path
import random

from PIL import Image, ImageFilter
import pymupdf
from openpyxl import Workbook
import xlwt


THEMES = {
    "freight": ("Harbor Freight Lines", [("Freight forwarding", 180), ("Pallet delivery", 85), ("Express courier parcel", 24)]),
    "office": ("Brightdesk Office Co", [("Printer paper A4 box", 31), ("Ballpoint pens pack", 6.5), ("Desk organiser tray", 18)]),
    "it": ("Kestrel IT Services", [("Laptop repair", 140), ("Network maintenance visit", 95), ("Antivirus licence renewal", 42)]),
    "catering": ("Greenleaf Catering", [("Lunch buffet for 20", 320), ("Coffee and pastries", 55), ("Bottled water crate", 14)]),
    "facility": ("Atlas Facility Care", [("Window cleaning", 150), ("HVAC filter replacement", 26), ("Floor polishing", 210)]),
}
CUSTOMERS = ["Cedar Studio", "Riverside Clinic", "Orbit Analytics Ltd", "Maple Grove School", "Summit Legal LLP"]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
CENT = Decimal("0.01")


def q(value):
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def make_invoice(rng, number, theme, currency="USD", wrong_total=False, items=None):
    supplier, catalogue = THEMES[theme]
    chosen = items or rng.sample(catalogue, rng.randint(1, 3))
    lines = []
    for description, price in chosen:
        quantity = rng.randint(1, 6)
        lines.append({"description": description, "quantity": str(quantity), "unit_price": str(q(price)),
                      "amount": str(q(price) * quantity)})
    subtotal = sum(Decimal(item["amount"]) for item in lines)
    tax = q(subtotal * Decimal(rng.choice(["0.05", "0.1", "0.2"])))
    total = subtotal + tax + (Decimal("10.00") if wrong_total else 0)
    month, day = rng.randint(1, 12), rng.randint(1, 28)
    return {"number": number, "date": f"2026-{month:02d}-{day:02d}", "supplier": supplier,
            "customer": rng.choice(CUSTOMERS), "subtotal": str(subtotal), "tax": str(tax), "total": str(total),
            "currency": currency, "line_items": lines, "theme": theme}


def eu(value):
    """1234.5 -> 1.234,50"""
    whole, frac = f"{Decimal(value):,.2f}".split(".")
    return whole.replace(",", ".") + "," + frac


def us(value):
    return f"{Decimal(value):,.2f}"


def date_text(iso, style):
    year, month, day = iso.split("-")
    name = MONTHS[int(month) - 1]
    return {"iso": iso, "dmy": f"{int(day)} {name} {year}", "mdy": f"{name} {int(day)}, {year}",
            "dotted": f"{day}.{month}.{year}"}[style]


def layout(invoice, template):
    i = invoice
    items = i["line_items"]
    if template == "labelled":
        return [f"Invoice Number: {i['number']}", f"Invoice Date: {i['date']}", f"Supplier: {i['supplier']}",
                f"Customer: {i['customer']}", f"Currency: {i['currency']}",
                "Description   Quantity   Unit Price   Amount",
                *(f"{x['description']}   {x['quantity']}   {us(x['unit_price'])}   {us(x['amount'])}" for x in items),
                f"Subtotal: {us(i['subtotal'])}", f"Tax: {us(i['tax'])}", f"Total: {us(i['total'])}"]
    if template == "european":
        c = i["currency"]
        return ["TAX INVOICE", f"Bill No. {i['number']}", f"Dated: {date_text(i['date'], 'dmy')}",
                f"Vendor: {i['supplier']}", f"Bill To: {i['customer']}",
                "Item   Qty   Rate   Line Total",
                *(f"{x['description']}   {x['quantity']}   {eu(x['unit_price'])}   {eu(x['amount'])}" for x in items),
                f"Net Amount: {c} {eu(i['subtotal'])}",
                f"VAT ({round(Decimal(i['tax']) * 100 / Decimal(i['subtotal']))}%): {c} {eu(i['tax'])}",
                f"Amount Due: {c} {eu(i['total'])}"]
    if template == "stacked":
        return ["INVOICE", "Invoice No.", i["number"], "Date of Issue", date_text(i["date"], "mdy"),
                "From", i["supplier"], "Bill To", i["customer"], "Currency", i["currency"],
                "Description   Quantity   Unit Price   Amount",
                *(f"{x['description']}   {x['quantity']}   {us(x['unit_price'])}   {us(x['amount'])}" for x in items),
                "Subtotal", us(i["subtotal"]), "Tax", us(i["tax"]), "Total Due", us(i["total"])]
    if template == "receipt":
        return [i["supplier"].upper(), "RECEIPT", f"Receipt #: {i['number']}", f"Merchant: {i['supplier']}",
                f"Customer: {i['customer']}", f"Date: {date_text(i['date'], 'mdy')}",
                "Product   Units   Price   Amount",
                *(f"{x['description']}   {x['quantity']}   £{us(x['unit_price'])}   £{us(x['amount'])}" for x in items),
                f"Sub-total: £{us(i['subtotal'])}", f"Tax: £{us(i['tax'])}", f"Grand Total: £{us(i['total'])}"]
    raise ValueError(template)


def write_lines(page, lines, top=60, step=24, size=14):
    for index, line in enumerate(lines):
        page.insert_text((48, top + index * step), line, fontsize=size)


def page_height(lines):
    return max(420, 100 + 24 * len(lines))


def digital_pdf(path, pages):
    with pymupdf.open() as document:
        for lines in pages:
            write_lines(document.new_page(width=612, height=page_height(lines)), lines)
        document.save(path)


def render(lines, scale=1.8):
    with pymupdf.open() as temporary:
        page = temporary.new_page(width=612, height=page_height(lines))
        write_lines(page, lines)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)
        return Image.frombytes("L", (pix.width, pix.height), pix.samples)


def degrade(image, quality, rng):
    if quality == "noisy":
        noise = Image.effect_noise(image.size, 28)
        image = Image.blend(image, noise, 0.18).filter(ImageFilter.GaussianBlur(0.8))
    elif quality == "skewed":
        image = image.rotate(rng.choice([-2.0, 2.0]), expand=True, fillcolor=255, resample=Image.Resampling.BICUBIC)
    elif quality == "low-res":
        image = image.resize((image.width // 2, image.height // 2), Image.Resampling.BILINEAR)
    return image


def scanned_pdf(path, images):
    with pymupdf.open() as document:
        for image in images:
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            page = document.new_page(width=612, height=612 * image.height / image.width)
            page.insert_image(page.rect, stream=buffer.getvalue())
        document.save(path)


STANDARD_HEADERS = ["Invoice Number", "Invoice Date", "Supplier", "Customer", "Subtotal", "Tax", "Total",
                    "Currency", "Description", "Quantity", "Unit Price", "Line Amount"]
UNUSUAL_HEADERS = ["Doc Ref", "Issued", "Seller", "Buyer", "Pre-tax", "Levy", "Gross", "Ccy",
                   "Particulars", "Count", "Each", "Ext"]


def sheet_rows(invoice, numeric=True, decimal_comma=False):
    rows = []
    for item in invoice["line_items"]:
        values = [invoice["subtotal"], invoice["tax"], invoice["total"], item["quantity"], item["unit_price"], item["amount"]]
        if numeric:
            values = [float(value) for value in values]
        elif decimal_comma:
            values = [value.replace(".", ",") for value in values]
        sub, tax, total, qty, price, amount = values
        date = invoice["date"] if not decimal_comma else date_text(invoice["date"], "dotted")
        rows.append([invoice["number"], date, invoice["supplier"], invoice["customer"], sub, tax, total,
                     invoice["currency"], item["description"], qty, price, amount])
    return rows


def build(directory, seed=20261215):
    rng = random.Random(seed)
    directory.mkdir(parents=True, exist_ok=True)
    themes = list(THEMES)
    counter = iter(range(3001, 4000))
    documents = []

    def invoice(theme=None, **options):
        return make_invoice(rng, f"INV-{next(counter)}", theme or rng.choice(themes), **options)

    def add(name, fmt, template, quality, invoices, expect_failure=False):
        documents.append({"file": name, "format": fmt, "template": template, "quality": quality,
                          "expect_failure": expect_failure, "invoices": invoices})

    # Digital PDFs: every layout, twice, across all themes.
    for index, template in enumerate(["labelled", "labelled", "european", "european", "stacked", "stacked", "receipt", "receipt"]):
        theme = themes[index % len(themes)]
        currency = "EUR" if template == "european" else "GBP" if template == "receipt" else "USD"
        record = invoice(theme, currency=currency, wrong_total=(index == 1))
        name = f"digital_{template}_{index}.pdf"
        digital_pdf(directory / name, [layout(record, template)])
        add(name, "pdf", template, "digital", [record])

    # Scanned PDFs and images at several quality levels.
    scans = [("scan_labelled_clean.pdf", "labelled", "clean"), ("scan_receipt_noisy.pdf", "receipt", "noisy"),
             ("photo_labelled_clean.png", "labelled", "clean"), ("photo_receipt_noisy.png", "receipt", "noisy"),
             ("photo_european_lowres.jpg", "european", "low-res"), ("photo_labelled_skewed.jpg", "labelled", "skewed"),
             ("photo_stacked_clean.png", "stacked", "clean")]
    for index, (name, template, quality) in enumerate(scans):
        currency = "EUR" if template == "european" else "GBP" if template == "receipt" else "USD"
        record = invoice(themes[index % len(themes)], currency=currency)
        image = degrade(render(layout(record, template)), quality, rng)
        if name.endswith(".pdf"):
            scanned_pdf(directory / name, [image])
        elif name.endswith(".jpg"):
            image.convert("RGB").save(directory / name, quality=60)
        else:
            image.save(directory / name)
        add(name, name.rsplit(".", 1)[1], template, quality, [record])

    # Multi-frame TIFF with two invoices.
    first, second = invoice("freight"), invoice("catering", currency="GBP")
    frames = [render(layout(first, "labelled")), degrade(render(layout(second, "receipt")), "noisy", rng)]
    frames[0].save(directory / "scanned_batch.tiff", save_all=True, append_images=frames[1:], compression="tiff_deflate")
    add("scanned_batch.tiff", "tiff", "mixed", "mixed", [first, second])

    # Multi-invoice PDF: the second invoice continues onto the next page.
    a, b, c = invoice("office"), invoice("it"), invoice("facility")
    b_lines = layout(b, "labelled")
    digital_pdf(directory / "statement_three_invoices.pdf",
                [layout(a, "labelled"), b_lines[:6], b_lines[6:], layout(c, "labelled")])
    add("statement_three_invoices.pdf", "pdf", "labelled", "multi-invoice", [a, b, c])

    # Duplicate: the same supplier invoice arrives again as a scan.
    duplicate = documents[0]["invoices"][0]
    scanned_pdf(directory / "duplicate_rescan.pdf", [render(layout(duplicate, "labelled"))])
    add("duplicate_rescan.pdf", "pdf", "labelled", "clean", [duplicate])

    # Spreadsheets.
    book = Workbook()
    sheets = [("Q3", [invoice("freight"), invoice("office")]), ("Q4", [invoice("it"), invoice("catering")])]
    book.remove(book.active)
    for title, records in sheets:
        sheet = book.create_sheet(title)
        sheet.append(STANDARD_HEADERS)
        for record in records:
            for row in sheet_rows(record):
                sheet.append(row)
    book.save(directory / "ledger_standard.xlsx")
    add("ledger_standard.xlsx", "xlsx", "standard-headers", "structured", [r for _, records in sheets for r in records])

    unusual = [invoice("facility"), invoice("office")]
    book = Workbook()
    book.active.title = "Export"
    book.active.append(UNUSUAL_HEADERS)
    for record in unusual:
        for row in sheet_rows(record):
            book.active.append(row)
    book.save(directory / "erp_export_unusual_headers.xlsx")
    add("erp_export_unusual_headers.xlsx", "xlsx", "unusual-headers", "structured", unusual)

    legacy_records = [invoice("it")]
    legacy = xlwt.Workbook()
    sheet = legacy.add_sheet("Legacy")
    for r, row in enumerate([STANDARD_HEADERS, *sheet_rows(legacy_records[0])]):
        for col, value in enumerate(row):
            sheet.write(r, col, value)
    legacy.save(str(directory / "legacy_ledger.xls"))
    add("legacy_ledger.xls", "xls", "standard-headers", "structured", legacy_records)

    csv_records = [invoice("catering", currency="EUR"), invoice("freight", currency="EUR")]
    with (directory / "bank_export_semicolon.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream, delimiter=";")
        writer.writerow(STANDARD_HEADERS)
        for record in csv_records:
            writer.writerows(sheet_rows(record, numeric=False, decimal_comma=True))
    add("bank_export_semicolon.csv", "csv", "standard-headers", "decimal-comma", csv_records)

    # Files that must fail cleanly.
    (directory / "corrupted.pdf").write_bytes(b"%PDF-1.7\n1 0 obj << /Type /Catalog >>\ngarbage")
    add("corrupted.pdf", "pdf", "none", "corrupted", [], expect_failure=True)
    png = io.BytesIO()
    render(["Truncated upload"]).save(png, format="PNG")
    (directory / "truncated.png").write_bytes(png.getvalue()[:400])
    add("truncated.png", "png", "none", "corrupted", [], expect_failure=True)
    with pymupdf.open() as document:
        write_lines(document.new_page(), layout(invoice("office"), "labelled"))
        document.save(directory / "password_protected.pdf", encryption=pymupdf.PDF_ENCRYPT_AES_256,
                      owner_pw="owner", user_pw="secret")
    add("password_protected.pdf", "pdf", "none", "encrypted", [], expect_failure=True)

    (directory / "labels.json").write_text(json.dumps(documents, indent=2), encoding="utf-8")
    return documents


# Labeled search queries. Relevance is by supplier theme or exact invoice number.
SEARCH_QUERIES = [
    {"query": "shipping and logistics costs", "theme": "freight", "kind": "semantic"},
    {"query": "parcel transport", "theme": "freight", "kind": "semantic"},
    {"query": "stationery supplies", "theme": "office", "kind": "semantic"},
    {"query": "writing materials for the office", "theme": "office", "kind": "semantic"},
    {"query": "computer repair", "theme": "it", "kind": "semantic"},
    {"query": "software subscription", "theme": "it", "kind": "semantic"},
    {"query": "food and drinks for an event", "theme": "catering", "kind": "semantic"},
    {"query": "refreshments", "theme": "catering", "kind": "semantic"},
    {"query": "building cleaning services", "theme": "facility", "kind": "semantic"},
    {"query": "air conditioning upkeep", "theme": "facility", "kind": "semantic"},
    {"query": "Harbor Freight Lines", "theme": "freight", "kind": "keyword"},
    {"query": "Kestrel", "theme": "it", "kind": "keyword"},
    {"query": "Greenleaf Catering", "theme": "catering", "kind": "keyword"},
    {"query": "window cleaning", "theme": "facility", "kind": "keyword"},
    {"query": "printer paper", "theme": "office", "kind": "keyword"},
    # Unrelated queries: any result is a false positive.
    {"query": "weather forecast tomorrow", "theme": None, "kind": "negative"},
    {"query": "football match results", "theme": None, "kind": "negative"},
    {"query": "chocolate cake recipe", "theme": None, "kind": "negative"},
]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate the labeled evaluation corpus.")
    parser.add_argument("--output", type=Path, default=Path("samples/evaluation"))
    args = parser.parse_args()
    corpus = build(args.output)
    print(f"Wrote {len(corpus)} files with {sum(len(d['invoices']) for d in corpus)} labeled invoices to {args.output}")
