# CTX-005: Multi-Source Document Ingestion and Asynchronous Preprocessing

Module: `api/modules/doc_ingestion/`
Endpoints: `POST /api/v1/ingest`, `GET /api/v1/ingest/health`
Branch: `feature/CTX-005-doc-ingestion` -> `staging`
Status: specification for CPO review. Written before the implementation.

## 1. Problem and scope

The baseline module chunks text and applies a few regexes. It does not deduplicate
chunks (it hashes them but never compares the hashes), does not strip HTML or
scripts, does not bound memory, does not limit concurrency, and returns an
unhandled 500 for any unexpected failure.

In scope:

- Plain text, Markdown, web crawl text and text already extracted from PDFs.
- Sanitization: null bytes, control characters, HTML and script stripping,
  prompt injection detection with redaction.
- Sliding window chunking with a SHA-256 fingerprint per chunk and
  deduplication of identical chunks inside one document.
- Hard limits on payload size, chunk count and concurrency (backpressure).
- A structured JSON error for every failure.

Out of scope (decisions for review in section 9):

- Decoding PDF or base64 binaries. A `pdf` source carries text that was already
  extracted, for example by `doc_extractor`. Binary noise is rejected.
- Storing chunks or deduplicating across documents. Deduplication is per request.
- Embeddings, retrieval and any change to other modules.

## 2. Data contracts

### 2.1 Request: `DocumentIngestRequest`

| Field | Type | Rule |
| :--- | :--- | :--- |
| `source_type` | enum `pdf`, `markdown`, `plain_text`, `web_stream` | default `plain_text`. Any other value is a 422. |
| `raw_payload` | string | Required. Not empty, not whitespace only. At most 10 MiB when encoded as UTF-8. Must be encodable as UTF-8 (no lone surrogates). |
| `metadata` | object | Default `{}`. At most 50 keys and 16 KiB when serialized as JSON. Validated, not stored. |
| `priority` | enum `low`, `normal`, `high` | default `normal`. Recorded in the response only. It does not reorder the queue. |
| `chunk_size` | integer | `64 <= chunk_size <= 4096`. Measured in characters. |
| `chunk_overlap` | integer | `0 <= chunk_overlap < chunk_size`. |

The window rule is `0 <= S < W <= 4096` with `W = chunk_size` and `S = chunk_overlap`.
The error message names both numbers, for example
`chunk_overlap (128) must be strictly less than chunk_size (128)`.

### 2.2 Response: `DocumentIngestResponse`

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `document_id` | string | `doc_` plus 12 hex characters of SHA-256 over the source type, window parameters and cleaned text. The same input always gives the same id. |
| `status` | `ingested` or `sanitized` | `sanitized` when any sanitization flag was raised. |
| `source_type` | enum | Echo of the request. |
| `total_chunks` | integer | Number of chunks returned, after deduplication. |
| `total_tokens` | integer | Sum of `token_count` over returned chunks. |
| `duplicates_removed` | integer | Windows dropped because their fingerprint was already seen. |
| `sanitization_flags` | list of string | Stable flag names, see section 4. |
| `chunks` | list of `DocumentChunk` | In window order. |
| `latency_ms` | float | Processing time inside the service. Excludes network and queueing before admission. |

`DocumentChunk`: `chunk_id` (first 16 hex characters of the fingerprint, so it is
deterministic), `chunk_index` (position of the window in the original sequence,
so gaps show where duplicates were dropped), `text`, `token_count`, `hash_sha256`.

### 2.3 Error body

Every failure returns this JSON and no other shape:

```json
{"error": {"code": "PAYLOAD_TOO_LARGE", "message": "...", "details": []}}
```

`details` holds one `{"field": ..., "message": ...}` object per validation problem
and is empty otherwise. An unexpected exception returns `INTERNAL_ERROR` with a
fixed message. Exception text is never sent to the client.

## 3. Mathematical contract

