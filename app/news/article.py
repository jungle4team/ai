from .common import NormalizationError
from .schemas import NewsRequest, NewsResponse


def normalize_news(document: NewsRequest) -> NewsResponse:
    """뉴스 파서 연결 전에는 정제본을 만들지 않는다."""
    raise NormalizationError("TEMPORARY_UNAVAILABLE")
