"""Kafka v1 envelopes. The document DTOs and parsing rules live in app.news."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from app.news.schemas import DTO, DartRef, DartResponse, Instant, NewsRef, NewsResponse, RequestId

# 문서 유형별 정제 규칙 버전. 뉴스는 일반어와 같은 종목명에 회사 단서를 요구하면서 norm-3가 됐다.
NORMALIZER_VERSIONS = {"NEWS": "norm-3", "DISCLOSURE": "norm-1"}
type Mode = Literal["REALTIME", "BACKFILL"]
type Result = NewsResponse | DartResponse


class Collected(DTO):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    event_type: Literal["documents.collected"]
    event_id: RequestId
    occurred_at: Instant
    raw_ref: NewsRef | DartRef
    collection_mode: Mode | None
    processing_mode: Mode

    @property
    def key(self) -> str:
        return f"{self.raw_ref.source}:{self.raw_ref.document_id}"


class ProcessingError(Exception):
    """Only fixed, public messages may be included in a failure event."""

    def __init__(self, code: str, message: str, *, retryable: bool = False, retry_after: float = 0):
        super().__init__(message)
        self.attempts = 1
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


def timestamp() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def normalized_event(event: Collected, result: Result) -> dict:
    return {
        **event.model_dump(),
        "event_type": "documents.normalized",
        "event_id": str(uuid4()),
        "occurred_at": timestamp(),
        "causation_id": event.event_id,
        "normalized_id": str(uuid4()),
        "normalizer_version": result.normalizer_version,
        "body_hash": result.body_hash,
    }
