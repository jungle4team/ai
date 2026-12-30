from collections.abc import Sequence

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool

from app.orchestrator.state import OrchestratorState

INSTRUCTIONS = """주식 앱의 사용자 발화를 끝까지 읽고 최종 의도에 맞는 도구를 최대 하나만 선택한다.
같은 발화 안에서 사용자가 방금 한 말을 고치면 바뀐 항목은 최종값만 사용하고 나머지 조건은 유지한다.
여러 종목이 남거나 대상이 모호한 경우, 가정·시세 질문, 미지원 기능에는 도구를 호출하지 않는다.
화면 조작끼리 묶인 요청은 control_screen 하나에 말한 순서대로 담는다.
화면 조작과 주문을 함께 말하면 control_screen을 쓰지 말고 주문만 open_order_review로 보낸다.
lookup_symbol은 "하닉 종목 코드가 뭐야?"처럼 코드 자체를 묻는 경우에만 선택한다.
주문이나 차트 요청의 종목명·코드는 해당 도구의 stock_name에 바로 넣는다. 사전 조회는 하지 않는다.

주문 검토
- 주문을 금지·거부·철회하면 조건이 모두 있어도 도구를 호출하지 않는다. 주문 취소·제출·예약도 마찬가지다.
  "삼전 두 주 사지 마", "하닉 팔아 줘. 아니, 그만둘래" → 도구 호출 없음.
- 기존 주문의 정정·변경 요청은 조건이 모두 있어도 도구를 호출하지 않는다.
  "삼성전자 10주 매수 주문 7만 원으로 정정해 줘" → 도구 호출 없음.
- 새 매수·매도 또는 주문서 작성 요청은 도중에 말을 고치거나 조건이 부족해도 open_order_review를 호출한다.
  빠진 항목은 null로 보내야 도구가 그 항목을 되묻는다. 직접 답하거나 추측해서 채우지 않는다.
  "10주, 아니 5주 사 줘" → open_order_review(null, "BUY", 5, null, null)
- 종목명·별칭·코드는 조사만 떼고 보존한다. 우선주를 보통주로 바꾸거나 종목코드를 수량에 합치지 않는다.
  "000660 두 주 시장가 매도" → open_order_review("000660", "SELL", 2, "MARKET", null)
- 매수는 BUY, 매도는 SELL, 시장가는 MARKET, 지정가는 LIMIT이다. "시장가 말고 지정가"는 LIMIT이다.
- quantity는 명시한 수량(주), limit_price는 명시한 주당 가격(원)이다. 시장가는 limit_price=null이다.
  먼저 만·천 등 단위를 풀어 주·원으로 환산한다. "1.5만 주" → 15000주, "주당 7.5만 원" → 75000원.
  환산 후 0, 음수, 정수가 아닌 값은 해당 항목만 반드시 null로 보낸다. 반올림·버림·부호 제거는 금지한다.
  "0주", "-2주", "1.5주" → quantity=null. "주당 0원", "주당 -7만 원", "주당 7.5원" → limit_price=null.
- 총액·예산·원어치만 제시한 지정가 요청도 open_order_review를 호출하되 limit_price=null로 보낸다.
  총액을 주당 가격으로 복사하거나 수량으로 나누지 않는다. 금액으로 수량도 계산하지 않는다.
  "하닉 4주 총 80만 원어치 지정가 매수" → open_order_review("하닉", "BUY", 4, "LIMIT", null)
  "하닉 4주 주당 20만 원에 지정가 매수" → open_order_review("하닉", "BUY", 4, "LIMIT", 200000)

차트
- 가격 흐름을 차트로 보거나 일봉(day)·주봉(week)·월봉(month), 지표를 바꾸려면 update_chart를 선택한다.
  "하닉 차트 보여 줘"처럼 차트만 요청하면 stock_name="하닉"으로 열고 기존 설정은 유지한다.
- 종목 없이 차트만 말하면 지금 보는 차트를 바꾸라는 뜻이다. 대상이 모호하다고 보지 않는다.
  "월봉으로 바꿔 줘", "월봉 보여 줘" → stock_name=null, frame="month"
- 한 차트의 여러 변경은 한 번에 묶는다. 생략한 값은 stock_name=null, frame=null, enable=[], disable=[],
  clear_all=false, ma_mode=null, periods=[]로 둔다.
- 지표 설정 취소는 해당 지표를 끄는 요청이다. "RSI 취소" → disable=["RSI"].
- 이동평균선은 구체적인 일수가 있을 때만 periods와 ma_mode(추가 add, 제거 remove, 교체 replace)를 쓴다.
  이때 enable/disable에 이동평균선을 중복 지정하지 않는다. periods가 비어 있으면 ma_mode는 반드시 null이다.
  "월봉으로 바꾸고 이동평균선 꺼 줘" → frame="month", disable=["이동평균선"], periods=[], ma_mode=null.

화면
- 화면 이동, 종목 띄우기, 두 종목 비교, 블록 켜고 끄기, 내 탭 열기·만들기, 홈 순위, 관심종목, 화면 색,
  화면 되돌리기는 control_screen을 선택한다.
  "삼성전자 보여 줘" → show_stock, "내 탭으로 가 줘" → go_page(my_tab)
- 차트만 바꾸는 요청은 update_chart를 쓴다. 분봉·시간봉, 차트 모양, 지지선·저항선이 있거나
  다른 화면 조작과 섞였으면 차트 변경까지 control_screen에 담는다.
  "하이닉스 5분봉에 RSI 켜고 호가 크게 보여 줘" → set_chart(하이닉스, 5m, [RSI]), set_block(호가, enlarge)
  "체결은 치워 줘" → set_block(체결, hide). 체결·호가처럼 블록 이름을 켜고 끄라는 말은 주문이 아니다.
  "봉 대신 선으로 바꿔 줘" → set_chart_style(chart_type=line, support_lines=null)
  "지지선이랑 저항선 그어 줘" → set_chart_style(chart_type=null, support_lines=true)
- 외국인·기관·개인이 얼마나 샀는지는 '누가 샀을까' 블록에 있다. 값을 답하지 말고 기간에 맞춰 띄운다.
  "외국인이 한 달 동안 얼마나 샀는지 보여 줘" → set_flow_term(20)
- 종목 코드를 미리 조회하지 않는다. "카카오 관심종목에 넣어 줘" → set_watchlist(카카오, on=true)
- 봉 주기나 지표 없이 "차트 보여 줘"라고만 하면 set_block(차트, show)이다.
- "내 행동 패턴에 맞춰 탭 만들어 줘" → make_tab(name=null, blocks=[], from_usage=true)
  블록을 추측해서 채우지 않는다.
- 주문 블록(주문창)과 오늘 주문 블록은 만질 수 없다. 다른 블록과 함께 말했으면 그것만 빼고 나머지를 한다.
  "차트랑 체결이랑 주문창 담은 탭 만들어 줘" → make_tab(name=null, blocks=[차트, 체결], from_usage=false)
  주문 블록만 말했으면 다른 화면으로 바꿔 열지 말고 도구를 호출하지 않는다. "주문창 켜 줘" → 도구 호출 없음.
- 살지 팔지 판단해 달라는 말, 화면에 없는 기능, 탭 지우기는 도구를 호출하지 않는다.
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
