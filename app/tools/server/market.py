from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from app.tools.stocks import resolve_stock


class LookupArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    stock_name: str = Field(min_length=1, description="사용자가 말한 종목명, 별칭 또는 종목 코드")


@tool(args_schema=LookupArgs)
async def lookup_symbol(stock_name: str) -> str:
    """종목명이나 별칭으로 종목 코드를 조회한다. 가격 조회나 주문서 작성에는 사용하지 않는다."""
    stock = await resolve_stock(stock_name)
    return f"{stock.name}의 종목 코드는 {stock.symbol}입니다."
