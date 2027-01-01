"""백엔드 GET /api/stocks에서 코스피·코스닥 활성 종목을 읽는다."""

import time
from collections.abc import Callable
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.news.schemas import StockCode

from .errors import RefreshError

MARKETS = ("KOSPI", "KOSDAQ")
PAGE_SIZE = 100  # 백엔드가 받는 limit의 최댓값
MAX_PAGES = 200  # 시장당 2만 건. 서버가 offset을 무시해도 끝나게 한다
MAX_WAIT_SECONDS = 10.0


class Listing(BaseModel):
    # sector, etf처럼 사전에 필요 없는 필드는 버린다.
    model_config = ConfigDict(strict=True, frozen=True, str_strip_whitespace=True)

    id: int = Field(gt=0, lt=2**63)
    symbol: StockCode
    name: str = Field(min_length=1)
    market: Literal["KOSPI", "KOSDAQ"]
    stockType: str = Field(pattern=r"^[A-Z_]+$")


class Page(BaseModel):
    data: list[Listing] = Field(max_length=PAGE_SIZE)


def fetch_listings(
    client: httpx.Client, *, attempts: int = 3, sleep: Callable[[float], None] = time.sleep
) -> list[Listing]:
    """두 시장을 처음부터 끝까지 한 번 읽는다. 한 시장이라도 실패하면 전부 버린다."""
    rows = []
    for market in MARKETS:
        rows += _fetch_market(client, market, attempts, sleep)
    return rows


def _fetch_market(client, market: str, attempts: int, sleep) -> list[Listing]:
    rows: list[Listing] = []
    seen: set[str] = set()
    for page in range(MAX_PAGES):
        offset = page * PAGE_SIZE
        data = _fetch_page(client, {"market": market, "limit": PAGE_SIZE, "offset": offset}, attempts, sleep)
        for row in data:
            if row.market != market:
                raise RefreshError("INVALID_RESPONSE", f"{market} 요청에 {row.market} 종목이 왔습니다.")
            if row.symbol in seen:
                raise RefreshError("DUPLICATE_ROWS", f"{market} offset={offset}: {row.symbol} 반복")
            seen.add(row.symbol)
        rows += data
        # 꽉 찬 페이지 뒤에는 빈 페이지가 올 수 있다. 첫 페이지부터 빈 것만 장애다.
        if len(data) < PAGE_SIZE:
            if not rows:
                raise RefreshError("EMPTY_MARKET", f"{market} 목록이 비어 있습니다.")
            return rows
    raise RefreshError("INVALID_RESPONSE", f"{market} 페이지가 {MAX_PAGES}개를 넘었습니다.")


def _fetch_page(client, params: dict, attempts: int, sleep) -> list[Listing]:
    where = f"{params['market']} offset={params['offset']}"
    for attempt in range(1, attempts + 1):
        retry_after = 0.0
        try:
            response = client.get("/api/stocks", params=params)
        except httpx.HTTPError:
            error = RefreshError("UPSTREAM_UNAVAILABLE", f"종목 API에 연결할 수 없습니다 ({where}).")
        else:
            status = response.status_code
            if status == 200:
                try:
                    return Page.model_validate(response.json()).data
                except ValueError as exc:
                    raise RefreshError("INVALID_RESPONSE", f"종목 API 응답 형식 오류 ({where}).") from exc
            if status != 429 and status < 500:
                raise RefreshError("UPSTREAM_REJECTED", f"종목 API가 HTTP {status}을 반환했습니다 ({where}).")
            code = "RATE_LIMITED" if status == 429 else "UPSTREAM_ERROR"
            error = RefreshError(code, f"종목 API가 HTTP {status}을 반환했습니다 ({where}).")
            header = response.headers.get("Retry-After", "")
            retry_after = float(header) if header.isdecimal() else 0.0
        # 서버가 오래 기다리라고 하면 앞당겨 다시 두드리지 않고 이번 갱신을 포기한다.
        if attempt == attempts or retry_after > MAX_WAIT_SECONDS:
            raise error
        sleep(max(retry_after, min(0.5 * 2 ** (attempt - 1), MAX_WAIT_SECONDS)))
    raise ValueError("attempts must be positive")