For a cleaned document of `L` characters, window `W` and overlap `S`:

- `step = W - S`
- `N = 1` when `L <= W`, otherwise `N = ceil((L - S) / (W - S))`
- Window `i` covers characters `[i * step, i * step + W)`. The last window ends at `L`.
- Fingerprint `H_i = SHA256(normalize(text_i))` where `normalize` applies Unicode NFKC,
  collapses every run of whitespace to one space and strips the ends. The stored
  `text` is not normalized.
- Token estimate for a chunk: `max(ceil(ascii_chars / 4) + non_ascii_chars, ceil(words * 4 / 3))`
  and at least 1. The first term covers dense text, the second covers many short
  words, and each non-ASCII character counts as one token (a safe over-estimate for
  CJK and Indic scripts). It is an estimate, not a tokenizer.

Before any work starts, `N` is computed from the raw length. A request that would
produce more than 10,000 chunks is rejected. This bounds the response size, and
therefore memory, by construction.

## 4. Sanitization rules

Applied in this order, on blocks of 64 KiB with a 1 KiB carry so that a pattern
cut by a block boundary is still found:

1. Remove null bytes, C0 control characters except tab, line feed and carriage
   return, DEL, zero-width characters and bidirectional override characters.
   Flags: `NULL_BYTES_REMOVED`, `CONTROL_CHARS_REMOVED`.
2. Remove `<script>` and `<style>` elements with their content, and HTML comments.
   Flags: `HTML_SCRIPT_STRIPPED`, `HTML_STYLE_STRIPPED`, `HTML_COMMENT_STRIPPED`.
3. Remove remaining HTML tags, keeping the text between them. Flag: `HTML_TAGS_STRIPPED`.
4. Detect prompt injection phrases and replace each with `[REDACTED_SECURITY_ALERT]`.
   Flags: `PROMPT_INJECTION:<NAME>`, for example `PROMPT_INJECTION:IGNORE_INSTRUCTIONS`.
   Names: `IGNORE_INSTRUCTIONS`, `DISREGARD_RULES`, `SYSTEM_ROLE_OVERRIDE`,
   `REVEAL_SYSTEM_PROMPT`, `JAILBREAK_PERSONA`, `CHAT_TEMPLATE_TOKEN`,
   `JAVASCRIPT_URI`, `SQL_DROP_TABLE`.
5. Repeat steps 1 to 4 on the result until it stops changing, at most 3 passes, so
   that `<scr<script>ipt>` cannot rebuild a tag.

Detection is heuristic. It will miss paraphrases and will flag documents that
quote an attack on purpose (for example a security guide). The flag lets the
caller decide. The diagnostic report measures both rates.

## 5. Limits

| Constant | Value | Why |
| :--- | :--- | :--- |
| `MAX_PAYLOAD_BYTES` | 10 MiB | Ticket memory limit per request. |
| `MAX_BODY_BYTES` | 12 MiB | Transport limit, read incrementally. Leaves room for JSON escaping. |
| `MAX_CHUNKS` | 10,000 | Bounds the response and memory. |
| `BLOCK_CHARS` | 65,536 | Work between two yields to the event loop. |
| `MAX_CONCURRENT` | 4 | Requests processed at once. |
| `MAX_QUEUE` | 64 | Requests allowed to wait. More are refused with 429. With `MAX_CONCURRENT` this admits the 50 concurrent requests of the load profile. |
| `INGEST_TIMEOUT_SECONDS` | 10 | Deadline for one request. |
| `BINARY_RATIO_LIMIT` | 0.30 | Share of control or U+FFFD characters above which text is treated as binary. |

## 6. Failure matrix

F01 to F14 are rejected inputs, F15 to F18 are accepted inputs that raise flags,
F19 to F21 are load and fault conditions, and F22 is the framework default. All
rows except F15 to F18 and F22 return the error body from section 2.3.

