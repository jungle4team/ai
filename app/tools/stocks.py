import re

from httpx import AsyncClient, HTTPError
from langchain_core.tools import ToolException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.common.config import Settings

# 별칭은 검색어만 보정한다. 종목 코드와 활성 여부는 백엔드에서 확인한다.
ALIASES = {"삼전": "삼성전자", "하닉": "SK하이닉스", "하이닉스": "SK하이닉스"}


class Stock(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)

    symbol: str = Field(pattern=r"^[0-9A-Z]{6}$")
    name: str = Field(min_length=1)


STOCK_LIST = TypeAdapter(list[Stock])


def normalize(value: str) -> str:
    return "".join(value.split()).upper()


async def market_data(path: str, **params: str) -> object:
    async with AsyncClient(base_url=Settings().backend_base_url, timeout=3) as client:
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response.json()["data"]


async def resolve_stock(stock_name: str) -> Stock:
    term = normalize(stock_name)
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
        return exact[0]
    if not candidates:
        raise ToolException("일치하는 종목이 없어요. 종목명이나 종목 코드를 확인해 주세요.")
    options = ", ".join(s.name for s in (exact or candidates)[:3])
    raise ToolException(f"어떤 종목인가요? {options} 등에서 정확한 종목명이나 코드를 말씀해 주세요.")


# 종목을 제거하고 남은 발화에 다른 이름이나 코드가 있으면 검토를 보류한다.
_ORDER_WORDS = re.compile(
    r"시장가|지정가|아니|말고|주당|한주에|주식|주문서?|매수|매도|매입|처분|구매|판매|"
    r"사줘|사주세요|사줄래|사려고|살래|살게|팔아주세요|팔아줘|팔아줄래|"
    r"사자|사고싶어|팔아|팔자|팔고싶어|해|줘|주세요|부탁|할게|요|지금|바로|작성|만들어|초안|준비|"
    r"으로|로|을|를|에|씩|좀|만|원|주|[.,!?₩+-]"
)
_NUMBER = re.compile(r"[0-9,.영공일이삼사오육칠팔구십백천만억한두세네다섯여섯일곱여덟아홉열]+(?=주|원)")


def order_terms(text: str, stock: Stock) -> str:
    """원문에서 일치한 종목 하나만 제거하고 가격 생략 여부를 검사할 조건을 돌려준다."""
    name = normalize(stock.name)
    names = {name} | {key for key, target in ALIASES.items() if target == name}
    # 코드 뒤에 공백으로 구분된 수량이 올 수 있어 공백 제거 전에 확인한다.
    code = rf"(?<![0-9A-Z]){stock.symbol}(?![0-9A-Z])"
    remaining, count = re.subn(code, " ", text.upper())
    if re.search(r"(?<![0-9A-Z])[0-9]{6}(?![0-9A-Z]|\s*(?:주|원|만|천))", remaining):
        raise ToolException("종목 하나와 주문 조건을 다시 말씀해 주세요.")
    remaining = normalize(remaining)
    if not count:
        pattern = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
        remaining, count = re.subn(pattern, "", remaining)
    if count != 1 or _ORDER_WORDS.sub("", _NUMBER.sub("", remaining)):
        raise ToolException("종목 하나와 주문 조건을 다시 말씀해 주세요.")
    return remaining


class Quote(BaseModel):
    model_config = ConfigDict(strict=True)

    symbol: str
    venue: str
    price: int = Field(gt=0)


async def current_price(stock: Stock) -> int:
    """주문 검토 직전에 해당 종목의 KRX 현재가를 새로 읽는다."""
    venue = "KRX"
    try:
        data = await market_data(f"/api/stocks/{stock.symbol}/quotes", venue=venue)
        quote = Quote.model_validate(data)
        if quote.symbol != stock.symbol or quote.venue != venue:
            raise ValueError("요청한 종목이나 거래소와 시세가 일치하지 않습니다.")
    except (HTTPError, ValueError, TypeError, KeyError) as exc:
        raise ToolException("현재가를 확인하지 못했어요. 주당 지정가를 말씀해 주세요.") from exc
    return quote.price
