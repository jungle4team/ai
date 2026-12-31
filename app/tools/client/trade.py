from typing import Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import ToolException, tool
from pydantic import BaseModel, ConfigDict, Field

from app.agents.trade.schemas import LimitReference, OrderIntent
from app.common.schemas import ClientAction
from app.tools.client import ClientToolResult
from app.tools.stocks import resolve_stock

QUESTIONS = {
    "symbol": "어떤 종목인가요? 정확한 종목명이나 종목 코드를 말씀해 주세요.",
    "side": "매수와 매도 중 어느 쪽인가요?",
    "quantity": "몇 주인가요?",
    "order_type": "주문 조건을 확인해 주세요.",
    "limit_price": "지정가를 주당 얼마로 할까요?",
}


class OpenOrderReviewArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    stock_name: str | None = Field(description="발화에 나온 종목명이나 별칭 그대로. 코드를 추측하지 않는다.")
    side: Literal["BUY", "SELL"] | None
    quantity: int | None = Field(description="명시한 주 수. 금액이나 비율로부터 추정하지 않는다.")
    order_type: Literal["LIMIT", "MARKET", "REFERENCE"] | None = Field(
        description="가격과 주문 방식을 모두 생략한 단일 주문만 REFERENCE. 해석 불가 시 null."
    )
    limit_price: int | None = Field(description="지정가 주문의 주당 가격(원). 시장가라면 null.")
    venue: Literal["KRX", "NXT"] | None = Field(default=None, description="명시한 거래소. 미지정은 null.")


@tool(args_schema=OpenOrderReviewArgs)
async def open_order_review(
    stock_name: str | None, config: RunnableConfig, venue: Literal["KRX", "NXT"] | None = None, **conditions
) -> ClientToolResult:
    """매수·매도 조건을 추출해 주문 검토를 요청한다. 언급하지 않은 값은 null로 둔다."""
    text = config.get("configurable", {}).get("order_text")
    stock = await resolve_stock(stock_name, order_text=text) if stock_name is not None else None
    reference = conditions["order_type"] == "REFERENCE"
    if reference:
        conditions["order_type"] = None
    intent = OrderIntent(symbol=stock.symbol if stock else None, **conditions)
    if reference:
        if intent.limit_price is not None:
            raise ToolException(QUESTIONS["limit_price"])
        if not intent.side:
            raise ToolException(QUESTIONS["side"])
        if not intent.quantity:
            raise ToolException(QUESTIONS["quantity"])
        params = LimitReference(
            symbol_source="EXPLICIT" if stock else "CURRENT_CHART",
            symbol=intent.symbol,
            side=intent.side,
            quantity=intent.quantity,
            venue=venue,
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

    name = stock.name
    side = "매수" if intent.side == "BUY" else "매도"
    price = "시장가" if intent.order_type == "MARKET" else f"주당 {intent.limit_price:,}원 지정가"
    return ClientToolResult(
        action=ClientAction(type="open_order_review", params=intent),
        answer=f"{name} {intent.quantity}주 {price} {side} 조건을 확인해 주세요.",
    )
