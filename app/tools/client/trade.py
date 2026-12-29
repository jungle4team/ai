from typing import Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import ToolException, tool
from pydantic import BaseModel, ConfigDict, Field

from app.agents.trade.schemas import LimitReference, OrderIntent
from app.common.schemas import ClientAction
from app.tools.client import ClientToolResult
from app.tools.client.reference import reference_venue
from app.tools.stocks import matches_order_symbol, resolve_stock

QUESTIONS = {
    "symbol": "어떤 종목인가요? 정확한 종목명이나 종목 코드를 말씀해 주세요.",
    "side": "매수와 매도 중 어느 쪽인가요?",
    "quantity": "몇 주인가요?",
    "order_type": "말씀하신 주당 가격을 확인해 주세요.",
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
async def open_order_review(stock_name: str | None, config: RunnableConfig, **conditions) -> ClientToolResult:
    """매수·매도 조건을 추출해 주문 검토를 요청한다. 언급하지 않은 값은 null로 둔다."""
    text = config.get("configurable", {}).get("order_text")
    stock = await resolve_stock(stock_name) if stock_name is not None else None
    intent = OrderIntent(symbol=stock.symbol if stock else None, **conditions)
    if intent.order_type is None and intent.limit_price is None:
        if not intent.side:
            raise ToolException(QUESTIONS["side"])
        if not intent.quantity:
            raise ToolException(QUESTIONS["quantity"])
        params = LimitReference(
            symbol_source="EXPLICIT" if stock else "CURRENT_CHART",
            symbol=intent.symbol,
            side=intent.side,
            quantity=intent.quantity,
            venue=reference_venue(text or "", stock, intent.side, intent.quantity),
        )
        name = stock.name if stock else "현재 차트 종목"
        side = "매수" if intent.side == "BUY" else "매도"
        return ClientToolResult(
            action=ClientAction(type="request_limit_reference", params=params),
            answer=f"{name} {intent.quantity}주 {side} 지정가 후보를 요청할게요.",
        )

    if stock is None:
        raise ToolException(QUESTIONS["symbol"])
    if missing := intent.missing_fields:
        raise ToolException(QUESTIONS[missing[0]])

    if text is not None and not matches_order_symbol(text, stock):
        raise ToolException("종목 하나와 주문 조건을 다시 말씀해 주세요.")
    name = stock.name
    side = "매수" if intent.side == "BUY" else "매도"
    price = "시장가" if intent.order_type == "MARKET" else f"주당 {intent.limit_price:,}원 지정가"
    return ClientToolResult(
        action=ClientAction(type="open_order_review", params=intent),
        answer=f"{name} {intent.quantity}주 {price} {side} 조건을 확인해 주세요.",
    )
