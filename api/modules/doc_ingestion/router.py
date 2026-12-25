import json
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .schemas import (
    MAX_PAYLOAD_BYTES,
    DocumentIngestRequest,
    DocumentIngestResponse,
    ErrorResponse,
    payload_size_bytes,
)
from .service import AsyncDocumentIngestionService, IngestionError

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 12 * 1024 * 1024  # transport limit, a little above the payload limit to allow for JSON escaping

router = APIRouter(prefix="", tags=["Document Ingestion"])
_service_instance = AsyncDocumentIngestionService()

ERROR_RESPONSES = {code: {"model": ErrorResponse} for code in (400, 413, 415, 422, 429, 500, 504)}


def get_ingestion_service() -> AsyncDocumentIngestionService:
    return _service_instance


def error_response(status: int, code: str, message: str, details: list | None = None, headers: dict | None = None) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "details": details or []}}
    return JSONResponse(status_code=status, content=body, headers=headers)


async def read_body(request: Request) -> bytes:
    """Read the body piece by piece and stop as soon as it is over the limit, so memory stays bounded."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise IngestionError("PAYLOAD_TOO_LARGE", 413, f"request body is larger than {MAX_BODY_BYTES} bytes")
    parts, total = [], 0
    async for part in request.stream():
        total += len(part)
        if total > MAX_BODY_BYTES:
            raise IngestionError("PAYLOAD_TOO_LARGE", 413, f"request body is larger than {MAX_BODY_BYTES} bytes")
        parts.append(part)
    return b"".join(parts)


def parse_request(body: bytes) -> DocumentIngestRequest:
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise IngestionError("INVALID_ENCODING", 400, "request body is not valid UTF-8") from None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        raise IngestionError("INVALID_JSON", 400, "request body is not valid JSON") from None
    if not isinstance(data, dict):
        raise IngestionError("VALIDATION_ERROR", 422, "request body must be a JSON object")
    payload = data.get("raw_payload")
    if isinstance(payload, str):
        try:
            too_large = payload_size_bytes(payload) > MAX_PAYLOAD_BYTES
        except ValueError:
            too_large = False  # the schema reports the encoding problem
        if too_large:
            raise IngestionError("PAYLOAD_TOO_LARGE", 413, f"raw_payload is larger than {MAX_PAYLOAD_BYTES} bytes")
    try:
        return DocumentIngestRequest.model_validate(data)
    except ValidationError as exc:
        details = [
            {"field": ".".join(str(p) for p in e["loc"]) or "body", "message": e["msg"].removeprefix("Value error, ")}
            for e in exc.errors()
        ]
        raise IngestionError("VALIDATION_ERROR", 422, "request validation failed: " + "; ".join(f"{d['field']}: {d['message']}" for d in details)) from None


@router.post("/ingest", response_model=DocumentIngestResponse, responses=ERROR_RESPONSES)
async def ingest_document(request: Request, service: AsyncDocumentIngestionService = Depends(get_ingestion_service)):
    """Body: JSON matching DocumentIngestRequest (see FEATURE_SPEC.md). It is parsed by hand so that every error has one JSON shape."""
    try:
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise IngestionError("UNSUPPORTED_MEDIA_TYPE", 415, "Content-Type must be application/json")
        ingest_request = parse_request(await read_body(request))
        return await service.ingest_document(ingest_request)
    except IngestionError as exc:
        service.counters[f"rejected_{exc.code.lower()}_total"] += 1
        headers = {"Retry-After": "1"} if exc.status_code == 429 else None
        return error_response(exc.status_code, exc.code, exc.message, headers=headers)
    except Exception:
        logger.exception("unexpected failure in document ingestion")
        return error_response(500, "INTERNAL_ERROR", "internal error while ingesting the document")


@router.get("/ingest/health")
async def ingestion_health(service: AsyncDocumentIngestionService = Depends(get_ingestion_service)):
    return {
        "status": "healthy" if service.is_healthy else "degraded",
        "module": "doc_ingestion",
        "service": "AsyncDocumentIngestionService",
        "in_flight": service.in_flight,
        "counters": dict(service.counters),
    }
