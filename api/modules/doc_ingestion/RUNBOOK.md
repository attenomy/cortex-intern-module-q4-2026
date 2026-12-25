# CTX-005 Document Ingestion Runbook

Module: `api/modules/doc_ingestion/`
Endpoints: `POST /api/v1/ingest`, `GET /api/v1/ingest/health`
Contracts and failure matrix: `FEATURE_SPEC.md`. Measurements: `reports/`.

## 1. Run and test

Run these from the repository root, the same way CI does.

```bash
ruff check api/
pytest --cov=api/modules --cov-report=term-missing -rs
```

Only this module (the `-c` flag makes pytest use the root `pytest.ini`, which puts `api/` on the path):

```bash
pytest -c pytest.ini api/modules/doc_ingestion
```

Regenerate the reports (about 2 minutes for the first, 1 minute for the second):

```bash
python api/modules/doc_ingestion/scripts/tuning_experiments.py
python api/modules/doc_ingestion/scripts/diagnostic_analysis.py
```

The load test starts uvicorn from `scripts/load_app.py`, which mounts only this router. It uses `taskset`, so it needs Linux and at least 4 cores for the 3 process run.

Serve it with the rest of the API:

```bash
cd api && uvicorn main:app --port 8000
```

## 2. Supported inputs

The request is always JSON with `Content-Type: application/json`. `source_type` says what the text in `raw_payload` came from.

| `source_type` | Text that is expected | Notes |
| :--- | :--- | :--- |
| `plain_text` | `text/plain` | Default. |
| `markdown` | `text/markdown` | Tags such as `<br>` are stripped. A placeholder such as `<slug>` is also stripped (see the diagnostic report, section 2). |
| `web_stream` | `text/html` crawl output or a text stream | Script, style and comment elements are removed with their content, the other tags are removed and their text is kept. |
| `pdf` | Text already extracted from a PDF | Raw PDF bytes and base64 are not decoded. They fail the binary check (422 `BINARY_CONTENT`). |

All text must be valid UTF-8. Limits: 10 MiB of payload, 12 MiB of body, `chunk_size` 64 to 4096, `chunk_overlap` below `chunk_size`, at most 10,000 chunks.

## 3. Concurrency and sizing

- There is no thread pool. The service is a coroutine on the event loop. Cleaning is Python regex work that holds the GIL, so threads would not run it in parallel and a thread would not stop a long regex call from blocking the loop. Instead the work is cut into 64 KiB blocks and the service yields to the loop between blocks.
- `MAX_CONCURRENT` (4) requests are processed at once and `MAX_QUEUE` (64) more may wait. The next one gets 429 with `Retry-After: 1`. Both are constructor arguments of `AsyncDocumentIngestionService`.
- A request has a 10 second deadline and then returns 504.
- To use more cores, run more processes, not more threads. Rule of thumb: one process per core, minus one core for the reverse proxy. In `reports/tuning_experiments.md` section 3, three single-core processes behind an even connection spread gave about 2 to 3 times the request rate of one process. Counters and the semaphore are per process.
- CPU cost is about 3 to 4 ms for an 8,000-character document, about 0.4 ms per 1,000 characters. A single process therefore tops out near 230 to 290 such requests per second in the load test. Capacity in requests per second is roughly the number of processes times 250.
- Memory: the service itself needs very little (under 1 MB on top of the request in the measurements). The router holds the request body (up to 12 MiB), the decoded JSON text and the payload text at the same time, so budget about 35 MiB for each simultaneous maximum-size upload.

Known gap: the body is read and parsed before the service decides whether to admit the request, so `MAX_QUEUE` does not limit how many large uploads are being read at once. Limit that at the reverse proxy (for example `client_max_body_size 12m` and a per-client connection limit).

## 4. Metrics

The service keeps in-process counters, shown under `counters` in `GET /api/v1/ingest/health`. The module does not export Prometheus text itself: `telemetry_obs` owns `/metrics` and was not changed. These are the counters and the names to use when they are wired in.

