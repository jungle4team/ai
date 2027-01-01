from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import TypeAdapter, ValidationError

from .article import normalize_news
from .common import NormalizationError
from .disclosure import normalize_dart
from .schemas import DartRequest, DartResponse, Error, NewsRequest, NewsResponse, RequestId

MESSAGES = {
    "INVALID_INPUT": "요청 형식이 올바르지 않습니다.",
    "EMPTY_BODY": "정제 후 본문이 비어 있습니다.",
    "INVALID_ARCHIVE": "공시 파일 검증에 실패했습니다.",
    "UNSUPPORTED_FORMAT": "지원하지 않는 문서 형식입니다.",
    "TEMPORARY_UNAVAILABLE": "정규화 서비스 일시 중단",
}
request_ids = TypeAdapter(RequestId)


def failure(request_id: str, code: str):
    retryable = code == "TEMPORARY_UNAVAILABLE"
    error = Error(request_id=request_id, code=code, message=MESSAGES[code], retryable=retryable)
    return JSONResponse(error.model_dump(), status_code=503 if retryable else 422)


class DocumentRoute(APIRoute):
    """Keep validation errors local to this API and never echo invalid input."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def validated(request: Request):
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if not content_type or content_type == "application/json" or content_type.endswith("+json"):
                try:
                    await request.json()
                except (ValueError, RecursionError):
                    return failure(str(uuid4()), "INVALID_INPUT")
            try:
                return await handle(request)
            except RequestValidationError as exc:
                body = exc.body if isinstance(exc.body, dict) else {}
                try:
                    request_id = request_ids.validate_python(body.get("request_id"), strict=True)
                except ValidationError:
                    request_id = str(uuid4())
                return failure(request_id, "INVALID_INPUT")

        return validated


router = APIRouter(route_class=DocumentRoute)


@router.post(
    "/internal/v1/documents/normalize",
    summary="뉴스·공시 한 버전 정규화",
    response_model=NewsResponse | DartResponse,
    responses={422: {"model": Error}, 503: {"model": Error}},
)
def normalize(document: NewsRequest | DartRequest):
    try:
        if isinstance(document, NewsRequest):
            return normalize_news(document)
        return normalize_dart(document)
    except NormalizationError as exc:
        return failure(document.request_id, exc.code)
