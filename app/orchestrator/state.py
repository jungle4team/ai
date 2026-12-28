from typing import NotRequired, TypedDict

from langchain_core.messages import ToolCall

from app.agents.trade.schemas import OrderDraft
from app.common.schemas import AgentRequest, AgentResponse


class OrderFormAck(TypedDict):
    """주문서 입력란에 초안을 반영한 결과. 주문 접수나 체결과는 무관하다."""

    request_id: str
    applied: bool


class OrchestratorInput(TypedDict):
    """호출자가 도구 선택이나 화면 적용 결과를 직접 넣지 못하도록 입력을 제한한다."""

    request: AgentRequest


class OrchestratorState(OrchestratorInput):
    """시연 요청 한 건에서 모델의 호출 제안과 서버가 확인한 결과를 구분한다."""

    tool_call: NotRequired[ToolCall]
    tool_answer: NotRequired[str]
    clarification: NotRequired[str]
    order_draft: NotRequired[OrderDraft]
    form_ack: NotRequired[OrderFormAck]
    error: NotRequired[str]
    response: NotRequired[AgentResponse]


def get_form_applied(state: OrchestratorState) -> bool | None:
    """현재 요청의 화면 적용 결과만 읽는다. 응답이 없거나 다른 요청의 결과면 미확인이다."""
    ack = state.get("form_ack")
    if ack is None or ack["request_id"] != state["request"].request_id:
        return None
    return ack["applied"]
