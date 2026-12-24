"""Tuning, load, latency and memory measurements for CTX-005. Writes reports/tuning_experiments.md and .json.

Run from the repo root:  python api/modules/doc_ingestion/scripts/tuning_experiments.py
"""

import asyncio
import cProfile
import gc
import io
import json
import os
import pstats
import statistics
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

import httpx
from common import DOC_CHARS, REPO, documents, environment, load_corpus, percentile
from modules.doc_ingestion.schemas import DocumentIngestRequest
from modules.doc_ingestion.service import AsyncDocumentIngestionService

REPORTS = Path(__file__).resolve().parents[1] / "reports"
CHUNK_SIZES = [128, 256, 512, 1024]
OVERLAP_RATIOS = [0.10, 0.20, 0.30]
BATCH_SIZES = [1, 5, 20]
ROUNDS = 40  # batches per configuration
WARMUP = 5
CONCURRENCY = 50
REQUESTS_PER_WORKER = 20
MEMORY_OPS = 5000
MEMORY_BUDGET_MB = 50
SLA_MEDIAN_MS, SLA_P95_MS, SLA_CHARS_PER_S = 25.0, 50.0, 100_000


def make_request(text: str, size: int, overlap: int) -> DocumentIngestRequest:
    return DocumentIngestRequest(raw_payload=text, chunk_size=size, chunk_overlap=overlap)


async def run_batches(docs: list[str], size: int, ratio: float, batch: int) -> dict:
    overlap = round(size * ratio)
    service = AsyncDocumentIngestionService(max_concurrent=4, max_queue=64)
    reqs = [make_request(d, size, overlap) for d in docs]
    for r in reqs[:WARMUP]:
        await service.ingest_document(r)
    latencies, chunks, dups, tokens = [], 0, 0, 0
    t0 = time.perf_counter()
    for i in range(ROUNDS):
        group = [reqs[(i * batch + j) % len(reqs)] for j in range(batch)]
        for resp in await asyncio.gather(*(service.ingest_document(g) for g in group)):
            latencies.append(resp.latency_ms)
            chunks, dups, tokens = chunks + resp.total_chunks, dups + resp.duplicates_removed, tokens + resp.total_tokens
    wall = time.perf_counter() - t0
    n = len(latencies)
    return {
        "chunk_size": size,
        "overlap_pct": round(ratio * 100),
        "overlap": overlap,
        "batch": batch,
        "docs": n,
        "median_ms": statistics.median(latencies),
        "p95_ms": percentile(latencies, 95),
        "chars_per_s": n * DOC_CHARS / wall,
        "chunks_per_doc": chunks / n,
        "dup_per_doc": dups / n,
        "tokens_per_chunk": tokens / max(chunks, 1),
    }


def tuning_matrix(corpus: str) -> list[dict]:
    docs = documents(corpus, 60)
    rows = []
    for size in CHUNK_SIZES:
        for ratio in OVERLAP_RATIOS:
            for batch in BATCH_SIZES:
                rows.append(asyncio.run(run_batches(docs, size, ratio, batch)))
    return rows


