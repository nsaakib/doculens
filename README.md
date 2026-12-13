# DocuLens

DocuLens is a document intelligence workspace for invoice extraction, review, search, and cross-verification. Its React dashboard follows the supplied light and dark design. FastAPI and Python workers process PDFs, JPG/PNG/TIFF images, Excel workbooks, and CSV files. PostgreSQL stores the workspace and background queue. pgvector runs similarity search over indexed document and invoice vectors.

| Deliverable | Location |
| --- | --- |
| Source and setup | This repository |
| Architecture and database design | [Architecture](docs/architecture.md) · [SQL schema](doculens/schema.sql) |
| REST API | [API guide](docs/api.md) · interactive docs at /api/docs |
| Cloud deployment | [Free Render backend and Vercel frontend](docs/deployment.md) |
| Automated tests | [API and processing tests](tests/test_doculens.py) · [Browser smoke test](scripts/browser-smoke.mjs) |
| Measured evaluation | [Evaluation report](docs/evaluation.md) · [Raw measurements](docs/evaluation-results.json) |
| Recorded walkthrough | [Walkthrough MP4](docs/walkthrough.mp4) |
| AI prompt and disclosure | [Extraction prompt](doculens/invoice_prompt.txt) · [AI disclosure](docs/ai-disclosure.md) |

## Local setup

Use Python 3.11 or newer, Node.js 22.12 or newer, PostgreSQL with the pgvector extension available, and Tesseract with English language data. DocuLens looks for Tesseract on PATH and in its default Windows install directory. Set TESSERACT_CMD if installed elsewhere.

Set DOCULENS_DATABASE_URL to a PostgreSQL connection string before launching. The local default is postgresql://doculens:doculens@127.0.0.1:5432/doculens. DATABASE_URL and standard libpq PG variables also work. The app creates the vector extension if available and uses the doculens schema by default. Choose a dedicated DOCULENS_DB_SCHEMA when running multiple instances against one database. Each deployment also uses its own upload directory.

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
npm.cmd ci
npm.cmd run build
.\.venv\Scripts\python.exe -m doculens
```

### Linux or macOS

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
npm ci
npm run build
.venv/bin/python -m doculens
```

Open http://127.0.0.1:8000. The launcher starts the API and two background worker processes. It stores original uploads in data/files/ by default. Use --data and DOCULENS_DB_SCHEMA together to give a demo its own workspace, --port to choose a port, and --workers to tune concurrency. A stopped worker's unfinished work can be reclaimed when its lease expires.

To run in Docker, set POSTGRES_PASSWORD and DOCULENS_TOKEN in your shell and run docker compose up --build. Compose starts PostgreSQL from the pgvector image, keeps the database on its internal network, and publishes the dashboard on localhost. Separate Docker volumes hold the database and original files. Enter the configured access token when the dashboard prompts for it.

For a non-local hostname, configure DOCULENS_ALLOWED_HOSTS as a comma-separated list and run behind HTTPS. A non-loopback bind also requires DOCULENS_TOKEN.

### Supabase

Enable the vector extension in your Supabase project's PostgreSQL database. Set DOCULENS_DATABASE_URL server-side to the supplied PostgreSQL direct or session connection string, using the matching SSL settings. The database user needs permission to create the DocuLens schema and its tables. Keep the source file directory available to the API and workers.

[Supabase connection guide](https://supabase.com/docs/guides/database/connecting-to-postgres) · [Supabase pgvector guide](https://supabase.com/docs/guides/database/extensions/pgvector)

### Import a previous DocuLens workspace

Stop the previous API and workers, point DOCULENS_DATABASE_URL and DOCULENS_DB_SCHEMA at an empty target, and run python -m scripts.migrate_sqlite --source data/demo --data data/postgres-demo. Start the app with the new upload directory and the same PostgreSQL schema. The one-time importer preserves documents, source files, corrections, comparisons, and job history, and rebuilds the search index. The original workspace remains available for rollback.

### Try the workflow

Generate examples using python -m scripts.fixtures. Upload invoice_1042.pdf, supplier_records.xlsx, receipt_1044.png, and damaged.pdf from samples/generated/. The deliberately damaged file exercises the failure and retry flow. The invoice and workbook initially disagree on the total. Use Compare to inspect the discrepancy, open the invoice source, and save a correction with an audit reason. The stored comparison updates when the correction is saved. Use --large with the fixture generator to also create the 1,000-page mixed PDF.

### Optional LLM extraction

Set DOCULENS_LLM_MODEL and DOCULENS_LLM_KEY for an OpenAI-compatible Chat Completions provider. DOCULENS_LLM_BASE_URL defaults to https://api.openai.com/v1. A model that supports JSON-object mode is required. With the model variable unset, local OCR, rules, validation, comparison, and search work without a remote provider. Configuring a remote model sends invoice text to that provider. Use synthetic or authorized data with the configured service.

## Reproduce verification

```text
python -m pytest -q
python -m scripts.evaluate
```

Run commands using the virtual environment's Python if it is not activated. Tests and the evaluator create and remove randomly named schemas in the configured PostgreSQL database. The evaluator generates labeled inputs, starts isolated workers, and writes measured results to docs/evaluation-results.json. The 1,000-page benchmark intentionally terminates its own test worker, starts replacements, and verifies page checkpoints and invoice grouping.

For the browser test, generate fixtures, build the React app, and run a fresh instance against an empty PostgreSQL schema and upload directory. Set DOCULENS_URL to that instance if it uses a different port. Run npm run smoke. Chrome or Edge is detected on Windows. On other systems, set BROWSER_BIN or install Playwright Chromium with npx playwright install chromium. Run npm run smoke -- --record with FFmpeg available to capture the captioned walkthrough.

## Operating scope

The local deployment is a single workspace. Multiple worker processes share PostgreSQL and a private file directory. The PDF page limit is 5,000, the individual file limit is 128 MiB, and the bulk upload limit is 50 files or 512 MiB per request.

The offline extractor recognizes structured invoice headings and common line-item layouts. Excel and CSV extraction expect recognizable column headers, with an invoice number column and supporting invoice fields. Raw source content remains searchable if it cannot be mapped. Semantic search uses pgvector cosine distance over 384-dimensional, locally computed invoice-domain vectors. It covers concepts such as freight and logistics, supplier and merchant, and maintenance and repair. PostgreSQL full-text search provides the keyword mode.
