from .common import NormalizationError
from .schemas import DartRequest, DartResponse


def normalize_dart(document: DartRequest) -> DartResponse:
    """공시 파서 연결 전에는 정제본을 만들지 않는다."""
    raise NormalizationError("TEMPORARY_UNAVAILABLE")
