from collections.abc import Mapping

from langchain_core.tools import BaseTool, ToolException
from pydantic import ValidationError

from app.orchestrator.state import OrchestratorState
from app.tools.client import ClientToolResult


def make_executor(
    client_tools: Mapping[str, BaseTool],
    server_tools: Mapping[str, BaseTool],
):
    async def execute_tool(state: OrchestratorState) -> dict:
        call = state["tool_call"]
        name, args = call["name"], call["args"]
        tool = client_tools.get(name) or server_tools.get(name)
        if tool is None:
            return {"error": "허용되지 않은 도구입니다."}

        try:
            # 모델이 변경할 수 없는 실행 설정으로 원문을 전달한다.
            config = None
            if name == "open_order_review":
                config = {"configurable": {"order_text": state["request"].text}}
            result = await tool.ainvoke(args, config=config)
        except ToolException as exc:
            return {"clarification": str(exc)}
        except ValidationError:
            return {"error": "입력값을 확인해 주세요. 요청을 처리하지 않았어요."}
        except Exception:
            return {"error": "요청한 기능을 실행하지 못했어요."}

        if name in client_tools:
            allowed = {name}
            if name == "open_order_review":
                allowed.add("request_limit_reference")
            if not isinstance(result, ClientToolResult) or result.action.type not in allowed:
                return {"error": "요청한 화면 동작을 확인하지 못했어요."}
            return {"action": result.action, "tool_answer": result.answer}

        if not isinstance(result, str) or not result.strip():
            return {"error": "도구의 처리 결과를 확인하지 못했어요."}
        return {"tool_answer": result}

    return execute_tool
