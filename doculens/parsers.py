import csv
import io
import os
from pathlib import Path
import shutil
import subprocess
from zipfile import ZipFile

import pymupdf
from PIL import Image, ImageOps


FORMATS = {
    "pdf": (b"%PDF-",), "jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",),
    "png": (b"\x89PNG\r\n\x1a\n",), "tiff": (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"),
    "tif": (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"),
    "xlsx": (b"PK\x03\x04",), "xls": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",), "csv": (),
}
TABLES = {"xlsx", "xls", "csv"}
MAX_PAGES = 5000
MAX_ROWS = 100_000
MAX_PIXELS = 30_000_000
MAX_TEXT = 150_000
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


def detect(filename, prefix):
    kind = Path(filename).suffix.lower().lstrip(".")
    if kind not in FORMATS:
        raise ValueError("Unsupported file type")
    if not prefix:
        raise ValueError("Empty file")
    if FORMATS[kind] and not any(prefix.startswith(sig) for sig in FORMATS[kind]):
        raise ValueError("File content does not match the extension")
    if kind == "csv" and b"\0" in prefix and not prefix.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ValueError("CSV must contain text")
    return kind


def ocr_command():
    configured = os.getenv("TESSERACT_CMD")
    windows = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    return configured or shutil.which("tesseract") or (str(windows) if windows.is_file() else None)


def ocr(image):
    command = ocr_command()
    if not command:
        raise RuntimeError("Tesseract is required for scanned documents and images")
    if image.width * image.height > MAX_PIXELS:
        raise ValueError("Image exceeds the pixel limit")
    gray = ImageOps.autocontrast(ImageOps.grayscale(ImageOps.exif_transpose(image)))
    gray.thumbnail((3200, 3200))
    if max(gray.size) < 1200:
        scale = 1200 / max(gray.size)
        gray = gray.resize(tuple(max(1, round(side * scale)) for side in gray.size), Image.Resampling.LANCZOS)
    def recognize(value, mode):
        buffer = io.BytesIO()
        value.save(buffer, format="PNG")
        result = subprocess.run(
            [command, "stdin", "stdout", "--dpi", "200", "-l", os.getenv("OCR_LANG", "eng"), "--psm", mode],
            input=buffer.getvalue(), capture_output=True, timeout=40, check=True,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
        return result.stdout.decode("utf-8", errors="replace").strip()
    text = recognize(gray, "6")
    if sum(char.isalnum() for char in text) < 12:
        variants = [recognize(gray, "11"), recognize(gray.rotate(90, expand=True), "11")]
        text = max([text, *variants], key=lambda value: sum(char.isalnum() for char in value))
    if not text:
        raise ValueError("No readable text after OCR")
    return text


def open_pages(path, kind):
    return pymupdf.open(path, filetype="pdf") if kind == "pdf" else Image.open(path)


def page_count(path, kind):
    with open_pages(path, kind) as document:
        if kind == "pdf" and document.needs_pass:
            raise ValueError("Password-protected PDF")
        total = len(document) if kind == "pdf" else getattr(document, "n_frames", 1)
        if not 1 <= total <= MAX_PAGES:
            raise ValueError(f"Document must contain 1 to {MAX_PAGES} pages")
        return total


def read_page(document, kind, number):
    if kind == "pdf":
        page = document[number - 1]
        text = page.get_text(sort=True).strip()
        alnum = sum(char.isalnum() for char in text)
        regions = page.get_image_info() if alnum < 180 else []
        image_coverage = sum((pymupdf.Rect(region["bbox"]) & page.rect).get_area() for region in regions)
        is_scan = image_coverage > page.rect.get_area() * 0.55
        if text and not is_scan and text.count("\ufffd") < max(1, len(text) // 12):
            return text[:MAX_TEXT], "text"
        if not text and not regions and not page.get_drawings():
            return "", "blank"
        scale = min(200 / 72, 3100 / max(page.rect.width, page.rect.height, 1))
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)
        return ocr(Image.frombytes("L", (pixmap.width, pixmap.height), pixmap.samples))[:MAX_TEXT], "ocr"
    document.seek(number - 1)
    return ocr(document)[:MAX_TEXT], "ocr"


def display(value):
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)[:4000].strip()


def _csv_rows(path):
    with path.open("rb") as stream:
        prefix = stream.read(65536)
    if prefix.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        try:
            prefix.decode("utf-8-sig")
            encoding = "utf-8-sig"
        except UnicodeDecodeError as error:
            encoding = "utf-8-sig" if error.end == len(prefix) else "cp1252"
    with path.open(encoding=encoding, newline="") as stream:
        sample = stream.read(8192)
        stream.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        yield from csv.reader(stream, dialect)


def sheets(path, kind):
    if kind == "csv":
        yield "CSV", _csv_rows(path)
    elif kind == "xlsx":
        from openpyxl import load_workbook
        with ZipFile(path) as archive:
            if sum(item.file_size for item in archive.infolist()) > 200 * 1024 * 1024:
                raise ValueError("Expanded workbook exceeds 200 MiB")
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            for sheet in book:
                sheet.reset_dimensions()
                yield sheet.title, sheet.iter_rows(values_only=True)
        finally:
            book.close()
    else:
        import xlrd
        book = xlrd.open_workbook(str(path), on_demand=True)
        def rows(sheet):
            for row in range(sheet.nrows):
                yield [
                    xlrd.xldate_as_datetime(cell.value, book.datemode) if cell.ctype == xlrd.XL_CELL_DATE else cell.value
                    for cell in sheet.row(row)
                ]
        for name in book.sheet_names():
            sheet = book.sheet_by_name(name)
            yield name, rows(sheet)
            book.unload_sheet(name)
