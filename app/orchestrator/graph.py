from collections.abc import Sequence

from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph

from app.orchestrator.agent import make_agent
from app.orchestrator.executor import ApplyForm, make_executor
from app.orchestrator.response import build_response, build_text_response
from app.orchestrator.state import OrchestratorInput, OrchestratorState
from app.tools import DEMO_TOOLS


def build_graph(
    model: BaseChatModel,
    *,
    tools: Sequence[BaseTool] = DEMO_TOOLS,
    apply_form: ApplyForm | None = None,
    text_response: bool = False,
):
    """한 번 판단하고, 허용된 도구를 최대 한 번 실행한 뒤 Python으로 응답한다."""
    registry = {tool.name: tool for tool in tools}
    if len(registry) != len(tools):
        raise ValueError("도구 이름이 중복되었습니다.")

    builder = StateGraph(OrchestratorState, input_schema=OrchestratorInput)
    builder.add_node("agent", make_agent(model, tools))
    builder.add_node("execute_tool", make_executor(registry, apply_form))
    builder.add_node("build_response", build_text_response if text_response else build_response)

    builder.add_edge(START, "agent")
    builder.add_conditional_edges(
        "agent",
        lambda state: "execute_tool" if "tool_call" in state else "build_response",
        ["execute_tool", "build_response"],
    )
    builder.add_edge("execute_tool", "build_response")
    builder.add_edge("build_response", END)
    return builder.compile()