| ID | Condition | Status | Code |
| :--- | :--- | :--- | :--- |
| F01 | Body is not valid JSON | 400 | `INVALID_JSON` |
| F02 | Body bytes are not valid UTF-8 | 400 | `INVALID_ENCODING` |
| F03 | `Content-Type` is not `application/json` | 415 | `UNSUPPORTED_MEDIA_TYPE` |
| F04 | Body larger than 12 MiB (also checked from `Content-Length`) | 413 | `PAYLOAD_TOO_LARGE` |
| F05 | `raw_payload` larger than 10 MiB | 413 | `PAYLOAD_TOO_LARGE` |
| F06 | Missing field, unknown field, wrong type or unknown enum value | 422 | `VALIDATION_ERROR` |
| F07 | `raw_payload` empty or whitespace only | 422 | `VALIDATION_ERROR` |
| F08 | `chunk_overlap >= chunk_size` | 422 | `VALIDATION_ERROR` |
| F09 | `chunk_size` outside 64 to 4096, or negative overlap | 422 | `VALIDATION_ERROR` |
| F10 | `raw_payload` holds a lone surrogate (not encodable as UTF-8) | 422 | `VALIDATION_ERROR` |
| F11 | Metadata over 50 keys or 16 KiB | 422 | `VALIDATION_ERROR` |
| F12 | More than 30 percent control or U+FFFD characters (binary noise, null-byte-only) | 422 | `BINARY_CONTENT` |
| F13 | Nothing left after sanitization (for example only a script element) | 422 | `EMPTY_AFTER_SANITIZATION` |
| F14 | Estimated or actual chunk count above 10,000 | 422 | `TOO_MANY_CHUNKS` |
| F15 | Null bytes or control characters inside real text | 200 | flags `NULL_BYTES_REMOVED`, `CONTROL_CHARS_REMOVED`, status `sanitized` |
| F16 | Script, style or comment elements | 200 | flags `HTML_*_STRIPPED`, status `sanitized` |
| F17 | Prompt injection phrase | 200 | flags `PROMPT_INJECTION:*`, text redacted, status `sanitized` |
| F18 | Duplicate windows | 200 | `duplicates_removed > 0` |
| F19 | Queue full (`MAX_CONCURRENT + MAX_QUEUE` requests in flight) | 429 | `SERVICE_BUSY`, with `Retry-After: 1` |
| F20 | Request not finished within 10 s | 504 | `INGESTION_TIMEOUT` |
| F21 | Unexpected exception | 500 | `INTERNAL_ERROR`, fixed message |
| F22 | Wrong method or unknown path | 405 or 404 | FastAPI default body |

F12 and F13 are separate on purpose: F12 is about the input being binary, F13 is
about a valid document that contained nothing but markup.

## 7. Non-functional targets (verified in `reports/tuning_experiments.md`)

- Median latency under 25 ms and p95 under 50 ms at 50 concurrent requests, on CPU.
- At least 100,000 characters per second of throughput.
- tracemalloc over 5,000 operations: no growth trend and peak under 50 MB.
- Event loop never blocked for longer than one 64 KiB block of work.

## 8. Test plan

At least 12 tests and more than 60 percent of them negative or boundary:
empty, whitespace and null-byte payloads, overlap equal to and above chunk size,
oversized payload at the boundary, non-UTF-8 body, lone surrogate, binary noise,
script tags, prompt injection (including a phrase cut by a block boundary),
duplicate chunks, too many chunks, queue full and timeout.

## 9. Open questions for the CPO

1. Is chunk size measured in characters acceptable, given that `token_count` is an
   estimate? A real tokenizer would add a dependency and CPU time.
2. Should a prompt injection phrase be redacted (current design) or should the whole
   document be rejected?
3. Is per-request deduplication enough, or does ingestion need a shared store?
4. The ticket header names a different assignee from issue 14. The module follows the
   issue body only.
