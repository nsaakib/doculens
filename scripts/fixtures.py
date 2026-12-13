import argparse
import csv
from pathlib import Path

from PIL import Image
import pymupdf
from openpyxl import Workbook
import xlwt


HEADERS = ["Invoice Number", "Invoice Date", "Supplier", "Customer", "Subtotal", "Tax", "Total",
           "Currency", "Description", "Quantity", "Unit Price", "Line Amount"]


def invoice_text(number, *, footer=True, total=110, customer="Cedar Studio", item="Freight service"):
    return [
        f"Invoice Number: {number}", "Invoice Date: 2026-11-23", "Supplier: Northwind Supply",
        f"Customer: {customer}", "Currency: USD",
        *(footer_lines(item, total) if footer else ()),
    ]


def footer_lines(item="Freight service", total=110):
    return ["Description   Quantity   Unit Price   Amount", f"{item}   2   50.00   100.00",
            "Subtotal: 100.00", "Tax: 10.00", f"Total: {total}.00"]


def render_lines(page, lines):
    for index, line in enumerate(lines):
        page.insert_text((54, 72 + index * 30), line, fontsize=16)


def render_image(lines):
    with pymupdf.open() as temporary:
        page = temporary.new_page(width=590, height=430)
        render_lines(page, lines)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(1.8, 1.8), colorspace=pymupdf.csGRAY)
        return Image.frombytes("L", (pix.width, pix.height), pix.samples)


def pdf(path, number="DL-1042", **options):
    with pymupdf.open() as document:
        render_lines(document.new_page(), invoice_text(number, **options))
        document.save(path)


def spreadsheet_row(number, total=110):
    return [number, "2026-11-23", "Northwind Supply", "Cedar Studio", 100, 10, total, "USD",
            "Freight service", 2, 50, 100]


def small_fixtures(directory):
    directory.mkdir(parents=True, exist_ok=True)
    pdf(directory / "invoice_1042.pdf", "DL-1042", total=140)
    pdf(directory / "supplier_copy_1042.pdf", "DL-1042")
    pdf(directory / "office_invoice_1043.pdf", "DL-1043", item="Office stationery")
    render_image(invoice_text("DL-1044")).save(directory / "receipt_1044.png")
    render_image(invoice_text("DL-1045")).save(directory / "receipt_1045.jpg", quality=77)
    render_image(invoice_text("DL-1046")).save(
        directory / "scanned_invoices.tiff", save_all=True,
        append_images=[render_image(invoice_text("DL-1047"))], compression="tiff_deflate",
    )
    book = Workbook()
    book.active.title = "November"
    book.active.append(HEADERS)
    book.active.append(spreadsheet_row("DL-1042"))
    second = book.create_sheet("December")
    second.append(HEADERS)
    second.append(spreadsheet_row("DL-1048"))
    book.save(directory / "supplier_records.xlsx")
    legacy = xlwt.Workbook()
    sheet = legacy.add_sheet("Legacy")
    for r, row in enumerate([HEADERS, spreadsheet_row("DL-1049")]):
        for c, value in enumerate(row):
            sheet.write(r, c, value)
    legacy.save(str(directory / "legacy_invoices.xls"))
    with (directory / "invoices.csv").open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows([HEADERS, spreadsheet_row("DL-1050")])
    (directory / "damaged.pdf").write_bytes(b"%PDF-1.7\ninvalid object data")
    return {
        "invoice_1042.pdf": [("DL-1042", 140)], "supplier_copy_1042.pdf": [("DL-1042", 110)],
        "office_invoice_1043.pdf": [("DL-1043", 110)],
        "receipt_1044.png": [("DL-1044", 110)], "receipt_1045.jpg": [("DL-1045", 110)],
        "scanned_invoices.tiff": [("DL-1046", 110), ("DL-1047", 110)],
        "supplier_records.xlsx": [("DL-1042", 110), ("DL-1048", 110)], "legacy_invoices.xls": [("DL-1049", 110)],
        "invoices.csv": [("DL-1050", 110)], "damaged.pdf": [],
    }


def large_fixture(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with pymupdf.open() as document:
        for unit in range(1, 1001):
            page = document.new_page(width=590, height=430)
            number = f"BIG-{unit:04d}"
            if unit == 20:
                render_lines(page, invoice_text(number, footer=False))
            elif unit == 21:
                render_lines(page, footer_lines())
            elif unit % 20 == 0 or unit == 1:
                import io
                buffer = io.BytesIO()
                render_image(invoice_text(number)).save(buffer, format="PNG")
                page.insert_image(page.rect, stream=buffer.getvalue())
            else:
                render_lines(page, invoice_text(number))
        document.save(path, garbage=4, deflate=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate synthetic invoice fixtures.")
    parser.add_argument("--large", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("samples/generated"))
    args = parser.parse_args()
    small_fixtures(args.output)
    if args.large:
        large_fixture(args.output / "annual_invoices_1000.pdf")
