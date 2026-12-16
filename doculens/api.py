from contextlib import asynccontextmanager
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
import uuid

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import embeddings, parsers
from .embeddings import EmbeddingUnavailable
from .invoices import FIELDS, ai_enabled, ai_model, clean, identity
from .store import (DOCUMENT_SELECT, Store, add_event, document_record, encode, index,
                    invoice_record, invoice_text, new_id, pending_embeddings, read_comparison,
                    reconcile_validation, refresh_comparisons, save_comparison, search)
from .worker import schedule


FILE_LIMIT = 128 * 1024 * 1024
BATCH_LIMIT = 512 * 1024 * 1024
RENDER_LOCK = Lock()
ACTIVE = ("queued", "processing")
RETRYABLE = ("failed", "partial")
DOCUMENT_STATUSES = ("queued", "processing", "completed", "needs_review", "partial", "failed")
PATH = Path(__file__).resolve().parents[1]
PageSize = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=100_000)]


class Correction(BaseModel):
    version: int = Field(ge=1)
    values: dict
    reason: str = Field(min_length=1, max_length=500)


class Comparison(BaseModel):
    left: list[uuid.UUID] = Field(min_length=1, max_length=20)
    right: list[uuid.UUID] = Field(min_length=1, max_length=20)


class HealthAwareTrustedHost(TrustedHostMiddleware):
    """Platform health probes may use internal host names; everything else is host-checked."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/api/health":
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def exists(conn, document_id):
    row = conn.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Document not found")
    return row


def create_app(data_dir=None, token=None, *, schema=None):
    @asynccontextmanager
    async def lifespan(app):
        app.state.store = Store(data_dir or os.getenv("DOCULENS_DATA", "data"), schema=schema)
        try:
            yield
        finally:
            app.state.store.close()

    app = FastAPI(title="DocuLens", version="1.0.0", lifespan=lifespan, docs_url="/api/docs",
                  openapi_url="/api/openapi.json", redoc_url=None)
    access_token = token if token is not None else os.getenv("DOCULENS_TOKEN", "")
    max_file_mb = max(1, min(FILE_LIMIT // 1024 ** 2, int(os.getenv("DOCULENS_MAX_FILE_MB", "128"))))
    allowed_origins = {origin.strip().rstrip("/") for origin in os.getenv("DOCULENS_ALLOWED_ORIGINS", "").split(",")
                       if origin.strip()}
    allowed_hosts = ["localhost", "127.0.0.1", "[::1]"]
    if data_dir is not None:
        allowed_hosts.append("testserver")
    allowed_hosts.extend(host.strip() for host in os.getenv("DOCULENS_ALLOWED_HOSTS", "").split(",") if host.strip())
    if hostname := os.getenv("RENDER_EXTERNAL_HOSTNAME"):
        allowed_hosts.append(hostname)
    app.add_middleware(HealthAwareTrustedHost, allowed_hosts=allowed_hosts, www_redirect=False)

    @app.middleware("http")
    async def protect(request, call_next):
        if request.url.path.startswith("/api/") and request.url.path != "/api/health":
            if access_token and not hmac.compare_digest(request.headers.get("authorization", "").encode(),
                                                        ("Bearer " + access_token).encode()):
                return JSONResponse({"detail": "A valid workspace access token is required"}, 401)
            origin = request.headers.get("origin")
            if (request.method not in {"GET", "HEAD", "OPTIONS"} and origin
                    and origin.rstrip("/") != str(request.base_url).rstrip("/")
                    and origin.rstrip("/") not in allowed_origins):
                return JSONResponse({"detail": "Untrusted origin"}, 403)
            if request.method == "POST" and request.url.path == "/api/documents":
                length = request.headers.get("content-length", "")
                if not length.isdecimal() or len(length) > 12 or int(length) > BATCH_LIMIT:
                    return JSONResponse({"detail": "Upload requires a known size below 512 MiB"}, 413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    if allowed_origins:
        app.add_middleware(CORSMiddleware, allow_origins=sorted(allowed_origins),
                           allow_methods=["GET", "POST", "PATCH"], allow_headers=["Authorization", "Content-Type"])

    @app.get("/api/health")
    def health(request: Request):
        with request.app.state.store.session() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok", "authentication": bool(access_token), "database": "postgresql", "vector": "pgvector",
                "storage": "s3" if request.app.state.store.originals.client else "disk"}

    @app.get("/api/settings")
    def settings(request: Request):
        with request.app.state.store.session() as conn:
            try:
                pending = pending_embeddings(conn)
            except EmbeddingUnavailable:
                pending = None
        return {"ocr": bool(parsers.ocr_command()), "ai": ai_enabled(), "ai_model": ai_model(), "max_pages": parsers.MAX_PAGES,
                "max_file_mb": max_file_mb, "auth": bool(access_token), "database": "PostgreSQL + pgvector",
                "embeddings": embeddings.describe(), "pending_embeddings": pending}

    @app.post("/api/documents", status_code=202)
    def upload(request: Request, files: Annotated[list[UploadFile], File()]):
        if len(files) > 50:
            raise HTTPException(422, "Up to 50 files per batch are allowed")
        store = request.app.state.store
        items = []
        for file in files:
            name = (file.filename or "unnamed").replace("\0", "").replace("\\", "/").rsplit("/", 1)[-1][:240]
            temporary = store.files / (new_id() + ".upload")
            try:
                prefix = file.file.read(4096)
                kind = parsers.detect(name, prefix)
                file.file.seek(0)
                digest = hashlib.sha256()
                size = 0
                with temporary.open("xb") as target:
                    while chunk := file.file.read(1024 * 1024):
                        size += len(chunk)
                        if size > max_file_mb * 1024 ** 2:
                            raise ValueError(f"File exceeds {max_file_mb} MiB")
                        digest.update(chunk)
                        target.write(chunk)
                sha = digest.hexdigest()
                with store.session() as conn:
                    duplicate = conn.execute("SELECT id FROM documents WHERE sha256=%s", (sha,)).fetchone()
                if duplicate:
                    items.append({"name": name, "id": duplicate["id"], "status": "duplicate"})
                    continue
                document_id = new_id()
                store.originals.publish(temporary, document_id, kind)
                with store.session(write=True) as conn:
                    duplicate = conn.execute("SELECT id FROM documents WHERE sha256=%s", (sha,)).fetchone()
                    if duplicate is None:
                        conn.execute("INSERT INTO documents(id,name,kind,sha256,size) VALUES(%s,%s,%s,%s,%s)",
                                     (document_id, name, kind, sha, size))
                        schedule(conn, document_id, "inspect")
                        add_event(conn, document_id, "queued", "Document uploaded")
                if duplicate:
                    try:
                        store.originals.discard(document_id, kind)
                    except OSError:
                        pass  # A redundant object cannot invalidate the existing upload.
                    items.append({"name": name, "id": duplicate["id"], "status": "duplicate"})
                else:
                    items.append({"name": name, "id": document_id, "status": "queued"})
            except ValueError as exc:
                items.append({"name": name, "status": "rejected", "error": str(exc)})
            except OSError:
                items.append({"name": name, "status": "rejected", "error": "Could not save the file"})
            finally:
                temporary.unlink(missing_ok=True)
        return {"items": items}

    @app.get("/api/documents")
    def documents(request: Request, status: str = "", kind: str = "", q: str = "", limit: PageSize = 25, offset: Offset = 0):
        clauses, args = [], []
        if status:
            statuses = status.split(",")
            if not set(statuses).issubset(DOCUMENT_STATUSES):
                raise HTTPException(422, "Unknown document status")
            clauses.append("d.status IN (" + ",".join("%s" for _ in statuses) + ")")
            args.extend(statuses)
        if kind:
            clauses.append("d.kind=%s")
            args.append(kind.casefold())
        if q:
            clauses.append("strpos(lower(d.name), lower(%s))>0")
            args.append(q[:200])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with request.app.state.store.session() as conn:
            total = conn.execute("SELECT count(*) FROM documents d" + where, args).fetchone()[0]
            rows = conn.execute(DOCUMENT_SELECT + where + " ORDER BY d.created_at DESC,d.id DESC LIMIT %s OFFSET %s",
                                (*args, limit, offset))
            return {"total": total, "items": [document_record(row) for row in rows]}

    @app.get("/api/overview")
    def overview(request: Request):
        with request.app.state.store.session() as conn:
            counts = {row[0]: row[1] for row in conn.execute("SELECT status,count(*) FROM documents GROUP BY status")}
            activity = [dict(row) for row in conn.execute("""
                SELECT day::date AS day,
                       (SELECT count(*) FROM documents WHERE created_at>=day AND created_at<day+interval '1 day') AS received,
                       (SELECT count(DISTINCT document_id) FROM events
                        WHERE stage='done' AND created_at>=day AND created_at<day+interval '1 day') AS processed
                FROM generate_series(CURRENT_DATE-6, CURRENT_DATE, interval '1 day') AS dates(day)
                ORDER BY day
            """)]
            return {"counts": counts, "activity": activity}

    @app.get("/api/documents/{document_id}")
    def document(request: Request, document_id: str):
        with request.app.state.store.session() as conn:
            row = conn.execute(DOCUMENT_SELECT + " WHERE d.id=%s", (document_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Document not found")
            events = [dict(item) for item in conn.execute(
                "SELECT stage,detail,created_at FROM events WHERE document_id=%s ORDER BY id DESC LIMIT 35", (document_id,),
            )]
            return document_record(row) | {"events": events}

    @app.get("/api/documents/{document_id}/invoices")
    def invoices(request: Request, document_id: str, limit: PageSize = 25, offset: Offset = 0):
        with request.app.state.store.session() as conn:
            exists(conn, document_id)
            total = conn.execute("SELECT count(*) FROM invoices WHERE document_id=%s", (document_id,)).fetchone()[0]
            rows = conn.execute("SELECT * FROM invoices WHERE document_id=%s ORDER BY ordinal LIMIT %s OFFSET %s",
                                (document_id, limit, offset))
            return {"total": total, "items": [invoice_record(row) for row in rows]}

    @app.get("/api/invoices/{invoice_id}")
    def get_invoice(request: Request, invoice_id: str):
        with request.app.state.store.session() as conn:
            row = conn.execute("SELECT * FROM invoices WHERE id=%s", (invoice_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Invoice not found")
            history = [dict(item) for item in conn.execute(
                "SELECT version,reason,created_at,before_data,after_data FROM corrections WHERE invoice_id=%s ORDER BY id DESC",
                (invoice_id,),
            )]
            for entry in history:
                for key in ("before_data", "after_data"):
                    entry[key] = json.loads(entry[key])
            return invoice_record(row) | {"history": history}

    @app.get("/api/documents/{document_id}/sources")
    def sources(request: Request, document_id: str, errors: bool = False, limit: PageSize = 25, offset: Offset = 0):
        with request.app.state.store.session() as conn:
            exists(conn, document_id)
            where = " WHERE document_id=%s" + (" AND error IS NOT NULL" if errors else "")
            total = conn.execute("SELECT count(*) FROM sources" + where, (document_id,)).fetchone()[0]
            rows = conn.execute("SELECT unit,label,method,error FROM sources" + where + " ORDER BY unit LIMIT %s OFFSET %s",
                                (document_id, limit, offset))
            return {"total": total, "items": [dict(row) for row in rows]}

    @app.get("/api/documents/{document_id}/sources/{unit}")
    def source(request: Request, document_id: str, unit: int):
        with request.app.state.store.session() as conn:
            row = conn.execute("SELECT * FROM sources WHERE document_id=%s AND unit=%s", (document_id, unit)).fetchone()
            if not row:
                raise HTTPException(404, "Source not found")
            return dict(row) | {"payload": json.loads(row["payload"] or "null")}

    @app.get("/api/documents/{document_id}/sources/{unit}/preview")
    def preview(request: Request, document_id: str, unit: int):
        store = request.app.state.store
        with store.session() as conn:
            doc = exists(conn, document_id)
            if doc["kind"] in parsers.TABLES or not 1 <= unit <= doc["total"]:
                raise HTTPException(404, "Image preview is unavailable")
        try:
            with store.originals.materialize(document_id, doc["kind"]) as path, RENDER_LOCK, parsers.open_pages(path, doc["kind"]) as file:
                if doc["kind"] == "pdf":
                    page = file[unit - 1]
                    scale = min(1.5, 1050 / max(page.rect.width, page.rect.height, 1))
                    content = page.get_pixmap(matrix=parsers.pymupdf.Matrix(scale, scale)).tobytes("png")
                else:
                    file.seek(unit - 1)
                    image = file.convert("RGB")
                    image.thumbnail((1050, 1050), Image.Resampling.LANCZOS)
                    stream = io.BytesIO()
                    image.save(stream, format="PNG")
                    content = stream.getvalue()
        except (OSError, ValueError, IndexError, RuntimeError) as exc:
            raise HTTPException(422, "The source page could not be rendered") from exc
        return Response(content, media_type="image/png")

    @app.patch("/api/invoices/{invoice_id}")
    def correct(request: Request, invoice_id: str, body: Correction):
        if not body.reason.strip() or not body.values or set(body.values) - (set(FIELDS) | {"line_items"}):
            raise HTTPException(422, "Provide supported fields and a correction reason")
        with request.app.state.store.session(write=True) as conn:
            row = conn.execute("SELECT * FROM invoices WHERE id=%s", (invoice_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Invoice not found")
            if row["version"] != body.version or exists(conn, row["document_id"])["status"] in ACTIVE:
                raise HTTPException(409, "The invoice changed or is being reprocessed. Refresh and try again.")
            data = json.loads(row["data"])
            for field, value in body.values.items():
                if field == "line_items":
                    if not isinstance(value, list) or len(value) > 1000:
                        raise HTTPException(422, "Line items must be a list of up to 1,000 rows")
                    items = []
                    for item in value:
                        if not isinstance(item, dict) or set(item) - {"description", "quantity", "unit_price", "amount", "evidence"}:
                            raise HTTPException(422, "Invalid line-item fields")
                        previous = data["line_items"][len(items)] if len(items) < len(data["line_items"]) else {}
                        updated = {key: corrected_value(key, item.get(key)) for key in ("description", "quantity", "unit_price", "amount")}
                        updated["evidence"] = previous.get("evidence") if all(previous.get(key) == updated[key] for key in updated) else {"manual": True}
                        items.append(updated)
                    data[field] = items
                else:
                    data[field] = corrected_value(field, value)
                    data["evidence"][field] = dict(data["evidence"].get(field, {}), manual=True)
                    data.setdefault("confidence", {})[field] = "manual"
            data["flags"] = [flag for flag in data["flags"] if not any(
                flag.startswith((f"Conflicting {field} ", f"AI and source rules disagree on {field}"))
                for field in body.values
            )]
            current_identity = identity(data)
            version = row["version"] + 1
            conn.execute("UPDATE invoices SET data=%s,identity=%s,version=%s WHERE id=%s", (encode(data), current_identity, version, invoice_id))
            conn.execute("INSERT INTO corrections(invoice_id,version,before_data,after_data,reason) VALUES(%s,%s,%s,%s,%s)",
                         (invoice_id, version, row["data"], encode(data), body.reason.strip()))
            conn.execute("DELETE FROM search_index WHERE invoice_id=%s", (invoice_id,))
            index(conn, row["document_id"], json.loads(row["source_units"])[0], invoice_id, invoice_text(data))
            reconcile_validation(conn, [row["document_id"]], [row["identity"], current_identity])
            refresh_comparisons(conn, row["document_id"])
            return invoice_record(conn.execute("SELECT * FROM invoices WHERE id=%s", (invoice_id,)).fetchone())

    @app.post("/api/documents/{document_id}/retry", status_code=202)
    def retry(request: Request, document_id: str):
        with request.app.state.store.session(write=True) as conn:
            doc = exists(conn, document_id)
            if doc["status"] in ("completed", "needs_review"):
                # Reprocess with the current extraction rules. Page text and OCR are reused;
                # spreadsheets are re-read so header mapping also runs again.
                stage = "sheets" if doc["kind"] in parsers.TABLES else "extract"
                conn.execute("DELETE FROM jobs WHERE document_id=%s AND stage IN ('sheets','extract')", (document_id,))
                schedule(conn, document_id, stage)
                conn.execute("UPDATE documents SET status='queued',stage='queued',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                             (document_id,))
                add_event(conn, document_id, "queued", "Reprocessing requested")
                return {"id": document_id, "status": "queued"}
            if doc["status"] not in RETRYABLE:
                raise HTTPException(409, "The document is still being processed")
            page_errors = [row[0] for row in conn.execute(
                "SELECT unit FROM sources WHERE document_id=%s AND error IS NOT NULL", (document_id,),
            )]
            reset = "status='queued',attempts=0,available_at=0,lease_until=0,token=NULL,error=NULL"
            if page_errors:
                conn.execute("DELETE FROM jobs WHERE document_id=%s AND stage='extract'", (document_id,))
                for unit in page_errors:
                    conn.execute(f"UPDATE jobs SET {reset} WHERE document_id=%s AND stage='pages' AND %s BETWEEN first_unit AND last_unit",
                                 (document_id, unit))
            else:
                conn.execute(f"UPDATE jobs SET {reset} WHERE document_id=%s AND status='failed'", (document_id,))
            conn.execute("UPDATE documents SET status='queued',stage='queued',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=%s", (document_id,))
            add_event(conn, document_id, "queued", "Retry requested")
        return {"id": document_id, "status": "queued"}

    @app.get("/api/search")
    def find(request: Request, q: Annotated[str, Query(min_length=1, max_length=200)],
             mode: Literal["keyword", "semantic", "hybrid"] = "hybrid", status: str = "", kind: str = "",
             limit: PageSize = 50):
        filters = {"status": status, "kind": kind}
        with request.app.state.store.session() as conn:
            try:
                return {"mode": mode, "items": search(conn, q, mode, filters, limit)}
            except EmbeddingUnavailable as exc:
                if mode == "semantic":
                    raise HTTPException(503, f"Semantic search is unavailable: {exc}") from exc
        # Hybrid degrades to keyword ranking when the embedding model is unavailable.
        with request.app.state.store.session() as conn:
            return {"mode": "keyword", "degraded": True, "items": search(conn, q, "keyword", filters, limit)}

    @app.post("/api/comparisons", status_code=201)
    def compare(request: Request, body: Comparison):
        left, right = [list(dict.fromkeys(item.hex for item in side)) for side in (body.left, body.right)]
        if set(left) & set(right):
            raise HTTPException(422, "Choose different documents on each side")
        with request.app.state.store.session(write=True) as conn:
            docs = [exists(conn, value) for value in left + right]
            if any(doc["status"] in (*ACTIVE, "failed") for doc in docs):
                raise HTTPException(409, "All documents must have finished processing")
            comparison_id = new_id()
            conn.execute("INSERT INTO comparisons(id,left_ids,right_ids) VALUES(%s,%s,%s)", (comparison_id, encode(left), encode(right)))
            save_comparison(conn, comparison_id, left, right)
        return {"id": comparison_id}

    @app.get("/api/comparisons")
    def comparisons(request: Request):
        with request.app.state.store.session() as conn:
            return {"items": [dict(row) | {"left_ids": json.loads(row["left_ids"]), "right_ids": json.loads(row["right_ids"])}
                              for row in conn.execute("SELECT * FROM comparisons ORDER BY created_at DESC,id DESC LIMIT 25")]}

    @app.get("/api/comparisons/{comparison_id}")
    def comparison(request: Request, comparison_id: str, limit: PageSize = 25, offset: Offset = 0):
        with request.app.state.store.session() as conn:
            row = conn.execute("SELECT * FROM comparisons WHERE id=%s", (comparison_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Comparison not found")
            return read_comparison(conn, comparison_id, limit, offset)

    web_dist = PATH / "dist"
    if (web_dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=web_dist / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def dashboard():
        entry = web_dist / "index.html"
        if not entry.is_file():
            return Response("Build the dashboard with npm run build. The API is at /api/docs.", media_type="text/plain")
        return FileResponse(entry)

    return app


def corrected_value(field, value):
    if value is None or value == "":
        return None
    if not isinstance(value, (str, int, float)) or isinstance(value, bool) or clean(field, value) is None:
        raise HTTPException(422, f"Invalid value for {field.replace('_', ' ')}")
    return clean(field, value)


app = create_app()
