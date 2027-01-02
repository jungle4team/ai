"""확정된 발화를 공통 그래프에 전달하고 음성에서 가능한 동작만 반환한다."""

from app.agents.trade.schemas import OrderIntent
from app.common.schemas import AgentRequest, AgentResponse
from app.orchestrator.service import orchestrate
from app.tools.client.trade import QUESTIONS

LIMIT_ONLY = "음성으로는 지정가 매수·매도 검토만 가능해요. 주당 지정가를 말씀해 주세요."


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

    request = AgentRequest(
        request_id=request_id, conversation_id=conversation_id, input_type="voice", text=text
    )
    try:
        response = await orchestrate(request)
    except Exception:
        return guidance("요청을 처리하지 못했어요. 잠시 후 다시 시도해 주세요.", error=True)
    if response.request_id != request_id:
        return guidance("요청을 확인하지 못했어요.", error=True)

    # 주문 조건은 공통 도구와 ClientAction이 검증한다. 음성은 지정가 검토만 지원한다.
    action = response.action
    if action and isinstance(action.params, OrderIntent) and action.params.order_type != "LIMIT":
        return guidance(LIMIT_ONLY)
    if response.status == "needs_clarification" and response.answer == QUESTIONS["order_type"]:
        return guidance(LIMIT_ONLY)
    return {**message, **response.model_dump(mode="json")}
