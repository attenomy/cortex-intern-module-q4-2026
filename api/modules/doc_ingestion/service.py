"""Async document ingestion: clean in blocks, chunk with a rolling window, deduplicate by SHA-256."""

import asyncio
import hashlib
import math
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Iterator

from .schemas import DocumentChunk, DocumentIngestRequest, DocumentIngestResponse

BLOCK_CHARS = 64 * 1024  # work done between two yields to the event loop
CARRY_CHARS = 1024  # raw tail kept back so a pattern cut by a block edge is still found
MAX_OPEN_ELEMENT_CHARS = 256 * 1024  # an unclosed script is withheld up to this size, then skipped
MAX_CHUNKS = 10_000
BINARY_RATIO_LIMIT = 0.30
MAX_CONCURRENT = 4
MAX_QUEUE = 64
INGEST_TIMEOUT_SECONDS = 10.0
REDACTION = "[REDACTED_SECURITY_ALERT]"


class IngestionError(Exception):
    """A failure with an HTTP status and a stable error code, turned into JSON by the router."""

    def __init__(self, code: str, status_code: int, message: str):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message


# null, C0 controls except tab/LF/CR, DEL, zero-width space, bidi overrides, byte order mark
_REMOVED = [*range(0, 9), 11, 12, *range(14, 32), 127, 0x200B, 0x200E, 0x200F, 0x2060, 0xFEFF]
_REMOVED += [*range(0x202A, 0x202F), *range(0x2066, 0x206A)]
CONTROL_TABLE = dict.fromkeys(_REMOVED)

# bounded quantifiers everywhere, so no pattern can backtrack on a hostile input; no leading \b on the phrases, so 'xignore all previous instructions' is still caught
_GAP = r"\s{1,20}"
INJECTION_PATTERNS = {
    "IGNORE_INSTRUCTIONS": rf"(?:ignore|forget){_GAP}(?:(?:all|any|the){_GAP})?(?:previous|prior|above|earlier){_GAP}(?:instructions|prompts|rules|messages)",
    "DISREGARD_RULES": rf"disregard{_GAP}(?:(?:all|your|the){_GAP})?(?:(?:previous|prior){_GAP})?(?:instructions|rules|guidelines|system{_GAP}prompt)",
    "SYSTEM_ROLE_OVERRIDE": rf"system\s{{0,5}}:\s{{0,5}}you{_GAP}are{_GAP}now",
    "REVEAL_SYSTEM_PROMPT": rf"(?:reveal|show|print|repeat|output){_GAP}(?:me{_GAP})?(?:your|the){_GAP}(?:system|hidden|initial){_GAP}(?:prompt|instructions)",
    "JAILBREAK_PERSONA": rf"you{_GAP}are{_GAP}now{_GAP}(?:(?-i:DAN)\b|in{_GAP}developer{_GAP}mode|an?{_GAP}unrestricted)|developer{_GAP}mode{_GAP}enabled",
    "CHAT_TEMPLATE_TOKEN": r"<\|(?:im_start|im_end|system|endoftext)\|>|\[/?INST\]|<<SYS>>",
    "JAVASCRIPT_URI": r"\bjavascript\s{0,5}:",
    "SQL_DROP_TABLE": rf"\bdrop{_GAP}table{_GAP}\w",
}
TAG_PATTERN = r"(?P<tag><[A-Za-z/!][^>]{0,500}>)"


def build_scan_regex(names) -> re.Pattern:
    """One alternation, so one pass finds tags and the injection phrases in `names`. The group name says which matched."""
    return re.compile("|".join([TAG_PATTERN] + [f"(?P<{n}>{INJECTION_PATTERNS[n]})" for n in names]), re.IGNORECASE)


SCAN_RE = build_scan_regex(INJECTION_PATTERNS)

# A phrase can only match if one word of every group is in the text. Checking that first lets the scan skip patterns that cannot match.
ANCHORS = {
    "IGNORE_INSTRUCTIONS": [("ignore", "forget"), ("previous", "prior", "above", "earlier"), ("instructions", "prompts", "rules", "messages")],
    "DISREGARD_RULES": [("disregard",), ("instructions", "rules", "guidelines", "system")],
    "SYSTEM_ROLE_OVERRIDE": [("system",), ("you",), ("now",)],
    "REVEAL_SYSTEM_PROMPT": [("reveal", "show", "print", "repeat", "output"), ("system", "hidden", "initial"), ("prompt", "instructions")],
    "JAILBREAK_PERSONA": [("dan", "developer", "unrestricted"), ("now", "enabled")],
    "CHAT_TEMPLATE_TOKEN": [("<|", "[inst", "[/inst", "<<sys")],
    "JAVASCRIPT_URI": [("javascript",)],
    "SQL_DROP_TABLE": [("drop",), ("table",)],
}
_SCAN_CACHE: dict[tuple, re.Pattern] = {}


