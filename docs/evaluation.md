# Evaluation

`python -m scripts.evaluate --large` runs the real API, PostgreSQL queue, two worker processes, Tesseract OCR and the embedding model against a labeled corpus, then against a 1,000-page PDF. Raw output, including every document and query, is in [evaluation-results.json](evaluation-results.json).

**Run environment:** Windows 11, 4 logical cores (Intel 6th-gen mobile), 7.9 GiB RAM, Python 3.11.7, PostgreSQL 16.2 with pgvector 0.6.2, Tesseract 5.5.3, embeddings `BAAI/bge-small-en-v1.5` (fastembed, CPU). **No LLM was configured for this run**, so the extraction numbers below are for local rules only.

## Labeled corpus

[scripts/dataset.py](../scripts/dataset.py) generates 25 files with 30 labeled invoices and 68 line items:

- **Four text layouts:** labelled ("Invoice Number: …"); European ("Bill No.", "Dated: 3 Nov 2026", "VAT (20%): EUR 1.234,56"); stacked (label on one line, value on the next); and till receipt (£ amounts, "Grand Total").
- **Five suppliers** in different business areas, three currencies, and one to three line items per invoice.
- **Formats:** digital PDF; scanned PDF; PNG, JPG and multi-frame TIFF in clean, noisy, skewed and low-resolution versions; a three-invoice PDF where one invoice continues onto the next page; two-sheet XLSX; XLSX with non-standard headers ("Doc Ref", "Seller", "Gross"); legacy XLS; and a semicolon CSV with decimal commas and dotted dates.
- **Review cases:** one printed total that does not add up, and one invoice uploaded twice.
- **Must-fail files:** a corrupted PDF, a truncated PNG and a password-protected PDF.

Labels record what is printed on each document. Accuracy is measured separately from arithmetic validation.

### Extraction (rules only)

| Metric | Result |
| --- | --- |
| Header fields correct (8 fields × 30 invoices) | 224 / 240 (**93.3%**) |
| Wrong values (non-empty but incorrect) | **0 / 240 (0%)** |
| Missing values | 16 / 240 (6.7%), all from the non-standard-header spreadsheet |
| Line items: recall / precision | 63 / 68 (92.6%) / 63 / 63 (100%) |
| Accuracy by layout | labelled, European, stacked, receipt, standard spreadsheets: 100% · non-standard headers: 0% |
| Accuracy by format | PDF, PNG, JPG, TIFF, XLS, CSV: 100% · XLSX: 66.7% |
| Readable documents processed (completed or needs review) | 22 / 22 (100%) |
| Partial / failed readable documents | 0% / 0% |
| Must-fail files rejected with a clear status | 3 / 3 |
| Flagged for review | the total mismatch, the re-uploaded duplicate, and the non-standard-header sheet (no invoice found). The first copy of the duplicate is flagged later, when the second copy arrives. The evaluator records status at upload time, so that flag is not counted here. |
| Upload-to-result time per document | mean 1.78 s · median 1.65 s · p95 4.64 s · max 5.36 s |
| Wall time, 25 sequential uploads | 45.0 s |

The rules found no value in the spreadsheet with non-standard headers. They return nothing rather than guessing. That file is the case the LLM header mapping covers: [test_llm_maps_unfamiliar_spreadsheet_headers](../tests/test_intelligence.py) checks the flow with a stub provider, including that invalid mappings are discarded. **Accuracy with a real LLM has not been measured**, because no provider key was available. To measure it, set DOCULENS_LLM_MODEL and DOCULENS_LLM_KEY and rerun the evaluator. The report then shows `extractor: rules + LLM (…)` and the corresponding confidence counts.

### Search quality

There are 15 labeled queries. Ten are paraphrases that share no words with the documents, such as "parcel transport" for freight or "refreshments" for catering. Five are literal keyword queries. A result counts as relevant when it belongs to an invoice from the query's business area. Three unrelated queries, such as "football match results", should return nothing.

| Mode | Hit@1 | Precision@5 | MRR | Unrelated queries with results |
| --- | --- | --- | --- | --- |
| Keyword (PostgreSQL full text) | 33.3% | 33.3% | 0.333 | 0 / 3 |
| Semantic (bge-small + pgvector HNSW) | 93.3% | 90.7% | 0.943 | 1 / 3 |
| **Hybrid (default)** | **93.3%** | **90.7%** | **0.943** | 1 / 3 |

