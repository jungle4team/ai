from langchain_core.tools import tool

from app.agents.ui.schemas import ScreenPlan
from app.common.schemas import ClientAction
from app.tools.client import ClientToolResult


@tool(args_schema=ScreenPlan)
def control_screen(**plan) -> ClientToolResult:
    """화면 이동, 종목 띄우기, 블록과 내 탭 조작, 여러 화면 조작을 한 번에 요청한다."""
    return ClientToolResult(
        action=ClientAction(type="control_screen", params=ScreenPlan.model_validate(plan)),
        answer="화면 변경 요청을 준비했어요.",
    )
