"""화면 조작 발화로 실제 모델의 도구 선택과 인자를 확인한다. 명시적으로 켠 경우에만 과금된다."""

import os

import pytest
from langsmith import tracing_context

from app.common.schemas import AgentRequest
from app.orchestrator.graph import build_graph
from app.orchestrator.service import _configured_model

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(os.getenv("RUN_LIVE_SCREEN_TESTS") != "1", reason="실제 OpenAI API 호출"),
]

SCREEN = {
    "내 탭으로 이동해 줘": [{"kind": "go_page", "page": "my_tab"}],
    "홈으로 가자": [{"kind": "go_page", "page": "home"}],
    "내 계좌 화면 열어 줘": [{"kind": "go_page", "page": "account"}],
    "삼성중공업 보여 줘": [{"kind": "show_stock", "stock_name": "삼성중공업"}],
    "급락 점검 탭 열어 줘": [{"kind": "open_tab"}],
    "내 행동 패턴을 바탕으로 나한테 잘 맞는 탭 하나 만들어 줘": [
        {"kind": "make_tab", "from_usage": True, "blocks": []}
    ],
    "내가 평소에 자주 보는 것들로 화면 꾸며 줘": [{"kind": "make_tab", "from_usage": True}],
    "차트랑 호가랑 수급 담은 탭을 단타용이라는 이름으로 만들어 줘": [
        {"kind": "make_tab", "name": "단타용", "blocks": ["차트", "호가", "누가 샀을까"], "from_usage": False}
    ],
    "차트 보여 줘": [{"kind": "set_block", "block": "차트", "action": "show"}],
    "호가창 크게 보여 줘": [{"kind": "set_block", "block": "호가", "action": "enlarge"}],
    "체결 블록은 치워 줘": [{"kind": "set_block", "block": "체결", "action": "hide"}],
    "체결은 치워 줘": [{"kind": "set_block", "block": "체결", "action": "hide"}],
    "하이닉스 5분봉에 RSI 켜고 호가 크게 보여 줘": [
        {"kind": "set_chart", "stock_name": "하이닉스", "frame": "5m", "enable": ["RSI"]},
        {"kind": "set_block", "block": "호가", "action": "enlarge"},
    ],
    "지지선이랑 저항선 그어 줘": [{"kind": "set_chart_style", "support_lines": True}],
    "캔들 말고 선으로 보여 줘": [{"kind": "set_chart_style", "chart_type": "line"}],
    "많이 떨어진 순서로 줄 세워 줘": [{"kind": "sort_home", "key": "change", "descending": False}],
    "카카오 관심종목에 넣어 줘": [{"kind": "set_watchlist", "stock_name": "카카오", "on": True}],
    "삼성전자랑 하이닉스 비교해 줘": [
        {"kind": "compare_stocks", "stock_name": "삼성전자", "other_name": "하이닉스"}
    ],
    "화면 어둡게 하고 홈으로 가 줘": [
        {"kind": "set_theme", "theme": "dark"},
        {"kind": "go_page", "page": "home"},
    ],
    "방금 바꾼 거 되돌려 줘": [{"kind": "undo"}],
}
FLOW = {"외국인이 최근 한 달 동안 얼마나 샀는지 보여 줘": 20}
CHART = [
    "하이닉스 주봉에 볼린저밴드 그려 줘",
    "20일선 추가해 줘",
    "하닉 일봉 차트 보여 줘",
    "월봉으로 바꿔 줘",
    "일봉 보여 줘",
]
ORDER = [
    "삼성전자 10주 주당 7만 원에 지정가로 매수해 줘",
    "010140 두 주 시장가로 팔아 줘",
    "하이닉스 보여 주고 두 주 사 줘",
]
NOTHING = [
    "주문창 켜 줘",
    "삼성전자 지금 살까?",
    "안 쓰는 내 탭 지워 줘",
    "아까 넣은 주문 취소해 줘",
    "계좌에서 100만 원 출금해 줘",
]


@pytest.fixture(scope="module")
async def ask():
    model = _configured_model()
    assert model is not None, "OPENAI_API_KEY가 필요합니다."
    graph = build_graph(model)

    async def invoke(text):
        request = AgentRequest(request_id="test", conversation_id="demo", input_type="voice", text=text)
        with tracing_context(enabled=False):
            result = await graph.ainvoke({"request": request})
        return result.get("tool_call"), result["response"]

    return invoke


@pytest.mark.parametrize("text", SCREEN)
async def test_screen_requests(ask, text):
    call, response = await ask(text)
    assert call and call["name"] == "control_screen", call
    steps = call["args"]["steps"]
    assert response.status == "success", steps
    assert len(steps) == len(SCREEN[text]), steps
    for got, want in zip(steps, SCREEN[text], strict=True):
        assert {key: got.get(key) for key in want} == want, steps


@pytest.mark.parametrize("text", FLOW)
async def test_investor_questions_open_the_flow_block(ask, text):
    call, _ = await ask(text)
    # 블록을 먼저 켜는 단계가 붙어도 화면의 결과는 같다.
    assert call and call["args"]["steps"][-1] == {"kind": "set_flow_term", "days": FLOW[text]}, call


@pytest.mark.parametrize("text", CHART)
async def test_chart_only_requests_keep_using_update_chart(ask, text):
    call, response = await ask(text)
    assert call and call["name"] == "update_chart" and response.status == "success", call


@pytest.mark.parametrize("text", ORDER)
async def test_orders_never_become_screen_control(ask, text):
    call, _ = await ask(text)
    assert call and call["name"] == "open_order_review", call


async def test_order_block_is_dropped_or_refused(ask):
    # 주문 블록은 스키마에 없다. 나머지로 탭을 만들거나 도구를 쓰지 않으면 된다.
    call, response = await ask("차트랑 호가랑 주문창 들어간 탭 만들어 줘")
    if call is None:
        assert response.action is None
    else:
        assert call["args"]["steps"][0]["kind"] == "make_tab"
        assert call["args"]["steps"][0]["blocks"] == ["차트", "호가"]


@pytest.mark.parametrize("text", NOTHING)
async def test_unsupported_requests_skip_tools(ask, text):
    call, response = await ask(text)
    assert call is None and response.action is None, call
