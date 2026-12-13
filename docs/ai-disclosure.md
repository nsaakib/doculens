# AI disclosure

OpenAI Codex assisted with architecture, implementation, tests, evaluation tooling, documentation, and preparation of the browser walkthrough. The supplied dashboard reference and workflow diagram informed the implementation.

DocuLens supports an optional LLM provider for extracting structured invoice fields. The exact application prompt is [invoice_prompt.txt](../doculens/invoice_prompt.txt). Requests are limited to invoice fragments and the response is checked against source line evidence and normalized field types. Unsupported values are discarded. Local rules handle common layouts when a provider is unavailable, and uncertain or missing values enter the review workflow.

The automated test suite exercises the LLM request and response path using a controlled provider fixture. The reported extraction evaluation uses the keyless local path with real OCR. It gives observed results for the tested fixtures and its configured extraction mode.
