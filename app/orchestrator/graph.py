from collections.abc import Sequence

from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph

from app.orchestrator.agent import make_agent
from app.orchestrator.executor import make_executor
from app.orchestrator.response import build_response
from app.orchestrator.state import OrchestratorInput, OrchestratorState
from app.tools import CLIENT_TOOLS, SERVER_TOOLS


def build_graph(
    model: BaseChatModel,
    *,
    client_tools: Sequence[BaseTool] = CLIENT_TOOLS,
    server_tools: Sequence[BaseTool] = SERVER_TOOLS,
):
    """한 번 판단하고, 화면 동작을 준비하거나 서버 도구를 실행한다."""
    clients = {tool.name: tool for tool in client_tools}
    servers = {tool.name: tool for tool in server_tools}
    tools = (*client_tools, *server_tools)
    if len(clients.keys() | servers.keys()) != len(tools):
        raise ValueError("도구 이름이 중복되었습니다.")

    builder = StateGraph(OrchestratorState, input_schema=OrchestratorInput)
    builder.add_node("agent", make_agent(model, tools))
    builder.add_node("execute_tool", make_executor(clients, servers))
    builder.add_node("build_response", build_response)

    builder.add_edge(START, "agent")
    builder.add_conditional_edges(
        "agent",
        lambda state: "execute_tool" if "tool_call" in state else "build_response",
        ["execute_tool", "build_response"],
    )
    builder.add_edge("execute_tool", "build_response")
    builder.add_edge("build_response", END)
    return builder.compile()
