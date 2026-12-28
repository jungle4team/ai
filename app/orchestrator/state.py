from typing import NotRequired, TypedDict

from app.common.schemas import AgentRequest, AgentResponse


class OrchestratorState(TypedDict):
    """차트 시연에서 한 요청을 처리하는 동안 노드끼리 공유하는 값."""

    request: AgentRequest
    symbol: NotRequired[str]
    interval: NotRequired[str]
    # 키가 없으면 적용 여부 미확인, False면 화면에서 적용 실패를 확인한 상태다.
    chart_applied: NotRequired[bool]
    response: NotRequired[AgentResponse]