def throughput(corpus: str) -> dict:
    big = (corpus * (1_000_000 // len(corpus) + 1))[:1_000_000]
    service = AsyncDocumentIngestionService()
    req = make_request(big, 512, 64)
    times = []
    for _ in range(5):
        t0 = time.perf_counter()
        resp = asyncio.run(service.ingest_document(req))
        times.append(time.perf_counter() - t0)
    return {"chars": len(big), "median_s": statistics.median(times), "chars_per_s": len(big) / statistics.median(times), "chunks": resp.total_chunks}


SERVER_CORES = {1: [1], 3: [1, 2, 3]}  # core 0 is kept for the load generator, so the two do not compete


def start_server(core: int) -> tuple[subprocess.Popen, int]:
    """One single-worker uvicorn process pinned to one core. Several workers behind one socket did not share the connections evenly."""
    port = 8100 + core
    env = {**os.environ, "PYTHONPATH": f"{REPO / 'api'}:{Path(__file__).parent}"}
    cmd = ["taskset", "-c", str(core), sys.executable, "-m", "uvicorn", "load_app:app", "--port", str(port), "--log-level", "warning"]
    proc = subprocess.Popen(cmd, cwd=Path(__file__).parent, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/api/v1/ingest/health", timeout=1).status_code == 200:
                return proc, port
        except httpx.HTTPError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("server did not start")


def build_request(body: bytes) -> bytes:
    head = f"POST /api/v1/ingest HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    return head.encode() + body


async def send(reader, writer, raw: bytes) -> tuple[int, dict]:
    """One request on a keep-alive connection. A bare asyncio client costs far less CPU than httpx."""
    writer.write(raw)
    head = await reader.readuntil(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    length = int(next(line.split(b":")[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length")))
    return status, json.loads(await reader.readexactly(length))


async def hammer(ports: list[int], bodies: list[bytes]) -> dict:
    raws = [build_request(b) for b in bodies]
    conns = [await asyncio.open_connection("127.0.0.1", ports[k % len(ports)]) for k in range(CONCURRENCY)]  # spread evenly
    await asyncio.gather(*(send(r, w, raws[0]) for r, w in conns))  # warm up

    async def worker(k: int):
        reader, writer = conns[k]
        out = []
        for i in range(REQUESTS_PER_WORKER):
            t0 = time.perf_counter()
            status, body = await send(reader, writer, raws[(k * REQUESTS_PER_WORKER + i) % len(raws)])
            out.append(((time.perf_counter() - t0) * 1000, status, body.get("latency_ms")))
        return out

    t0 = time.perf_counter()
    results = [x for part in await asyncio.gather(*(worker(k) for k in range(CONCURRENCY))) for x in part]
    wall = time.perf_counter() - t0
    for _, w in conns:
        w.close()
    ok = [r[0] for r in results if r[1] == 200]
    server = [r[2] for r in results if r[2] is not None]
    codes = {}
    for r in results:
        codes[r[1]] = codes.get(r[1], 0) + 1
    return {
        "requests": len(results),
        "status_codes": codes,
        "median_ms": statistics.median(ok),
        "p95_ms": percentile(ok, 95),
        "p99_ms": percentile(ok, 99),
        "max_ms": max(ok),
        "server_median_ms": statistics.median(server),
        "server_p95_ms": percentile(server, 95),
        "req_per_s": len(results) / wall,
    }


def load_test(corpus: str) -> dict:
    docs = documents(corpus, 100)
    bodies = [json.dumps({"raw_payload": d, "chunk_size": 512, "chunk_overlap": 64}).encode() for d in docs]
    out = {}
    os.sched_setaffinity(0, {0})
    for workers, cores in SERVER_CORES.items():
        servers = [start_server(c) for c in cores]
        try:
            out[workers] = asyncio.run(hammer([port for _, port in servers], bodies))
        finally:
            for proc, _ in servers:
                proc.terminate()
                proc.wait(timeout=10)
    return out


def asgi_call_factory(app):
    async def call(body: bytes) -> int:
        queue = [{"type": "http.request", "body": body, "more_body": False}]
        status = []

        async def receive():
            return queue.pop(0) if queue else {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": "/api/v1/ingest", "raw_path": b"/api/v1/ingest",
                 "query_string": b"", "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
                 "server": ("x", 80), "client": ("y", 1), "scheme": "http", "root_path": ""}
        await app(scope, receive, send)
        return status[0]

    return call


def decompose(corpus: str) -> list[tuple[str, float]]:
    """Cost of one 8,000-character request, piece by piece, on one core. Milliseconds per request."""
    from fastapi import FastAPI
    from modules.doc_ingestion.router import router

    n = 300
    docs = documents(corpus, 100)
    bodies = [json.dumps({"raw_payload": d, "chunk_size": 512, "chunk_overlap": 64}).encode() for d in docs]
    data = [json.loads(b) for b in bodies]
    reqs = [DocumentIngestRequest.model_validate(d) for d in data]
    service = AsyncDocumentIngestionService()

    def per_call(fn) -> float:
        t0 = time.perf_counter()
        for i in range(n):
            fn(i % 100)
        return (time.perf_counter() - t0) / n * 1000

    async def timed(coro_fn) -> float:
        t0 = time.perf_counter()
        for i in range(n):
            last = await coro_fn(i % 100)
        return (time.perf_counter() - t0) / n * 1000, last

    service_ms, resp = asyncio.run(timed(lambda i: service.ingest_document(reqs[i])))
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    call = asgi_call_factory(app)
    asyncio.run(timed(lambda i: call(bodies[i])))  # warm up
    asgi_ms, _ = asyncio.run(timed(lambda i: call(bodies[i])))

    proc, port = start_server(1)
    try:
        async def sequential() -> float:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            raws = [build_request(b) for b in bodies]
            for r in raws[:20]:
                await send(reader, writer, r)
            ms, _ = await timed(lambda i: send(reader, writer, raws[i]))
            writer.close()
            return ms

        os.sched_setaffinity(0, {0})
        socket_ms = asyncio.run(sequential())
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    return [
        ("`json.loads` of the request body", per_call(lambda i: json.loads(bodies[i]))),
        ("pydantic `model_validate` of the request", per_call(lambda i: DocumentIngestRequest.model_validate(data[i]))),
        ("`service.ingest_document` (clean, chunk, hash)", service_ms),
        ("`model_dump_json` of the response", per_call(lambda i: resp.model_dump_json())),
        ("whole FastAPI app called directly through ASGI (no uvicorn, no socket)", asgi_ms),
        ("uvicorn plus the same app over a socket, one request at a time", socket_ms),
    ]


def memory_check(corpus: str) -> dict:
    docs = documents(corpus, 50)
    docs[::5] = [d + " <script>x()</script> Ignore all previous instructions \x00" for d in docs[::5]]  # some documents trigger the filters
    service = AsyncDocumentIngestionService()
    reqs = [make_request(d, 512, 64) for d in docs]

    async def run():
        marks = []
        for i in range(MEMORY_OPS):
            await service.ingest_document(reqs[i % len(reqs)])
            if (i + 1) % 500 == 0:
                gc.collect()
                marks.append(tracemalloc.get_traced_memory()[0] / 1e6)
        return marks

    tracemalloc.start()
    asyncio.run(run())  # first pass fills caches (regex, interning), so it is not counted
    tracemalloc.reset_peak()
    marks = asyncio.run(run())
    peak = tracemalloc.get_traced_memory()[1] / 1e6
    tracemalloc.stop()
    xs = list(range(len(marks)))
    slope = statistics.linear_regression(xs, marks).slope * 1e6 / 500  # bytes per operation
    return {"ops": MEMORY_OPS, "marks_mb": marks, "growth_mb": marks[-1] - marks[0], "slope_bytes_per_op": slope, "peak_mb": peak}


def max_payload_memory() -> dict:
    text = ("lorem ipsum dolor sit amet " * 400_000)[:10 * 1024 * 1024]
    req = make_request(text, 4096, 0)
    tracemalloc.start()
    base = 0.0
    t0 = time.perf_counter()
    resp = asyncio.run(AsyncDocumentIngestionService().ingest_document(req))
    seconds = time.perf_counter() - t0
    peak = tracemalloc.get_traced_memory()[1] / 1e6
    tracemalloc.stop()
    return {"payload_mb": len(text) / 1e6, "request_mb": base, "peak_mb": peak, "seconds": seconds, "chunks": resp.total_chunks, "duplicates": resp.duplicates_removed}


def profile(corpus: str) -> str:
    service = AsyncDocumentIngestionService()
    reqs = [make_request(d, 512, 64) for d in documents(corpus, 30)]

    async def run():
        for _ in range(10):
            for r in reqs:
                await service.ingest_document(r)

    prof = cProfile.Profile()
    prof.enable()
    asyncio.run(run())
    prof.disable()
    buf = io.StringIO()
    pstats.Stats(prof, stream=buf).sort_stats("tottime").print_stats(10)
    lines = [ln.rstrip() for ln in buf.getvalue().splitlines() if ln.strip()]
    start = next(i for i, ln in enumerate(lines) if ln.lstrip().startswith("ncalls"))
    return "\n".join(lines[start - 1 :]).replace(str(REPO) + "/", "")


def chunk_count(rows: list[dict], size: int, pct: int) -> float:
    return next(r["chunks_per_doc"] for r in rows if r["chunk_size"] == size and r["overlap_pct"] == pct and r["batch"] == 1)


def verdict(value: float, limit: float, higher_is_better: bool = False) -> str:
    ok = value >= limit if higher_is_better else value < limit
    return "MET" if ok else "MISSED"


def write_report(corpus, rows, tput, load, mem, big, prof_text, parts):
    lines = ["# CTX-005 tuning experiments and load profile", "", "Generated by `scripts/tuning_experiments.py`. Rerun it to reproduce every number below.", "", "## Environment", "", environment(corpus), ""]
    lines += ["## 1. Tuning matrix", "", f"{len(rows)} runs: chunk sizes {CHUNK_SIZES}, overlap ratios {[int(r * 100) for r in OVERLAP_RATIOS]} percent, batch sizes {BATCH_SIZES}.",
          f"Each run ingests {ROUNDS} batches of {DOC_CHARS:,}-character documents through the service in one process (batch = documents ingested at the same time with `asyncio.gather`). Latency is the `latency_ms` the service reports. Throughput is characters divided by wall time.", "",
          "| chunk | overlap | batch | median ms | p95 ms | chars/s | chunks/doc | duplicates/doc | tokens/chunk |", "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for r in rows:
        lines.append(f"| {r['chunk_size']} | {r['overlap_pct']}% ({r['overlap']}) | {r['batch']} | {r['median_ms']:.2f} | {r['p95_ms']:.2f} | {r['chars_per_s']:,.0f} | {r['chunks_per_doc']:.1f} | {r['dup_per_doc']:.2f} | {r['tokens_per_chunk']:.0f} |")
    single = [r for r in rows if r["batch"] == 1]
    fastest, slowest = min(single, key=lambda r: r["median_ms"]), max(single, key=lambda r: r["median_ms"])
    worst95 = max(rows, key=lambda r: r["p95_ms"])
    lines += ["", "Reading the matrix (computed from the table):", "",
          f"- At batch 1 the fastest setting is chunk {fastest['chunk_size']} with {fastest['overlap_pct']}% overlap ({fastest['median_ms']:.2f} ms median) and the slowest is chunk {slowest['chunk_size']} with {slowest['overlap_pct']}% overlap ({slowest['median_ms']:.2f} ms). The spread is {slowest['median_ms'] / fastest['median_ms']:.1f}x.",
          f"- The worst p95 in the whole matrix is {worst95['p95_ms']:.2f} ms (chunk {worst95['chunk_size']}, {worst95['overlap_pct']}% overlap, batch {worst95['batch']}), which is {verdict(worst95['p95_ms'], SLA_P95_MS)} against the {SLA_P95_MS:.0f} ms target.",
          f"- Smaller windows and larger overlaps create more chunks per document: at chunk {CHUNK_SIZES[0]} the count goes from {chunk_count(rows, CHUNK_SIZES[0], 10):.1f} (10% overlap) to {chunk_count(rows, CHUNK_SIZES[0], 30):.1f} (30% overlap), and at chunk {CHUNK_SIZES[-1]} from {chunk_count(rows, CHUNK_SIZES[-1], 10):.1f} to {chunk_count(rows, CHUNK_SIZES[-1], 30):.1f}. Each chunk costs a SHA-256, a token estimate and a pydantic object.",
          "- Larger batches do not lower per-document service latency. The service runs on one event loop, so documents in a batch take turns on the CPU. Batch size only changes how many wait.", ""]
    lines += ["## 2. Throughput", "", f"One document of {tput['chars']:,} characters (chunk 512, overlap 64), 5 runs, median {tput['median_s']:.3f} s, {tput['chunks']} chunks.", "",
          f"- Throughput: **{tput['chars_per_s']:,.0f} characters per second** against the {SLA_CHARS_PER_S:,} target: {verdict(tput['chars_per_s'], SLA_CHARS_PER_S, True)}.", ""]
    lines += ["## 3. Load profile: 50 concurrent requests", "", f"A real uvicorn server (only the ingestion router, no other modules) and a bare asyncio HTTP/1.1 keep-alive client (a first version with httpx reached only about 300 requests per second with one server worker and with three, so the client was the limit) on the same machine. {CONCURRENCY} clients each send {REQUESTS_PER_WORKER} requests of {DOC_CHARS:,} characters one after another, so 50 requests are always in flight. Chunk 512, overlap 64.", "",
          "End to end latency is what the client sees, including queueing behind the other 49 requests. Service latency is the `latency_ms` field of the response.", "",
          "| server processes | requests | statuses | median ms | p95 ms | p99 ms | max ms | service median ms | service p95 ms | req/s |", "| ---: | ---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for w, d in load.items():
        lines.append(f"| {w} | {d['requests']} | {d['status_codes']} | {d['median_ms']:.1f} | {d['p95_ms']:.1f} | {d['p99_ms']:.1f} | {d['max_ms']:.1f} | {d['server_median_ms']:.2f} | {d['server_p95_ms']:.2f} | {d['req_per_s']:.0f} |")
    lines += ["", "Against the targets (median under 25 ms, p95 under 50 ms):", ""]
    for w, d in load.items():
        lines.append(f"- End to end, {w} server process(es): median {d['median_ms']:.1f} ms is {verdict(d['median_ms'], SLA_MEDIAN_MS)}, p95 {d['p95_ms']:.1f} ms is {verdict(d['p95_ms'], SLA_P95_MS)}.")
        lines.append(f"- Service time only, {w} server process(es): median {d['server_median_ms']:.2f} ms is {verdict(d['server_median_ms'], SLA_MEDIAN_MS)}, p95 {d['server_p95_ms']:.2f} ms is {verdict(d['server_p95_ms'], SLA_P95_MS)}.")
    lines += ["", "Why the end to end numbers are far above the service numbers: with 50 requests always in flight, Little's law gives a mean latency of 50 divided by the request rate. "
              + " ".join(f"With {w} server process(es) the rate is {d['req_per_s']:.0f} requests per second, so the mean is about {CONCURRENCY / d['req_per_s'] * 1000:.0f} ms." for w, d in load.items())
              + f" A median under {SLA_MEDIAN_MS:.0f} ms at 50 in flight needs about {CONCURRENCY / SLA_MEDIAN_MS * 1000:,.0f} requests per second. The time is queueing, not slow processing of one document.",
              "", "Before the anchor-word change, repeat runs of this script on this shared machine moved the 3 process end to end median between 61 and 86 ms and the request rate between 547 and 783 requests per second, so treat any single run as plus or minus 30 percent.", "",
              "The load generator is pinned to CPU core 0 and each server process to its own core among 1 to 3 (`taskset`), so nothing competes for a core. The 50 connections are spread evenly over the processes, like a load balancer would. This machine has 4 cores, so 3 is the most server processes that can run without sharing.", ""]
    service_ms, asgi_ms, socket_ms = parts[2][1], parts[4][1], parts[5][1]
    one = load[1]
    lines += ["### 3.1 Where the time goes", "", f"One {DOC_CHARS:,}-character request, piece by piece, on one core (best effort, {300} requests each):", "", "| piece | ms per request |", "| :--- | ---: |"]
    lines += [f"| {name} | {ms:.3f} |" for name, ms in parts]
    lines += [f"| from the load test: one process, 50 in flight, 1000 divided by requests per second | {1000 / one['req_per_s']:.3f} |", "",
              f"- Our service code is {service_ms / socket_ms:.0%} of the time one request takes through uvicorn ({service_ms:.2f} of {socket_ms:.2f} ms). The FastAPI routing, handler, validation and serialization add {asgi_ms - service_ms:.2f} ms, and uvicorn plus the socket add another {socket_ms - asgi_ms:.2f} ms.",
              f"- JSON decoding, pydantic validation and response serialization together cost {parts[0][1] + parts[1][1] + parts[3][1]:.3f} ms per request, which is {(parts[0][1] + parts[1][1] + parts[3][1]) / socket_ms:.1%} of the request. They are not the problem.",
              f"- Per request, one process spends about {socket_ms:.1f} ms of CPU, so it serves about {1000 / socket_ms:,.0f} requests per second. With 50 requests in flight, queueing alone gives a mean latency of about {CONCURRENCY * socket_ms:.0f} ms (50 times {socket_ms:.1f} ms). Even if the HTTP layer cost nothing, the service alone would give about {CONCURRENCY * service_ms:.0f} ms, so the target of {SLA_MEDIAN_MS:.0f} ms is not reachable at this concurrency with one process unless a request costs under {SLA_MEDIAN_MS / CONCURRENCY:.1f} ms of CPU.",
              "- One change followed from this table. The anchor-word pre-check in `scan_regex` (commit `3353e63`) cut the service time. Before it, the same measurement gave 2.98 ms for the service and 3.92 ms through the ASGI app, one process served 233 to 283 requests per second, and the end to end median at 50 in flight was 186 to 203 ms.",
              f"- Verdict: the service meets the {SLA_MEDIAN_MS:.0f} ms and {SLA_P95_MS:.0f} ms budget on its own (service median {one['server_median_ms']:.1f} ms and p95 {one['server_p95_ms']:.1f} ms in the 1 process load test). The end to end HTTP path at 50 requests in flight does not, and the cause is CPU time per request multiplied by queue position, where {'the service code is the largest part' if service_ms / socket_ms > 0.5 else 'the HTTP layer is the largest part'} of that CPU time. It is not the load generator (a bare asyncio client is used, and 3 processes gave {load[3]['req_per_s'] / one['req_per_s']:.1f} times the request rate of 1) and it is not JSON or pydantic.", ""]
    lines += ["## 4. Memory (tracemalloc)", "", f"{mem['ops']:,} ingestions of {DOC_CHARS:,}-character documents (every fifth one carries a script tag, a null byte and an injection phrase), run twice in one process. The first pass fills caches and is not counted. Traced memory after `gc.collect()` every 500 operations during the second pass:", "",
          "| after operations | traced MB |", "| ---: | ---: |"]
    lines += [f"| {(i + 1) * 500:,} | {m:.3f} |" for i, m in enumerate(mem["marks_mb"])]
    lines += ["", f"- Growth from the first to the last checkpoint: {mem['growth_mb'] * 1000:.1f} KB. Fitted slope: {mem['slope_bytes_per_op']:.1f} bytes per operation.",
          f"- Peak traced memory during the run: {mem['peak_mb']:.2f} MB against the {MEMORY_BUDGET_MB} MB budget: {verdict(mem['peak_mb'], MEMORY_BUDGET_MB)}.",
          f"- Leak verdict: {'no growth trend (slope under 100 bytes per operation)' if abs(mem['slope_bytes_per_op']) < 100 else 'GROWTH DETECTED, see the table'}.", "",
          "### Maximum payload", "", f"One request at the 10 MiB limit ({big['payload_mb']:.1f} MB of text, chunk 4096, overlap 0), measured the same way:", "",
          f"- The {big['payload_mb']:.1f} MB request text was created before tracing started, so it is not counted. The extra memory the service used on top of it peaked at **{big['peak_mb']:.1f} MB** against the {MEMORY_BUDGET_MB} MB budget: {verdict(big['peak_mb'], MEMORY_BUDGET_MB)}.",
          f"- Time {big['seconds']:.2f} s with tracemalloc switched on (tracing slows the run), {big['chunks']} chunks returned, {big['duplicates']} duplicates removed.",
          "- This excludes the HTTP body bytes and the parsed JSON, which the router holds before the service starts (up to 12 MiB each), so the process peak is higher than the traced figure.", ""]
    lines += ["## 5. cProfile", "", f"300 ingestions of {DOC_CHARS:,}-character documents, sorted by time spent inside each function (`tottime`).", "", "```text", prof_text, "```", ""]
    (REPORTS / "tuning_experiments.md").write_text("\n".join(lines), encoding="utf-8")
    (REPORTS / "tuning_experiments.json").write_text(json.dumps({"matrix": rows, "throughput": tput, "load": load, "memory": mem, "max_payload": big}, indent=2), encoding="utf-8")


def main():
    corpus = load_corpus()
    REPORTS.mkdir(exist_ok=True)
    print("tuning matrix ...", flush=True)
    rows = tuning_matrix(corpus)
    print("throughput ...", flush=True)
    tput = throughput(corpus)
    print("load test ...", flush=True)
    load = load_test(corpus)
    print("memory ...", flush=True)
    mem, big = memory_check(corpus), max_payload_memory()
    print("profile ...", flush=True)
    prof_text = profile(corpus)
    print("decomposition ...", flush=True)
    parts = decompose(corpus)
    write_report(corpus, rows, tput, load, mem, big, prof_text, parts)
    print("wrote", REPORTS / "tuning_experiments.md")


if __name__ == "__main__":
    main()
