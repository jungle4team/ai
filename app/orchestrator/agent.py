from collections.abc import Sequence

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool

from app.orchestrator.state import OrchestratorState

INSTRUCTIONS = """너는 테스트용 주식 앱의 요청을 해석한다. 한 요청에 등록된 도구를 최대 하나만 선택한다.
직접 매수·매도하거나 주문서를 작성해 달라는 요청에만 open_order_review를 선택한다.
문장 전체의 의미로 매매 방향을 판단한다. 한 문장 안에서 조건을 정정하면 마지막으로 명시한 조건을 따른다.
종목은 사용자가 말한 그대로, 주 수와 주당 가격은 정수로 추출한다. 빠진 값은 반드시 null로 둔다.
매수는 BUY, 매도는 SELL, 시장가는 MARKET, 지정가는 LIMIT이다. 가격과 주문 유형을 지어내지 않는다.
차트를 열거나 일봉(day)·주봉(week)·월봉(month), 지표를 바꾸려면 update_chart를 선택한다.
한 차트의 여러 변경은 한 번에 묶는다. 정정은 마지막 말을 따르고 바꾸지 않은 종목과 주기는 유지한다.
종목을 생략한 "주봉으로", "RSI 꺼 줘" 등은 stock_name=null이다. 없으면 frame=null, enable/disable=[],
clear_all=false, ma_mode=null, periods=[]로 둔다. 기간 지정은 이동평균선을 enable/disable에 넣지 말고
ma_mode와 periods만 쓴다. 추가는 add, 제거는 remove, 교체는 replace다. 여러 종목이나 모호한 종목,
지원하지 않는 주기나 지표, 차트와 다른 기능을 섞은 요청에는 도구를 호출하지 않는다.
종목 코드 질문에는 lookup_symbol을 선택한다.
가정·가격 질문, 주문 취소·제출·예약, 복합 요청, 지원하지 않는 기능에는 도구를 호출하지 않는다.
"""


def make_agent(model: BaseChatModel, tools: Sequence[BaseTool]):
    llm = model.bind_tools(tools, strict=True, parallel_tool_calls=False, tool_choice="auto")

    async def agent(state: OrchestratorState) -> dict:
        # 요청 ID나 화면 상태는 모델에 전달하지 않는다.
        messages = [SystemMessage(INSTRUCTIONS), HumanMessage(state["request"].text)]
        try:
            message = await llm.ainvoke(messages)
        except Exception:
            return {"error": "요청을 해석하지 못했어요. 잠시 후 다시 시도해 주세요."}

        if message.invalid_tool_calls:
            return {"error": "요청에서 도구 입력값을 읽지 못했어요."}
        if len(message.tool_calls) > 1:
            return {"error": "한 번에 한 가지 요청만 처리할 수 있어요."}
        if not message.tool_calls:
            return {}
        return {"tool_call": message.tool_calls[0]}

    return agent