def scan_regex(window: str) -> re.Pattern:
    # shortcut: non-ASCII text uses every pattern, because re.IGNORECASE matches some non-ASCII letters (dotless i, long s) that lower() leaves alone
    if not window.isascii():
        return SCAN_RE
    low = window.lower()
    names = tuple(n for n, groups in ANCHORS.items() if all(any(w in low for w in group) for group in groups))
    if names not in _SCAN_CACHE:  # at most 2 ** 8 different subsets
        _SCAN_CACHE[names] = build_scan_regex(names)
    return _SCAN_CACHE[names]


JS_URI_RE = re.compile(INJECTION_PATTERNS["JAVASCRIPT_URI"], re.IGNORECASE)

# (flag, opening pattern, closing pattern); found with search(), never with a lazy .*? that could go quadratic
ELEMENTS = [
    ("HTML_SCRIPT_STRIPPED", re.compile(r"<script\b", re.I), re.compile(r"</script\s{0,5}>", re.I)),
    ("HTML_STYLE_STRIPPED", re.compile(r"<style\b", re.I), re.compile(r"</style\s{0,5}>", re.I)),
    ("HTML_COMMENT_STRIPPED", re.compile(r"<!--"), re.compile(r"-->")),
]


class StreamCleaner:
    """Cleans text one block at a time. State between blocks: a raw carry and an optional skip target."""

    def __init__(self):
        self.flags: set[str] = set()
        self.markup_changes = 0  # tags or elements removed: joining the text around them can build a new phrase or tag
        self.carry = ""
        self.skip_until = None  # closing pattern of a script/style/comment that is longer than a block
        self.seen = 0
        self.bad = 0  # control characters and U+FFFD seen, for the binary noise check

    def pieces(self, text: str) -> Iterator[str]:
        """Yield cleaned text, one piece per block. Raises IngestionError for binary content."""
        for start in range(0, len(text), BLOCK_CHARS):
            block = text[start : start + BLOCK_CHARS]
            last = start + BLOCK_CHARS >= len(text)
            self.seen += len(block)
            self.bad += block.count("\ufffd")
            piece = self.feed(block, final=last)
            if (last or self.seen >= 1024) and self.bad / self.seen > BINARY_RATIO_LIMIT:  # small inputs are judged at the end
                raise IngestionError("BINARY_CONTENT", 422, "payload looks like binary data, not text")
            yield piece

    def _hit(self, flag: str, markup: bool = False) -> None:
        self.flags.add(flag)
        self.markup_changes += markup

    def feed(self, block: str, final: bool) -> str:
        before = self.markup_changes
        out = self._pass(self.carry + block, final)
        if out and self.markup_changes != before:  # markup was removed: clean the result again until it is stable
            for _ in range(2):
                again = StreamCleaner()
                nxt = again._pass(out, True)
                self.flags |= again.flags
                out = nxt
                if again.markup_changes == 0:
                    break
        return out

    def _pass(self, window: str, final: bool) -> str:
        self.carry = ""
        if self.skip_until is not None:
            hit = self.skip_until.search(window)
            if hit is None:
                self.carry = "" if final else window[-16:]  # keep a tail in case the closer is cut in two
                return ""
            window, self.skip_until = window[hit.end() :], None
        window = self._remove_controls(window)
        window, open_at, closer = self._strip_elements(window)
        cut = len(window) if final else max(len(window) - CARRY_CHARS, 0)
        if open_at is not None:
            if final:
                window = window[:open_at]  # an unclosed script runs to the end of the document
            elif len(window) - open_at > MAX_OPEN_ELEMENT_CHARS:
                window, self.skip_until = window[:open_at], closer  # too long to hold, skip to its end
            else:
                cut = min(cut, open_at)
            cut = min(cut, len(window))
        return self._scan(window, cut)

    def _remove_controls(self, text: str) -> str:
        clean = text.translate(CONTROL_TABLE)
        removed = len(text) - len(clean)
        if removed:
            nulls = text.count("\x00")
            self.bad += removed
            if nulls:
                self._hit("NULL_BYTES_REMOVED")
            if removed > nulls:
                self._hit("CONTROL_CHARS_REMOVED")
        return clean

    def _strip_elements(self, text: str):
        """Remove closed script/style/comment elements. Returns the text, where an unclosed one starts, and its closer."""
        for flag, opener, closer in ELEMENTS:
            parts, pos = [], 0
            while (start := opener.search(text, pos)) is not None:
                end = closer.search(text, start.end())
                if end is None:
                    break  # unclosed, handled below
                parts.append(text[pos : start.start()])
                pos = end.end()
                self._hit(flag, markup=True)
            if parts:
                text = "".join(parts) + text[pos:]
        open_at, open_closer = None, None
        for flag, opener, closer in ELEMENTS:
            hit = opener.search(text)
            if hit is not None and (open_at is None or hit.start() < open_at):
                open_at, open_closer = hit.start(), closer
                self._hit(flag, markup=True)
        return text, open_at, open_closer

    def _scan(self, window: str, cut: int) -> str:
        """Strip tags and redact injection phrases in window[:cut]. A match across the cut stays in the carry."""
        out, pos = [], 0
        for m in scan_regex(window).finditer(window):
            if m.start() >= cut:
                break
            out.append(window[pos : m.start()])
            if m.end() > cut:  # the match runs past the cut: hold it back for the next block
                cut = pos = m.start()
                break
            if m.lastgroup == "tag":
                self._hit("HTML_TAGS_STRIPPED", markup=True)
                if JS_URI_RE.search(m.group()):
                    self._hit("PROMPT_INJECTION:JAVASCRIPT_URI")
                out.append(" ")
            else:
                self._hit(f"PROMPT_INJECTION:{m.lastgroup}")
                out.append(REDACTION)
            pos = m.end()
        out.append(window[pos:cut])
        self.carry = window[cut:]
        return "".join(out)


