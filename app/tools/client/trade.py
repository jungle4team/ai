import re
from typing import Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import ToolException, tool
from pydantic import BaseModel, ConfigDict, Field

from app.agents.trade.schemas import OrderIntent
from app.common.schemas import ClientAction
from app.tools.client import ClientToolResult
from app.tools.stocks import current_price, order_terms, resolve_stock

QUESTIONS = {
    "symbol": "어떤 종목인가요? 정확한 종목명이나 종목 코드를 말씀해 주세요.",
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
async def open_order_review(stock_name: str | None, config: RunnableConfig, **conditions) -> ClientToolResult:
    """매수·매도 조건을 추출해 주문 검토를 요청한다. 언급하지 않은 값은 null로 둔다."""
    if not stock_name:
        raise ToolException(QUESTIONS["symbol"])
    stock = await resolve_stock(stock_name)
    intent = OrderIntent(symbol=stock.symbol, **conditions)
    missing = intent.missing_fields
    if missing and missing != ["order_type"]:
        raise ToolException(QUESTIONS[missing[0]])

    text = config.get("configurable", {}).get("order_text")
    terms = order_terms(text, stock) if text else ""
    auto_price = intent.order_type is None
    if auto_price:
        # 모델은 가격 생략과 잘못된 금액을 모두 null로 보낼 수 있다.
        if not terms or intent.limit_price is not None or "시장가" in terms:
            raise ToolException(QUESTIONS["order_type"])
        if re.search(r"지정가|주당|원|₩|한주에", terms):
            raise ToolException(QUESTIONS["limit_price"])
        intent = OrderIntent(
            symbol=stock.symbol,
            side=intent.side,
            quantity=intent.quantity,
            order_type="LIMIT",
            limit_price=await current_price(stock),
        )

    name = stock.name
    side = "매수" if intent.side == "BUY" else "매도"
    price = "시장가" if intent.order_type == "MARKET" else f"주당 {intent.limit_price:,}원 지정가"
    notice = "조회한 현재가를 지정가로 입력했어요. " if auto_price else ""
    return ClientToolResult(
        action=ClientAction(type="open_order_review", params=intent),
        answer=f"{notice}{name} {intent.quantity}주 {price} {side} 조건을 확인해 주세요.",
    )
