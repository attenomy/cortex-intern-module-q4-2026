import json
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_PAYLOAD_BYTES = 10 * 1024 * 1024  # ticket limit per request
MIN_CHUNK_SIZE = 64
MAX_CHUNK_SIZE = 4096
MAX_METADATA_KEYS = 50
MAX_METADATA_BYTES = 16 * 1024


class IngestionSourceType(str, Enum):
    PDF = "pdf"
    MARKDOWN = "markdown"
    PLAIN_TEXT = "plain_text"
    WEB_STREAM = "web_stream"


class IngestionPriority(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


def payload_size_bytes(text: str) -> int:
    """Size of the text as UTF-8. Raises ValueError for text that cannot be encoded (lone surrogates)."""
    if text.isascii():
        return len(text)  # one byte per character, no copy needed
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValueError("raw_payload is not valid UTF-8 text (lone surrogate character)") from exc


class DocumentChunk(BaseModel):
    chunk_id: str
    chunk_index: int
    text: str
    token_count: int
    hash_sha256: str


class DocumentIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelled field must fail, not fall back to a default

    source_type: IngestionSourceType = Field(default=IngestionSourceType.PLAIN_TEXT, description="Source format of the document")
    raw_payload: str = Field(..., description="Document text, at most 10 MiB as UTF-8")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Tags such as author or source url, at most 50 keys and 16 KiB")
    priority: IngestionPriority = Field(default=IngestionPriority.NORMAL, description="Recorded in the response, does not reorder the queue")
    chunk_size: int = Field(default=512, ge=MIN_CHUNK_SIZE, le=MAX_CHUNK_SIZE, description="Window size W in characters")
    chunk_overlap: int = Field(default=64, ge=0, description="Overlap S in characters, must be below chunk_size")

    @field_validator("raw_payload")
    @classmethod
    def validate_payload(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("raw_payload cannot be empty or whitespace only")
        size = payload_size_bytes(v)
        if size > MAX_PAYLOAD_BYTES:
            raise ValueError(f"raw_payload is {size} bytes, the limit is {MAX_PAYLOAD_BYTES}")
        return v

    @field_validator("metadata")
    @classmethod
    def validate_metadata(cls, v: dict[str, Any]) -> dict[str, Any]:
        if len(v) > MAX_METADATA_KEYS:
            raise ValueError(f"metadata has {len(v)} keys, the limit is {MAX_METADATA_KEYS}")
        if len(json.dumps(v)) > MAX_METADATA_BYTES:
            raise ValueError(f"metadata is larger than {MAX_METADATA_BYTES} bytes")
        return v

    @model_validator(mode="after")
    def validate_window(self) -> "DocumentIngestRequest":
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError(
                f"chunk_overlap ({self.chunk_overlap}) must be strictly less than chunk_size ({self.chunk_size})"
            )
        return self


class DocumentIngestResponse(BaseModel):
    document_id: str
    status: Literal["ingested", "sanitized"]
    source_type: IngestionSourceType
    total_chunks: int
    total_tokens: int
    duplicates_removed: int = 0
    sanitization_flags: list[str]
    chunks: list[DocumentChunk]
    latency_ms: float


class ErrorDetail(BaseModel):
    field: str
    message: str


class ErrorInfo(BaseModel):
    code: str
    message: str
    details: list[ErrorDetail] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    error: ErrorInfo
