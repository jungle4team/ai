from app.common.schemas import AgentResponse, TextResponse
from app.orchestrator.state import OrchestratorState, get_form_applied
from app.tools.stocks import DEMO_STOCKS

QUESTIONS = {
    "symbol": "어떤 종목인가요? 시연 종목은 삼성전자와 SK하이닉스예요.",
    "side": "매수와 매도 중 어느 쪽인가요?",
    "quantity": "몇 주인가요?",
    "order_type": "시장가와 지정가 중 어떤 방식인가요?",
    "limit_price": "지정가를 주당 얼마로 할까요?",
}


def build_text_response(state: OrchestratorState) -> dict[str, TextResponse]:
    """HTTP 응답을 받은 뒤에야 프론트가 표시할 수 있으므로 ACK를 기다리지 않는다."""
    intent = state.get("order_draft")
    if intent is not None and not state.get("error") and not state.get("clarification"):
        missing = intent.missing_fields
        return {
            "response": TextResponse(
                request_id=state["request"].request_id,
                status="needs_clarification" if missing else "success",
                answer=QUESTIONS[missing[0]] if missing else "주문 조건을 확인해 주세요.",
                order_intent=intent,
            )
        }

    response = build_response(state)["response"]
    return {"response": TextResponse(**response.model_dump())}


def build_response(state: OrchestratorState) -> dict[str, AgentResponse]:
    """모델 답변 대신 도구의 실제 결과와 현재 요청의 화면 확인을 사용한다."""
    if error := state.get("error"):
        status, answer = "error", error
    elif question := state.get("clarification"):
        status, answer = "needs_clarification", question
    elif draft := state.get("order_draft"):
        applied = get_form_applied(state)
        if applied is False:
            status, answer = "error", "주문서 화면에 입력하지 못했어요."
        elif missing := draft.missing_fields:
            status, answer = "needs_clarification", QUESTIONS[missing[0]]
        elif applied is True:
            name = DEMO_STOCKS.get(draft.symbol, (draft.symbol,))[0]
            side = "매수" if draft.side == "BUY" else "매도"
            price = "시장가" if draft.order_type == "MARKET" else f"주당 {draft.limit_price:,}원 지정가"
            status = "success"
            answer = f"{name} {draft.quantity}주 {price} {side} 주문서를 작성했어요. 내용을 확인해 주세요."
        else:
            status, answer = "error", "초안은 만들었지만 주문서 화면 반영을 확인하지 못했어요."
    elif result := state.get("tool_answer"):
        status, answer = "success", result
    else:
        status, answer = "needs_clarification", "주문서 작성이나 종목 코드 조회를 요청해 주세요."

    return {"response": AgentResponse(request_id=state["request"].request_id, status=status, answer=answer)}
