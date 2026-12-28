from langchain_core.tools import tool

from app.agents.chart.schemas import ChartParams
from app.common.schemas import ClientAction
from app.tools.client import ClientToolResult


@tool(args_schema=ChartParams)
def update_chart(**settings) -> ClientToolResult:
    """한 종목의 차트를 열거나 봉 주기·지표·이동평균선을 함께 변경한다."""
    params = ChartParams.model_validate(settings)
    return ClientToolResult(
        action=ClientAction(type="update_chart", params=params),
        answer="차트 변경 요청을 준비했어요.",
    )
