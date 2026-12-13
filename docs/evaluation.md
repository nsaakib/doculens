# Evaluation

The benchmark generates labeled synthetic invoices and runs the same API, PostgreSQL queue, OCR and parser code as the app. The Windows test host reported four logical CPU cores, 7.9 GiB RAM and Python 3.11.7. PostgreSQL 16.16 and pgvector 1.0.0 ran in a local Docker container. This run used two worker processes and local rules with real Tesseract OCR. The LLM provider path was exercised separately by a controlled automated test.

## Labeled extraction sample

The corpus contains ten files across PDF, PNG, JPG, multi-frame TIFF, two-sheet XLSX, XLS and CSV. Eleven invoice records were labeled across the nine readable files. The corpus includes a deliberately corrupted PDF, a repeated invoice number with the same supplier, and a total discrepancy. Ground truth records the amount actually present in the document, so extraction accuracy and arithmetic validation are independent.

| Metric | Observed result |
| --- | --- |
| Header field accuracy | 88/88 (100%) for the eight required invoice fields |
| Exact line-item accuracy | 11/11 (100%) for description, quantity, unit price and amount |
| Document processing success | 9/10 (90%), including 3 documents flagged for review |
| Document partial rate | 0/10 (0%) |
| Document failure rate | 1/10 (10%), the deliberately corrupted PDF |
| Total upload-to-result time | 28.888 s across ten sequential uploads |

The dataset is small and synthetic, with a consistent invoice layout and controlled scanned images. The observed accuracy is specific to this dataset. Results on unfamiliar layouts, degraded scans and production invoice populations require a separate evaluation.

## 1,000-page mixed PDF and recovery

| Metric | Observed result |
| --- | --- |
| PDF coverage | 1,000/1,000 pages, including 950 digital pages and 50 scanned pages |
| Invoice records | 999/999 expected invoice numbers |
| Failed pages | 0 |
| End-to-end time with worker termination and recovery | 75.134 s |
| Peak sampled Windows process-tree memory | 359.0 MiB RSS across the evaluator, workers and OCR subprocesses. PostgreSQL container memory was outside this sample. |
| Cross-range grouping | The invoice spanning pages 20 and 21 was stored as one record |
| Worker recovery | One page was saved before termination, one range was reclaimed, and the saved page content was retained |

The PDF benchmark checks page coverage, invoice identity and grouping. Header and line-item accuracy above come from the labeled extraction sample. [Raw results](evaluation-results.json).

## Verification

- All 8 automated tests passed. The suite covers file validation, digital PDF, image OCR, TIFF frames, multi-sheet XLSX, XLS, CSV, partial PDF and failed-job retry, durable lease recovery, financial rules, evidence-grounded LLM output, PDF–PDF and PDF–Excel comparison, correction history, search and API access control.
- The browser smoke test passed on PostgreSQL and covered upload, source preview, correction, live comparison results, pgvector search, retry, both themes and mobile navigation.
- The previous local demo was imported into PostgreSQL. All five uploaded documents, five invoices, thirteen jobs, one correction and one comparison were retained. The migrated comparison and semantic search were queried through the running API.
- For the Render and Vercel changes, all 10 automated tests passed locally against PostgreSQL. Added coverage checks authorized cross-origin requests and recovery of an original PDF from simulated S3 after local cache deletion. The compiled dashboard also passed the Chrome workflow with the frontend and token-protected API on separate origins.

Run python -m scripts.evaluate to reproduce the extraction and large-PDF measurements.
