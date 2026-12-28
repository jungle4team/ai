import pytest
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from app.common.schemas import AgentRequest, AgentResponse
from app.orchestrator.state import OrchestratorState


def test_blank_command_is_rejected():
    with pytest.raises(ValidationError):
        AgentRequest(request_id="req_001", conversation_id="conv_001", text="  ")


def test_chart_state_keeps_request_until_response():
    request = AgentRequest(
        request_id="req_001", conversation_id="conv_001", text="삼성전자 차트를 주봉으로 바꿔줘"
    )
    initial: OrchestratorState = {"request": request}

    # 실제 차트 모듈과 화면 대신 테스트 노드가 각 단계의 변경분만 반환한다.
    def report_failure(state: OrchestratorState):
        return {
            "response": AgentResponse(
                request_id=state["request"].request_id, status="error", answer="차트 변경에 실패했어요."
            )
        }

    builder = StateGraph(OrchestratorState)
    builder.add_node("parse_chart", lambda state: {"symbol": "005930", "interval": "1w"})
    builder.add_node("receive_ack", lambda state: {"chart_applied": False})
    builder.add_node("report_failure", report_failure)
    builder.add_edge(START, "parse_chart")
    builder.add_edge("parse_chart", "receive_ack")
    builder.add_edge("receive_ack", "report_failure")
    builder.add_edge("report_failure", END)

    graph = builder.compile()
    start, parsed, failed, finished = graph.stream(initial, stream_mode="values")

    assert start == {"request": request}
    assert parsed == {**start, "symbol": "005930", "interval": "1w"}
    assert failed == {**parsed, "chart_applied": False}
    assert "response" not in failed
    assert finished["response"].model_dump() == {
        "request_id": request.request_id,
        "status": "error",
        "answer": "차트 변경에 실패했어요.",
    }
