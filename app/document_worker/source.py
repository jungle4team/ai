"""Read one immutable crawler version and invoke the in-process normalizer."""

import psycopg
from pydantic import ValidationError

from app.news.article import normalize_news
from app.news.common import NormalizationError
from app.news.disclosure import normalize_dart
from app.news.schemas import DartRequest, NewsRef, NewsRequest

from .events import NORMALIZER_VERSION, Collected, ProcessingError, Result


def read_input(dsn: str, event: Collected) -> dict:
    ref = event.raw_ref
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.read_only = True
        row = conn.execute(
            """SELECT document_type, collection_mode, input
               FROM pipeline.document_versions
               WHERE source = %s AND document_id = %s AND document_version = %s""",
            (ref.source, ref.document_id, ref.document_version),
        ).fetchone()
    if row is None:
        raise ProcessingError("TEMPORARY_UNAVAILABLE", "지정한 원문 버전 조회 지연", retryable=True)
    if row[:2] != (ref.document_type, event.collection_mode):
        raise ProcessingError("INVALID_INPUT", "원문 유형 또는 수집 이력 불일치")
    return row[2]


def normalize(event: Collected, raw: dict) -> Result:
    request = {
        "schema_version": event.schema_version,
        "request_id": event.event_id,
        "normalizer_version": NORMALIZER_VERSION,
        "raw_ref": event.raw_ref,
        "input": raw,
    }
    try:
        if isinstance(event.raw_ref, NewsRef):
            result = normalize_news(NewsRequest.model_validate(request))
        else:
            result = normalize_dart(DartRequest.model_validate(request))
    except ValidationError as exc:
        raise ProcessingError("INVALID_INPUT", "정규화 입력 또는 응답 형식 오류") from exc
    except NormalizationError as exc:
        raise ProcessingError(
            exc.code, "원문 정규화 실패", retryable=exc.code == "TEMPORARY_UNAVAILABLE"
        ) from exc

    if (
        result.schema_version != event.schema_version
        or result.request_id != event.event_id
        or result.raw_ref != event.raw_ref
        or result.normalizer_version != NORMALIZER_VERSION
    ):
        raise ProcessingError("INVALID_INPUT", "정규화 응답의 원문 참조 또는 버전 불일치")
    return result
