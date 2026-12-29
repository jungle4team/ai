import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.news.schemas import Candidate, StockCode

from .events import ProcessingError

logger = logging.getLogger(__name__)
PAGE_SIZE = 20


@dataclass(frozen=True)
class Match:
    candidate_index: int
    status: Literal["MATCHED", "AMBIGUOUS", "NOT_FOUND"]
    stock_id: int | None = None
    symbol: str | None = None
    market: str | None = None


class Stock(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)

    id: int = Field(gt=0, lt=2**63)
    symbol: StockCode
    name: str = Field(min_length=1)
    market: Literal["KOSPI", "KOSDAQ"]


class SearchResponse(BaseModel):
    data: list[Stock] = Field(max_length=PAGE_SIZE)


def _name(value: str) -> str:
    return "".join(value.split()).upper()


def _retry_after(value: str | None) -> float:
    if not value:
        return 0
    try:
        if value.isdecimal():
            return float(int(value))
        return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0


class StockLookup:
    """One HTTP client and concurrency budget shared by a worker's document threads."""

    def __init__(self, client: httpx.Client, max_concurrent: int):
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be positive")
        self.client = client
        self.slots = BoundedSemaphore(max_concurrent)
        self._lock = Lock()
        self._in_flight = 0

    def match(self, candidates: list[Candidate], *, historical: bool = False) -> list[Match]:
        return [self._match(index, candidate, historical) for index, candidate in enumerate(candidates)]

    def _match(self, index: int, candidate: Candidate, historical: bool) -> Match:
        code, name = candidate.stock_code, _name(candidate.name)
        query = code or candidate.name
        if not name or len(query) > 100 or "\x00" in query:
            raise ProcessingError("INVALID_INPUT", "종목 검색어 형식이 잘못되었습니다.")

        exact = None
        page_ends = set()
        while True:
            rows = self._page(query, len(page_ends) * PAGE_SIZE)
            for row in rows:
                same_name = _name(row.name) == name
                if code:
                    same_code = row.symbol == code
                    if same_code != same_name:
                        return Match(index, "AMBIGUOUS")
                if same_name:
                    if exact is not None or historical:
                        return Match(index, "AMBIGUOUS")
                    exact = row
            # The backend ranks exact symbol OR name matches before prefixes and substrings.
            if len(rows) < PAGE_SIZE or _name(query) not in (rows[-1].symbol, _name(rows[-1].name)):
                break
            if rows[-1].id in page_ends:
                raise ProcessingError("INVALID_STOCK_RESPONSE", "종목 검색 페이지가 반복되었습니다.")
            page_ends.add(rows[-1].id)

        if exact is None:
            return Match(index, "NOT_FOUND")
        return Match(index, "MATCHED", exact.id, exact.symbol, exact.market)

    def _page(self, query: str, offset: int) -> list[Stock]:
        params = {"query": query, "limit": PAGE_SIZE, "offset": offset}
        with self.slots:
            with self._lock:
                self._in_flight += 1
                logger.info("stock_api_in_flight=%d", self._in_flight)
            start = monotonic()
            try:
                response = self.client.get("/api/stocks", params=params)
            except httpx.HTTPError as exc:
                raise ProcessingError(
                    "TEMPORARY_UNAVAILABLE", "종목 검색 서버에 연결할 수 없습니다.", retryable=True
                ) from exc
            finally:
                latency = (monotonic() - start) * 1000
                with self._lock:
                    self._in_flight -= 1
                    logger.info("stock_api_in_flight=%d stock_api_latency_ms=%.1f", self._in_flight, latency)

        status = response.status_code
        if status == 429 or 500 <= status < 600:
            raise ProcessingError(
                "RATE_LIMITED" if status == 429 else "TEMPORARY_UNAVAILABLE",
                f"종목 검색 일시 장애 (HTTP {status})",
                retryable=True,
                retry_after=_retry_after(response.headers.get("Retry-After")),
            )
        if status != 200:
            raise ProcessingError("STOCK_SEARCH_FAILED", f"종목 검색 요청 실패 (HTTP {status})")
        try:
            return SearchResponse.model_validate(response.json()).data
        except ValueError as exc:
            raise ProcessingError("INVALID_STOCK_RESPONSE", "종목 검색 응답 형식이 잘못되었습니다.") from exc
