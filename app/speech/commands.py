"""확정된 발화를 공통 그래프에 전달한다. 현재 음성 화면은 차트만 지원한다."""

from uuid import uuid4

from app.common.schemas import AgentRequest
from app.orchestrator.service import orchestrate


async def process_command(message: dict, conversation_id: str) -> dict:
    text = message["text"]
    if len(text) > 500:
        return {**message, "answer": "요청을 조금 더 짧게 말씀해 주세요."}
    request = AgentRequest(
        request_id=uuid4().hex, conversation_id=conversation_id, input_type="voice", text=text
    )
    try:
        response = await orchestrate(request)
    except Exception:
        return {**message, "answer": "차트 요청을 처리하지 못했어요."}
    if response.action and response.action.type == "update_chart":
        return {**message, "action": response.action.model_dump(mode="json")}
    answer = response.answer if response.status == "error" else "종목 하나와 차트 변경 내용을 말씀해 주세요."
    return {**message, "answer": answer}