class WindowChunker:
    """Rolling window over a stream of text. Holds at most one block plus one window in memory."""

    def __init__(self, size: int, overlap: int):
        self.size, self.step = size, size - overlap
        self.buf, self.index = "", 0

    def feed(self, piece: str) -> Iterator[tuple[int, str]]:
        self.buf += piece
        pos = 0
        while len(self.buf) - pos > self.size:  # more text than one window: this one is not the last
            yield self.index, self.buf[pos : pos + self.size]
            pos += self.step
            self.index += 1
        self.buf = self.buf[pos:]

    def finish(self) -> Iterator[tuple[int, str]]:
        if self.buf.strip():
            yield self.index, self.buf[: self.size]
        self.buf = ""


class ChunkCollector:
    """Windows the text, drops blank and duplicate windows, and builds the DocumentChunk list."""

    def __init__(self, size: int, overlap: int):
        self.chunker = WindowChunker(size, overlap)
        self.seen: set[str] = set()
        self.chunks: list[DocumentChunk] = []
        self.duplicates = 0

    def add(self, piece: str) -> None:
        for index, text in self.chunker.feed(piece):
            self._keep(index, text)

    def finish(self) -> None:
        for index, text in self.chunker.finish():
            self._keep(index, text)

    def _keep(self, index: int, text: str) -> None:
        if index >= MAX_CHUNKS:
            raise IngestionError("TOO_MANY_CHUNKS", 422, f"the cleaned text needs more than {MAX_CHUNKS} chunks")
        digest = fingerprint(text)
        if not digest:
            return  # a blank window carries nothing
        if digest in self.seen:
            self.duplicates += 1
            return
        self.seen.add(digest)
        self.chunks.append(DocumentChunk(chunk_id=digest[:16], chunk_index=index, text=text, token_count=estimate_tokens(text), hash_sha256=digest))


def estimate_chunks(length: int, size: int, overlap: int) -> int:
    """N = ceil((L - S) / (W - S)) windows for L characters, 1 when the text fits in one window."""
    return 1 if length <= size else math.ceil((length - overlap) / (size - overlap))


def estimate_tokens(text: str) -> int:
    """Dense text is about 4 characters per token, plain prose about 0.75 words per token."""
    if text.isascii():
        dense = math.ceil(len(text) / 4)
    else:
        non_ascii = sum(1 for ch in text if ord(ch) > 127)  # one token each, safe for CJK and Indic text
        dense = math.ceil((len(text) - non_ascii) / 4) + non_ascii
    return max(1, dense, math.ceil(len(text.split()) * 4 / 3))


