import asyncio
from collections.abc import Awaitable, Callable, Mapping

from langchain_core.tools import BaseTool, ToolException
from pydantic import TypeAdapter, ValidationError

from app.agents.trade.schemas import OrderDraft
from app.orchestrator.state import OrchestratorState, OrderFormAck

ApplyForm = Callable[[str, OrderDraft], Awaitable[OrderFormAck]]
_ack_adapter = TypeAdapter(OrderFormAck)


def make_executor(tools: Mapping[str, BaseTool], apply_form: ApplyForm | None):
    async def execute_tool(state: OrchestratorState) -> dict:
        call = state["tool_call"]
        tool = tools.get(call["name"])
        if tool is None:
            return {"error": "허용되지 않은 도구입니다."}

        try:
            result = await tool.ainvoke(call["args"])
        except ToolException as exc:
            return {"clarification": str(exc)}
        except ValidationError:
            return {"error": "입력값을 확인해 주세요. 요청을 처리하지 않았어요."}
        except Exception:
            return {"error": "요청한 기능을 실행하지 못했어요."}

        if isinstance(result, str):
            return {"tool_answer": result}
        if not isinstance(result, OrderDraft):
            return {"error": "도구의 처리 결과를 확인하지 못했어요."}

        if apply_form is None or not result.model_dump(exclude_none=True):
            return {"order_draft": result}
        try:
            ack = await asyncio.wait_for(apply_form(state["request"].request_id, result), timeout=5)
            return {"order_draft": result, "form_ack": _ack_adapter.validate_python(ack, strict=True)}
        except Exception:
            return {"order_draft": result, "error": "주문서 화면 반영을 확인하지 못했어요."}

    return execute_tool
