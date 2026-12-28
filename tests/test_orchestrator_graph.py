import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

from app.agents.trade.schemas import OrderDraft
from app.common.schemas import AgentRequest
from app.orchestrator.graph import build_graph
from app.orchestrator.service import orchestrate
from app.tools import DEMO_TOOLS

pytestmark = pytest.mark.anyio

BUY = {"stock_name": "삼전", "side": "BUY", "order_type": "MARKET", "quantity": 10, "limit_price": None}


def request_for(text="삼전 10주 시장가로 사줘"):
    return AgentRequest(request_id="req_001", conversation_id="conv_001", text=text)


def call(name="create_order_draft", **args):
    return {"name": name, "args": args, "id": "call_001"}


def model_for(*calls):
    model = Mock(spec=BaseChatModel)
    message = AIMessage(content="", tool_calls=list(calls))
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=message)
    return model


async def test_trade_draft_and_matching_screen_ack():
    model = model_for(call(**BUY))
    screen = AsyncMock(return_value={"request_id": "req_001", "applied": True})
    request = request_for()

    result = await build_graph(model, apply_form=screen).ainvoke({"request": request})

    model.bind_tools.assert_called_once_with(
        DEMO_TOOLS, strict=True, parallel_tool_calls=False, tool_choice="auto"
    )
    model.bind_tools.return_value.ainvoke.assert_awaited_once()
    draft = OrderDraft(symbol="005930", side="BUY", quantity=10, order_type="MARKET")
    assert result["order_draft"] == draft
    screen.assert_awaited_once_with(request.request_id, draft)
    assert result["response"].request_id == request.request_id
    assert result["response"].status == "success"
    assert "주문서" in result["response"].answer


async def test_partial_draft_shows_known_values_and_asks_for_missing_quantity():
    model = model_for(call(**{**BUY, "side": "SELL", "quantity": None}))
    screen = AsyncMock(return_value={"request_id": "req_001", "applied": True})

    result = await orchestrate(request_for("삼전 시장가로 팔아줘"), model=model, apply_form=screen)

    draft = screen.await_args.args[1]
    assert draft == OrderDraft(symbol="005930", side="SELL", order_type="MARKET")
    assert draft.missing_fields == ["quantity"]
    assert result.status == "needs_clarification"
    assert "몇 주" in result.answer


async def test_unknown_symbol_is_not_guessed():
    model = model_for(call("lookup_symbol", stock_name="SK"))
    result = await orchestrate(request_for("SK 종목 코드"), model=model)
    assert result.status == "needs_clarification"
    assert "000660" not in result.answer


async def test_injected_state_cannot_set_tool_or_ack():
    model = model_for()
    screen = AsyncMock()
    result = await build_graph(model, apply_form=screen).ainvoke(
        {
            "request": request_for("차트를 보여줘"),
            "tool_call": call(**BUY),
            "form_ack": {"request_id": "req_001", "applied": True},
        }
    )
    assert result["response"].status == "needs_clarification"
    assert "form_ack" not in result
    screen.assert_not_awaited()


async def test_missing_price_stays_blank_and_market_is_not_assumed():
    model = model_for(call(**{**BUY, "order_type": "LIMIT"}))
    screen = AsyncMock(return_value={"request_id": "req_001", "applied": True})
    result = await orchestrate(request_for("삼성전자 10주 지정가 매수"), model=model, apply_form=screen)
    assert screen.await_args.args[1].limit_price is None
    assert result.status == "needs_clarification"
    assert "얼마" in result.answer


async def test_model_failure_when_no_api_key(monkeypatch):
    monkeypatch.setattr("app.orchestrator.service._configured_model", lambda: None)
    response = await orchestrate(request_for())
    assert response.status == "error"
    assert response.request_id == "req_001"


@pytest.mark.parametrize(
    "ack",
    [
        None,
        {"request_id": "req_001", "applied": False},
        {"request_id": "other", "applied": True},
        {"request_id": "req_001", "applied": "true"},
    ],
)
async def test_no_success_without_confirmed_screen_update(ack):
    screen = AsyncMock(return_value=ack) if ack is not None else None
    result = await orchestrate(request_for(), model=model_for(call(**BUY)), apply_form=screen)
    assert result.status == "error"
    assert "작성했어요" not in result.answer


async def test_no_tool_for_unsupported_question():
    screen = AsyncMock()
    result = await orchestrate(request_for("차트를 주봉으로 바꿔줘"), model=model_for(), apply_form=screen)
    assert result.status == "needs_clarification"
    screen.assert_not_awaited()


@pytest.mark.parametrize(
    "calls",
    [
        [call("submit_order", **BUY)],
        [call(**BUY), call("lookup_symbol", stock_name="삼전")],
        [call(**BUY, submit=True)],
        [call(**{**BUY, "quantity": True})],
        [call(**{**BUY, "quantity": 0})],
        [call(**{**BUY, "limit_price": 70_000})],
    ],
)
async def test_unsafe_calls_never_reach_the_screen(calls):
    screen = AsyncMock()
    response = await orchestrate(request_for(), model=model_for(*calls), apply_form=screen)
    assert response.status == "error"
    screen.assert_not_awaited()


async def test_model_failure_does_not_leak_error_or_retry():
    model = model_for()
    model.bind_tools.return_value.ainvoke.side_effect = TimeoutError("PRIVATE")
    result = await orchestrate(request_for(), model=model)
    assert result.status == "error"
    assert "PRIVATE" not in result.answer
    model.bind_tools.return_value.ainvoke.assert_awaited_once()


async def test_another_tool_can_be_registered_without_adding_nodes():
    @tool
    def get_help(topic: str) -> str:
        """테스트용 도움말."""
        return f"{topic} 사용법"

    model = model_for(call("get_help", topic="주문서"))
    graph = build_graph(model, tools=(*DEMO_TOOLS, get_help))
    result = await graph.ainvoke({"request": request_for("주문서 사용법")})
    assert result["response"].answer == "주문서 사용법"
    assert "order_draft" not in result


async def test_openai_tool_call_over_mock_http():
    # 인증키나 외부 API 없이 실제 ChatOpenAI 직렬화와 결과 파싱까지 확인한다.
    def respond(request: httpx.Request):
        payload = json.loads(request.content)
        functions = [t["function"] for t in payload["tools"]]
        assert {f["name"] for f in functions} == {"create_order_draft", "lookup_symbol"}
        assert all(f["strict"] for f in functions)
        assert payload["parallel_tool_calls"] is False
        assert payload["store"] is False
        assert payload["messages"][-1]["content"] == "하닉 종목 코드 알려줘"
        assert "conv_001" not in request.content.decode()
        function = {"name": "lookup_symbol", "arguments": json.dumps({"stock_name": "하닉"})}
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"type": "function", "id": "c1", "function": function}],
        }
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "created": 0,
                "model": "gpt-5-mini",
                "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "tool_calls", "message": message}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(
            api_key="test-only", model="gpt-5-mini", http_async_client=client, max_retries=0, store=False
        )
        screen = AsyncMock()
        result = await orchestrate(request_for("하닉 종목 코드 알려줘"), model=model, apply_form=screen)

    assert result.status == "success"
    assert "000660" in result.answer
    screen.assert_not_awaited()
