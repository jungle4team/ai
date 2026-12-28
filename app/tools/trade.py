from typing import Literal

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field

from app.agents.trade.schemas import OrderIntent
from app.tools.stocks import resolve_symbol


class DraftArgs(BaseModel):
    """모델은 사용자가 말한 값만 추출한다. 언급하지 않은 항목은 null이다."""

    model_config = ConfigDict(extra="forbid", strict=True)

    stock_name: str | None = Field(description="발화에 나온 종목명이나 별칭 그대로. 코드를 추측하지 않는다.")
    side: Literal["BUY", "SELL"] | None
    quantity: int | None = Field(description="명시한 주 수. 금액이나 비율로부터 추정하지 않는다.")
    order_type: Literal["LIMIT", "MARKET"] | None
    limit_price: int | None = Field(description="지정가 주문의 주당 가격(원). 시장가라면 null.")


@tool(args_schema=DraftArgs)
def create_order_draft(stock_name: str | None, **fields) -> OrderIntent:
    """매수·매도 요청에서 수정 가능한 주문서 초안만 만든다. 주문을 제출하지 않는다."""
    return OrderIntent(symbol=resolve_symbol(stock_name), **fields)
