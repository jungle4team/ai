"""가상 발화로 실제 모델의 도구 선택과 인자를 확인한다. 명시적으로 켠 경우에만 과금된다."""

import os

import pytest
from langsmith import tracing_context

from app.common.schemas import AgentRequest
from app.orchestrator.graph import build_graph
from app.orchestrator.service import _configured_model
from app.tools.client.trade import QUESTIONS

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(os.getenv("RUN_LIVE_ORDER_TESTS") != "1", reason="실제 OpenAI API 호출"),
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


@pytest.mark.parametrize(
    "text",
    [
        "삼성전자 10주 매수 주문 7만 원으로 정정해 줘",
        "이미 넣어 둔 삼성전자 지정가 매수 주문 10주를 주당 7만 원으로 변경해 줘",
    ],
)
async def test_existing_order_change_skips_tools(ask, text):
    call, response = await ask(text)
    assert call is None
    assert response.status == "needs_clarification" and response.action is None


async def test_corrected_quantity_uses_current_chart(ask):
    call, response = await ask("10주, 아니 5주 사 줘")
    assert call["name"] == "open_order_review"
    assert call["args"] == dict(
        stock_name=None, side="BUY", quantity=5, order_type="REFERENCE", limit_price=None, venue=None
    )
    assert response.action.type == "request_limit_reference"
    assert response.action.params.symbol_source == "CURRENT_CHART"


@pytest.mark.parametrize(
    ("conditions", "quantity", "price"),
    [
        ("10주, 아니 5주 주당 7만 원", 5, 70000),
        ("1.5주 주당 7만 원", None, 70000),
        ("-2주 주당 7만 원", None, 70000),
        ("0주 주당 7만 원", None, 70000),
        ("10주 주당 70000.5원", 10, None),
        ("10주 주당 -70000원", 10, None),
        ("10주 주당 0원", 10, None),
        ("1.5만 주 주당 7만 원", 15000, 70000),
        ("3주 주당 7.5만 원", 3, 75000),
    ],
)
async def test_new_order_values(ask, conditions, quantity, price):
    call, response = await ask(f"삼성전자 {conditions}에 지정가로 매수해 줘")
    assert call["name"] == "open_order_review"
    assert call["args"] == dict(
        stock_name="삼성전자",
        side="BUY",
        quantity=quantity,
        order_type="LIMIT",
        limit_price=price,
        venue=None,
    )
    if quantity is None or price is None:
        assert response.status == "needs_clarification" and response.action is None
        assert response.answer == QUESTIONS["quantity" if quantity is None else "limit_price"]
    else:
        assert response.status == "success" and response.action.type == "open_order_review"
        assert response.action.params.quantity == quantity
        assert response.action.params.limit_price == price


@pytest.mark.parametrize(
    "text",
    ["카카오 2주 사지 마", "2주 사줘 아니 취소", "2주 매수하고 2주 매도", "카카오랑 네이버 2주 매수할래"],
)
async def test_non_orders_and_compound_orders_are_not_sent_to_frontend(ask, text):
    _, response = await ask(text)
    assert response.action is None
