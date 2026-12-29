"""확정된 발화를 공통 그래프에 전달하고 음성에서 가능한 동작만 반환한다."""

import re

from app.agents.trade.schemas import OrderIntent
from app.common.schemas import AgentRequest, AgentResponse
from app.orchestrator.service import orchestrate
from app.speech.stt import compact
from app.tools.client.trade import QUESTIONS
from app.tools.stocks import DEMO_STOCKS

LIMIT_ONLY = "음성으로는 지정가 매수·매도 검토만 가능해요. 주당 지정가를 말씀해 주세요."


def review_question(intent: OrderIntent, said: str) -> str | None:
    """도구가 값을 채워도 한 발화에서 해당 조건을 확인할 수 없으면 다시 묻는다."""
    if intent.order_type != "LIMIT":
        return LIMIT_ONLY
    symbols = {
        code
        for code, aliases in DEMO_STOCKS.items()
        if any(name in said.upper() for name in (code, *aliases))
    }
    if symbols != {intent.symbol}:
        return QUESTIONS["symbol"]
    buy = bool(re.search(r"매수|사줘|사주세|사줄|살래|구매", said))
    sell = bool(re.search(r"매도|팔아|팔래|판매", said))
    if buy == sell or buy != (intent.side == "BUY"):
        return QUESTIONS["side"]
    quantities = re.findall(
        r"([0-9]+|[일이삼사오육칠팔구십백천만한두세네섯곱덟홉열스무]+)주(?!당|세|실|시|겠|셔)", said
    )
    if len(quantities) != 1 or (quantities[0].isdigit() and int(quantities[0]) != intent.quantity):
        return QUESTIONS["quantity"]
    prices = re.findall(r"([0-9일이삼사오육칠팔구십백천만억]+)원", said)
    if len(prices) != 1:
        return QUESTIONS["limit_price"]
    if match := re.fullmatch(r"([0-9]+)(천|만)?", prices[0]):
        multiplier = {"천": 1000, "만": 10000, None: 1}[match[2]]
        if int(match[1]) * multiplier != intent.limit_price:
            return QUESTIONS["limit_price"]
    return None


async def process_command(message: dict, conversation_id: str) -> dict:
    text = message["text"]
    request_id = message["request_id"]

    def guidance(answer: str, *, error: bool = False) -> dict:
        response = AgentResponse(
            request_id=request_id, status="error" if error else "needs_clarification", answer=answer
        )
        return {**message, **response.model_dump(mode="json")}

    if len(text) > 500:
        return guidance("요청을 조금 더 짧게 말씀해 주세요.")
    said = compact(text)
    if "시장가" in said:
        return guidance(LIMIT_ONLY)
    if any(word in said for word in ("취소", "주문정정", "주문제출", "예약주문")):
        return guidance("음성으로는 주문을 변경하거나 제출할 수 없어요.")

    request = AgentRequest(
        request_id=request_id, conversation_id=conversation_id, input_type="voice", text=text
    )
    try:
        response = await orchestrate(request)
    except Exception:
        return guidance("요청을 처리하지 못했어요. 잠시 후 다시 시도해 주세요.", error=True)
    if response.request_id != request_id:
        return guidance("요청을 확인하지 못했어요.", error=True)

    action = response.action
    if action and action.type == "open_order_review":
        intent = action.params
        if not isinstance(intent, OrderIntent) or intent.missing_fields:
            return guidance("종목, 매수·매도, 수량과 주당 지정가를 함께 말씀해 주세요.")
        if re.search(r"[-−]\s*\d|\d\.\d", text):
            return guidance("수량과 주당 가격을 양의 정수로 말씀해 주세요.")
        if question := review_question(intent, said):
            return guidance(question)
    elif response.status == "needs_clarification" and response.answer == QUESTIONS["order_type"]:
        return guidance(LIMIT_ONLY)
    return {**message, **response.model_dump(mode="json")}