| Health counter | Prometheus name | Meaning |
| :--- | :--- | :--- |
| `ingested_total` | `cortex_ingest_documents_total` | Documents ingested successfully. |
| `chunks_total` | `cortex_ingest_chunks_total` | Chunks returned. |
| `duplicates_removed_total` | `cortex_ingest_duplicate_chunks_total` | Windows dropped as duplicates. |
| `prompt_injection_flags_total` | `cortex_ingest_injection_flags_total` | Injection flags raised (one per flag name per document). |
| `null_byte_flags_total` | `cortex_ingest_null_byte_documents_total` | Documents that contained null bytes. |
| `rejected_<code>_total` | `cortex_ingest_rejected_total{code="..."}` | Rejections by error code, for example `rejected_service_busy_total`. |

Latency is in the `latency_ms` field of every response and should be exported as a histogram.

## 5. Security alert thresholds

These are starting values. There is no production traffic to tune them on. The only baseline is the repo's own documentation, where 0.6 percent of paragraphs raised an injection flag (diagnostic report, section 2.1).

| Signal | Warn | Page | What it means |
| :--- | :--- | :--- | :--- |
| Share of documents with an injection flag, 15 minute window | above 5 percent | above 20 percent | A source is feeding adversarial text, or a security document is being ingested. Look at the `source_type` and the metadata of the sender. |
| `BINARY_CONTENT` rejections | above 10 per minute | above 100 per minute | A client is sending files that are not text. |
| Documents with null bytes | any in 15 minutes (info) | above 1 percent | Usually a broken crawler or an encoding fault. |
| `PAYLOAD_TOO_LARGE` | above 5 per minute | | Client ignores the 10 MiB limit. |
| `SERVICE_BUSY` (429) | any for 5 minutes | above 5 percent of requests for 5 minutes | Out of capacity. Add processes. |
| `INGESTION_TIMEOUT` (504) | any | above 0.1 percent | Very large or hostile input. Check the request sizes. |
| Service latency p95 | above 50 ms | above 100 ms | Over the target (the SLA is about service time, see the tuning report). |
| `INTERNAL_ERROR` (500) | any | above 0.1 percent | A bug. The server log has the traceback, the client does not. |

## 6. Troubleshooting

| Symptom | Check |
| :--- | :--- |
| 413 on a payload that is under 10 MiB | The body limit is 12 MiB and JSON escaping (`\n`, `\u0000`) makes the body larger than the text. Send smaller documents. |
| 422 `TOO_MANY_CHUNKS` | Raise `chunk_size` or lower `chunk_overlap`. The count is `ceil((L - S) / (W - S))`. |
| 422 `EMPTY_AFTER_SANITIZATION` | The document held only markup, comments or control characters. |
| 422 `BINARY_CONTENT` | More than 30 percent of the characters are control characters or U+FFFD. Check how the text was decoded before it was sent. |
| Text is missing from a chunk | Look at `sanitization_flags`. A tag such as `<slug>` or a phrase that matched an injection pattern was removed. |
| A quoted attack phrase is redacted | Expected. The pattern cannot tell a quotation from an attack. |
| Fewer chunks than expected | `duplicates_removed` counts windows with the same normalized text. |
| 429 under load | Raise the number of processes, or raise `MAX_QUEUE` if the clients can wait. |
| 500 `INTERNAL_ERROR` | Find the `unexpected failure in document ingestion` line in the server log. |

## 7. Known limits

- Detection is pattern based. Paraphrases, other languages, leetspeak, homoglyphs and encoded text are not caught (diagnostic report, section 3).
- Cuts are at fixed character offsets, so about 60 percent of chunks start or end in the middle of a word (diagnostic report, section 1).
- `chunk_size` is in characters. `token_count` is an estimate, not a tokenizer count.
- Deduplication is per request. There is no cross-document store.
- Measured p95 at 50 concurrent requests is far above 50 ms end to end on this hardware, because of queueing (tuning report, section 3).
