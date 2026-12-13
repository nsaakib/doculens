# DocuLens

DocuLens is a document intelligence workspace for invoice extraction, review, search, and cross-verification. Its React dashboard follows the supplied light and dark design. The API processes PDFs, JPG/PNG/TIFF images, Excel workbooks, and CSV files in background workers.

| Deliverable | Location |
| --- | --- |
| Source and setup | This repository |
| Architecture and database design | [Architecture](docs/architecture.md) · [SQL schema](doculens/schema.sql) |
| REST API | [API guide](docs/api.md) · interactive docs at /api/docs |
| Automated tests | [API and processing tests](tests/test_doculens.py) · [Browser smoke test](scripts/browser-smoke.mjs) |
| Measured evaluation | [Evaluation report](docs/evaluation.md) · [Raw measurements](docs/evaluation-results.json) |
| Recorded walkthrough | [Walkthrough MP4](docs/walkthrough.mp4) |
| AI prompt and disclosure | [Extraction prompt](doculens/invoice_prompt.txt) · [AI disclosure](docs/ai-disclosure.md) |

## Local setup

Use Python 3.11 or newer, Node.js 22.12 or newer, and Tesseract with English language data. DocuLens looks for Tesseract on PATH and in its default Windows install directory. Set TESSERACT_CMD if installed elsewhere.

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

Open http://127.0.0.1:8000. The launcher starts the API and two background worker processes. It stores uploads and its SQLite database in data/ by default. Use --data to give a demo or test its own workspace, --port to choose a port, and --workers to tune concurrency. A stopped worker's unfinished work can be reclaimed when its lease expires.

To run in Docker, set DOCULENS_TOKEN in your shell and run docker compose up --build. The container port is published to localhost, the app requires the configured token, and a Docker volume holds the data. Enter the access token when the dashboard prompts for it.

For a non-local hostname, configure DOCULENS_ALLOWED_HOSTS as a comma-separated list and run behind HTTPS. A non-loopback bind also requires DOCULENS_TOKEN.

### Try the workflow

Generate examples using python -m scripts.fixtures. Upload invoice_1042.pdf, supplier_records.xlsx, receipt_1044.png, and damaged.pdf from samples/generated/. The deliberately damaged file exercises the failure and retry flow. The invoice and workbook initially disagree on the total. Use Compare to inspect the discrepancy, open the invoice source, and save a correction with an audit reason. The stored comparison updates when the correction is saved. Use --large with the fixture generator to also create the 1,000-page mixed PDF.

### Optional LLM extraction

Set DOCULENS_LLM_MODEL and DOCULENS_LLM_KEY for an OpenAI-compatible Chat Completions provider. DOCULENS_LLM_BASE_URL defaults to https://api.openai.com/v1. A model that supports JSON-object mode is required. With the model variable unset, local OCR, rules, validation, comparison, and search work without a remote provider. Configuring a remote model sends invoice text to that provider. Use synthetic or authorized data with the configured service.

## Reproduce verification

```text
python -m pytest -q
python -m scripts.evaluate
```

Run commands using the virtual environment's Python if it is not activated. The evaluator generates labeled inputs and starts isolated workers. It writes measured results to docs/evaluation-results.json. The 1,000-page benchmark intentionally terminates its own test worker, starts replacements, and verifies page checkpoints and invoice grouping.

For the browser test, generate fixtures, build the React app, and run a fresh instance against an empty directory. Set DOCULENS_URL to that instance if it uses a different port. Run npm run smoke. Chrome or Edge is detected on Windows. On other systems, set BROWSER_BIN or install Playwright Chromium with npx playwright install chromium. Run npm run smoke -- --record with FFmpeg available to capture the captioned walkthrough. Use a fresh workspace for each recording so the comparison starts with the original mismatch.

## Operating scope

The local deployment is a single workspace. Multiple worker processes share a SQLite WAL database and a private file directory on one host. The PDF page limit is 5,000, the individual file limit is 128 MiB, and the bulk upload limit is 50 files or 512 MiB per request.

The offline extractor recognizes structured invoice headings and common line-item layouts. Excel and CSV extraction expect recognizable column headers, with an invoice number column and supporting invoice fields. Raw source content remains searchable if it cannot be mapped. Semantic search in this build uses a local invoice-domain concept vocabulary. Its supported concepts include freight and logistics, supplier and merchant, and maintenance and repair.
