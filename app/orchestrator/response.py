from app.common.schemas import AgentResponse
from app.orchestrator.state import OrchestratorState


def build_response(state: OrchestratorState) -> dict[str, AgentResponse]:
    """두 입력 경로 모두 검증된 도구 결과만 돌려준다. 아직 화면 반영 여부는 알 수 없다."""
    action = None
    if error := state.get("error"):
        status, answer = "error", error
    elif question := state.get("clarification"):
        status, answer = "needs_clarification", question
    elif result := state.get("tool_answer"):
        status, answer = "success", result
        action = state.get("action")
    else:
        status = "needs_clarification"
        answer = "화면 이동, 차트와 내 탭 변경, 주문서 작성 또는 종목 코드 조회를 요청해 주세요."

    return {
        "response": AgentResponse(
            request_id=state["request"].request_id, status=status, answer=answer, action=action
        )
    }
