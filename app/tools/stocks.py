from langchain_core.tools import ToolException, tool
from pydantic import BaseModel, ConfigDict, Field

# 종목 마스터 연동 전 시연용 목록. 부분 일치로 종목을 추측하지 않는다.
DEMO_STOCKS = {
    "005930": ("삼성전자", "삼전"),
    "000660": ("SK하이닉스", "하이닉스", "하닉"),
}


def resolve_symbol(stock_name: str | None) -> str | None:
    if not stock_name:
        return None
    name = stock_name.replace(" ", "").upper()
    for code, aliases in DEMO_STOCKS.items():
        if name == code or name in aliases:
            return code
    return None


class LookupArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    stock_name: str = Field(min_length=1, description="사용자가 말한 종목명, 별칭 또는 종목 코드")


@tool(args_schema=LookupArgs)
def lookup_symbol(stock_name: str) -> str:
    """종목명이나 별칭으로 종목 코드를 조회한다. 가격 조회나 주문서 작성에는 사용하지 않는다."""
    symbol = resolve_symbol(stock_name)
    if symbol is None:
        raise ToolException("종목을 확인하지 못했어요. 삼성전자 또는 SK하이닉스로 요청해 주세요.")
    return f"{DEMO_STOCKS[symbol][0]}의 종목 코드는 {symbol}입니다."
