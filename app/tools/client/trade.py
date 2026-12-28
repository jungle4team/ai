from typing import Literal

from langchain_core.tools import ToolException, tool
from pydantic import BaseModel, ConfigDict, Field

from app.agents.trade.schemas import OrderIntent
from app.common.schemas import ClientAction
from app.tools.client import ClientToolResult
from app.tools.stocks import DEMO_STOCKS, resolve_symbol

QUESTIONS = {
    "symbol": "어떤 종목인가요? 시연 종목은 삼성전자와 SK하이닉스예요.",
    "side": "매수와 매도 중 어느 쪽인가요?",
    "quantity": "몇 주인가요?",
    "order_type": "시장가와 지정가 중 어떤 방식인가요?",
    "limit_price": "지정가를 주당 얼마로 할까요?",
}


class OpenOrderReviewArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    stock_name: str | None = Field(description="발화에 나온 종목명이나 별칭 그대로. 코드를 추측하지 않는다.")
    side: Literal["BUY", "SELL"] | None
    quantity: int | None = Field(description="명시한 주 수. 금액이나 비율로부터 추정하지 않는다.")
    order_type: Literal["LIMIT", "MARKET"] | None
    limit_price: int | None = Field(description="지정가 주문의 주당 가격(원). 시장가라면 null.")


@tool(args_schema=OpenOrderReviewArgs)
def open_order_review(stock_name: str | None, **conditions) -> ClientToolResult:
    """매수·매도 조건을 추출해 주문 검토를 요청한다. 언급하지 않은 값은 null로 둔다."""
    intent = OrderIntent(symbol=resolve_symbol(stock_name), **conditions)
    if missing := intent.missing_fields:
        raise ToolException(QUESTIONS[missing[0]])

    name = DEMO_STOCKS[intent.symbol][0]
    side = "매수" if intent.side == "BUY" else "매도"
    price = "시장가" if intent.order_type == "MARKET" else f"주당 {intent.limit_price:,}원 지정가"
    return ClientToolResult(
        action=ClientAction(type="open_order_review", params=intent),
        answer=f"{name} {intent.quantity}주 {price} {side} 조건을 확인해 주세요.",
    )