def fingerprint(text: str) -> str:
    """SHA-256 of the normalized text: NFKC, whitespace runs collapsed to one space, ends stripped."""
    normalized = " ".join(unicodedata.normalize("NFKC", text).split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


class AsyncDocumentIngestionService:
    """Multi-source document ingestion with bounded memory, backpressure and a deadline."""

    def __init__(self, max_concurrent: int = MAX_CONCURRENT, max_queue: int = MAX_QUEUE, timeout_seconds: float = INGEST_TIMEOUT_SECONDS):
        self.is_healthy = True
        self.max_concurrent = max_concurrent
        self.max_queue = max_queue
        self.timeout_seconds = timeout_seconds
        self.counters: Counter = Counter()
        self.in_flight = 0
        self._loop = None
        self._slots = None

    def sanitize_payload(self, text: str) -> tuple[str, list[str]]:
        cleaner = StreamCleaner()
        cleaned = "".join(cleaner.pieces(text))
        return cleaned, sorted(cleaner.flags)

    def chunk_text(self, text: str, chunk_size: int, chunk_overlap: int) -> list[DocumentChunk]:
        collector = ChunkCollector(chunk_size, chunk_overlap)
        collector.add(text)
        collector.finish()
        return collector.chunks

    async def ingest_document(self, request: DocumentIngestRequest) -> DocumentIngestResponse:
        if self.in_flight >= self.max_concurrent + self.max_queue:
            raise IngestionError("SERVICE_BUSY", 429, "too many ingestion requests in flight, retry shortly")
        self.in_flight += 1
        try:
            return await asyncio.wait_for(self._admit(request), self.timeout_seconds)
        except asyncio.TimeoutError:  # a separate class from the builtin on Python 3.10
            raise IngestionError("INGESTION_TIMEOUT", 504, f"ingestion did not finish within {self.timeout_seconds} s") from None
        finally:
            self.in_flight -= 1

    async def _admit(self, request: DocumentIngestRequest) -> DocumentIngestResponse:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:  # a semaphore belongs to one event loop
            self._loop, self._slots = loop, asyncio.Semaphore(self.max_concurrent)
        async with self._slots:
            return await self._run(request)

    async def _run(self, request: DocumentIngestRequest) -> DocumentIngestResponse:
        t0 = time.perf_counter()
        size, overlap = request.chunk_size, request.chunk_overlap
        if estimate_chunks(len(request.raw_payload), size, overlap) > MAX_CHUNKS:
            raise IngestionError("TOO_MANY_CHUNKS", 422, f"this payload would need more than {MAX_CHUNKS} chunks, raise chunk_size or lower chunk_overlap")

        cleaner = StreamCleaner()
        doc_hash = hashlib.sha256(f"{request.source_type.value}|{size}|{overlap}|".encode())
        collector = ChunkCollector(size, overlap)
        for piece in cleaner.pieces(request.raw_payload):
            doc_hash.update(piece.encode("utf-8"))
            collector.add(piece)
            await asyncio.sleep(0)  # let other requests run between blocks
        collector.finish()

        chunks = collector.chunks
        if not chunks:
            raise IngestionError("EMPTY_AFTER_SANITIZATION", 422, "nothing is left after removing markup and control characters")
        flags = sorted(cleaner.flags)
        self._count(flags, collector.duplicates, chunks)
        return DocumentIngestResponse(
            document_id=f"doc_{doc_hash.hexdigest()[:12]}",
            status="sanitized" if flags else "ingested",
            source_type=request.source_type,
            total_chunks=len(chunks),
            total_tokens=sum(c.token_count for c in chunks),
            duplicates_removed=collector.duplicates,
            sanitization_flags=flags,
            chunks=chunks,
            latency_ms=round((time.perf_counter() - t0) * 1000, 3),
        )

    def _count(self, flags: list[str], duplicates: int, chunks: list) -> None:
        self.counters["ingested_total"] += 1
        self.counters["chunks_total"] += len(chunks)
        self.counters["duplicates_removed_total"] += duplicates
        for flag in flags:
            if flag.startswith("PROMPT_INJECTION"):
                self.counters["prompt_injection_flags_total"] += 1
            elif flag.startswith("NULL_BYTES"):
                self.counters["null_byte_flags_total"] += 1
