from typing import NotRequired, TypedDict

from langchain_core.messages import ToolCall

from app.common.schemas import AgentRequest, AgentResponse, ClientAction


class OrchestratorInput(TypedDict):
    """호출자가 도구 선택이나 실행 결과를 직접 넣지 못하도록 입력을 제한한다."""

    request: AgentRequest


class OrchestratorState(OrchestratorInput):
    """시연 요청 한 건에서 모델의 호출 제안과 서버가 확인한 결과를 구분한다."""

    tool_call: NotRequired[ToolCall]
    tool_answer: NotRequired[str]
    clarification: NotRequired[str]
    action: NotRequired[ClientAction]
    error: NotRequired[str]
    response: NotRequired[AgentResponse]