Keyword search finds all five literal queries but none of the paraphrases. Semantic and hybrid search found a relevant first result for 14 of 15 queries. For "software subscription", the first relevant result was at rank 7. "football match results" returned three low-scoring results.

## 1,000-page mixed PDF and recovery

| Metric | Result |
| --- | --- |
| Pages processed | 1,000 / 1,000 (950 digital, 50 scanned and OCR'd), 0 failed |
| Invoice records | 999 / 999 expected numbers |
| Invoice crossing a page-range boundary | Stored as one record (pages 20–21) |
| Worker killed mid-range | 1 range reclaimed, saved page kept |
| End-to-end time including the kill and restart | 126.2 s |
| Peak memory (evaluator, two workers each holding the embedding model, OCR subprocesses) | 646.8 MiB |

The earlier hash-vector build took 75 s for this benchmark. The extra time comes from embedding about 2,000 passages with a real model. Embedding runs after extraction, so documents reach "completed" before they become semantically searchable.

## Real-world spot check (public sample PDFs, rules only)

Five public sample invoices were run through the same parser, without an LLM. Labels were read off each document by hand. The documents are not stored in this repository.

| Document | Language and layout | Fields found | Wrong values |
| --- | --- | --- | --- |
| [Sliced Invoices sample](https://www.slicedinvoices.com/pdf/wordpress-pdf-invoice-plugin-sample.pdf) | English, two columns | number, date, supplier, customer, subtotal, tax, total (7 of 7 printed; currency is only "$", so it is left empty) | 0 |
| [AWS invoice](https://raw.githubusercontent.com/invoice-x/invoice2data/master/tests/compare/AmazonWebServices.pdf) | English, summary layout | number, date, total. Missed: supplier (an unlabelled heading), customer, tax | 0 |
| [QualityHosting](https://raw.githubusercontent.com/invoice-x/invoice2data/master/tests/compare/QualityHosting.pdf) | German | currency only | 0 |
| [OYO receipt](https://raw.githubusercontent.com/invoice-x/invoice2data/master/tests/compare/oyo.pdf) | English (India), receipt | date only | 0 |
| [Netpresse](https://raw.githubusercontent.com/invoice-x/invoice2data/master/tests/compare/NetpresseInvoice.pdf) | French | date only | 0 |

The first version of the rules picked up wrong values on these documents. On the two-column Sliced sample, the supplier ran into the neighbouring "Order Number 12345". On AWS, the label "Address:" was taken as the customer. Lines are now split at wide column gaps (table rows excluded), and a value that is itself a label is rejected. Both cases have regression tests. The rules read English labels only. German, French and unlabelled layouts need the LLM extractor. Its accuracy on these documents has not been measured.

## Limits of this evaluation

- The corpus is synthetic and generated by this repository. It was used during development: a first run exposed stacked labels separated by blank OCR lines, and that rule was fixed before this run. These numbers are therefore not a held-out test. Real supplier layouts, handwriting and heavily damaged scans need a separate labeled sample.
- LLM extraction accuracy is unmeasured (see above). Its grounding, confidence, retry and fallback behaviour is covered by automated tests with a stub provider.
- Search relevance is judged at the level of business area, with 15 queries. That is enough to compare modes, not to estimate quality on a production workspace.

## Automated tests

All 38 tests pass. Saved output: [test-results.txt](test-results.txt) · [JUnit XML](test-results.xml).

| Area | Tests |
| --- | --- |
| Document processing | Digital PDF, multi-page, partial PDF with page retry, damaged PDF, lease recovery, S3-backed originals |
| OCR | PNG, JPG, multi-frame TIFF; noisy, skewed and low-resolution scans |
| Spreadsheets | Multi-sheet XLSX, XLS, CSV with cell references; unknown headers with and without an LLM |
| AI extraction | Four layouts by rules; side-by-side columns; labels never taken as values; LLM fill-in with quote grounding (the "5.00" inside "55.00" case); confidence levels; disagreement flag; 429/503 retry; JSON-mode fallback; provider outage |
| Validation | Total, line and subtotal arithmetic; duplicates; ambiguous dates; number formats |
| Search | Keyword, semantic with the real model (paraphrases and an unrelated query), hybrid, stale-embedding rebuild, degraded hybrid when the model is unavailable |
| API | Upload, list filters, overview, detail, 404s, 409s, correction validation and audit, comparisons, auth, CORS, health-check host handling |
| Failure scenarios | Empty, mismatched, unsupported and binary uploads; batch limit; password-protected PDF; truncated image; retry of a failed document |
