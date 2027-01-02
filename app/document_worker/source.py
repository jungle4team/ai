"""Read one immutable crawler version and invoke the in-process normalizer."""

from datetime import date, datetime, timedelta, timezone
from html import unescape

import psycopg

from app.news.article import normalize_news
from app.news.common import NormalizationError, clean
from app.news.disclosure import normalize_dart
from app.news.schemas import DartRequest, NewsRef, NewsRequest

from .events import NORMALIZER_VERSIONS, Collected, ProcessingError, Result

KST = timezone(timedelta(hours=9))


def published_on(raw: dict) -> date:
    """문서를 발행한 한국 날짜. 발행 시각이 없는 공시는 접수일을 쓴다."""
    if raw["published_at"] is None:
        return date.fromisoformat(raw["receipt_date"])
    try:
        return datetime.fromisoformat(raw["published_at"]).astimezone(KST).date()
    except OverflowError as exc:
        raise ProcessingError("INVALID_INPUT", "발행 시각이 날짜 범위를 벗어남") from exc


def display_fields(event: Collected, raw: dict) -> tuple[str, str, str, date, str | None]:
    """목록과 상세에 보일 제목, 매체, 원문 주소, 한국 날짜, 발행 시각. 정규화를 통과한 입력만 받는다."""
    if isinstance(event.raw_ref, NewsRef):
        # 수집한 제목에는 &#91;속보&#93; 같은 표기가 있다. <NYT> 같은 꺾쇠 글자는 제목의 일부다.
        try:
            title = clean(unescape(raw["title"]))
        except ValueError as exc:
            # 처리하지 않으면 워커가 멈추고 같은 글에서 계속 다시 멈춘다.
            raise ProcessingError("INVALID_INPUT", "제목의 문자 참조를 읽을 수 없음") from exc
        publisher, url = raw["publisher"], raw["url"]
    else:
        # 공시명은 뒤에 공백이 붙어 오기도 한다.
        title, publisher = clean(f"{raw['corp_name']} {raw['report_name']}"), "OpenDART"
        url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={event.raw_ref.document_id}"
    return title, publisher, url, published_on(raw), raw["published_at"]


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
    version = NORMALIZER_VERSIONS[event.raw_ref.document_type]
    request = {
        "schema_version": event.schema_version,
        "request_id": event.event_id,
        "normalizer_version": version,
        "raw_ref": event.raw_ref,
        "input": raw,
    }
    try:
        if isinstance(event.raw_ref, NewsRef):
            result = normalize_news(NewsRequest.model_validate(request))
        else:
            result = normalize_dart(DartRequest.model_validate(request))
    except (ValueError, OverflowError) as exc:
        raise ProcessingError("INVALID_INPUT", "정규화 입력 또는 응답 형식 오류") from exc
    except NormalizationError as exc:
        raise ProcessingError(
            exc.code, "원문 정규화 실패", retryable=exc.code == "TEMPORARY_UNAVAILABLE"
        ) from exc

    if (
        result.schema_version != event.schema_version
        or result.request_id != event.event_id
        or result.raw_ref != event.raw_ref
        or result.normalizer_version != version
    ):
        raise ProcessingError("INVALID_INPUT", "정규화 응답의 원문 참조 또는 버전 불일치")
    return result
