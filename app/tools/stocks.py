from httpx import AsyncClient, HTTPError
from langchain_core.tools import ToolException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.agents.trade.schemas import StockSymbol
from app.common.config import Settings

# 별칭은 검색어만 보정한다. 종목 코드와 활성 여부는 백엔드에서 확인한다.
ALIASES = {"삼전": "삼성전자", "하닉": "SK하이닉스", "하이닉스": "SK하이닉스"}


class Stock(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)

    symbol: StockSymbol
    name: str = Field(min_length=1)


STOCK_LIST = TypeAdapter(list[Stock])


def normalize(value: str) -> str:
    return "".join(value.split()).upper()


async def market_data(path: str, **params: str) -> object:
    async with AsyncClient(base_url=Settings().backend_base_url, timeout=3) as client:
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response.json()["data"]


async def resolve_stock(stock_name: str | None, *, order_text: str | None = None) -> Stock:
    term = normalize(stock_name or "")
    if not term or len(term) > 100:
        raise ToolException("어떤 종목인가요? 정확한 종목명이나 종목 코드를 말씀해 주세요.")
    query = ALIASES.get(term, term)
    try:
        rows = await market_data("/api/stocks", query=query)
        candidates = STOCK_LIST.validate_python(rows)
    except (HTTPError, ValueError, TypeError, KeyError) as exc:
        raise ToolException("종목 검색에 실패했어요. 잠시 후 다시 시도해 주세요.") from exc

    exact = [s for s in candidates if query in (s.symbol, normalize(s.name))]
    if len(exact) == 1:
        stock = exact[0]
        if order_text is not None:
            check_mentioned_stock(order_text, stock, candidates)
        return stock
    if not candidates:
        raise ToolException("일치하는 종목이 없어요. 종목명이나 종목 코드를 확인해 주세요.")
    options = ", ".join(s.name for s in (exact or candidates)[:3])
    raise ToolException(f"어떤 종목인가요? {options} 등에서 정확한 종목명이나 코드를 말씀해 주세요.")


def check_mentioned_stock(text: str, stock: Stock, candidates: list[Stock]) -> None:
    """원문에서 종목만 대조한다. 주문 표현과 어미는 모델이 해석한다."""
    name = normalize(stock.name)
    spoken = normalize(text)
    names = {name} | {alias for alias, target in ALIASES.items() if target == name}
    other_names = {normalize(row.name) for row in candidates if row.symbol != stock.symbol}
    other_names.update(key for key, target in ALIASES.items() if target != name)
    other_names.update(target for target in ALIASES.values() if target != name)

    # 알려진 다른 종목이나 더 긴 종목명(우선주 등)이 함께 보이면 한 종목으로 확정하지 않는다.
    error = "종목 하나와 주문 조건을 다시 말씀해 주세요."
    if any(other in spoken and other not in name for other in other_names):
        raise ToolException(error)
    # 모델이 사용자가 제외한 종목을 선택했거나 우선주를 보통주로 축약한 경우.
    if any(word + suffix in spoken for word in names for suffix in ("우", "말고")):
        raise ToolException(error)
    tokens = text.upper().split()
    for index, token in enumerate(tokens):
        if token == stock.symbol or len(token) != 6 or not token.isascii() or not token.isdigit():
            continue
        if index + 1 < len(tokens) and tokens[index + 1].startswith(("원", "주")):
            continue
        raise ToolException(error)
    if any(word in spoken for word in names):
        return
    # 긴 숫자 안의 여섯 자리는 종목 코드로 인정하지 않는다.
    before, found, after = text.upper().partition(stock.symbol)
    if not found or any(c.isascii() and c.isalnum() for c in (before[-1:], after[:1])):
        raise ToolException(error)
