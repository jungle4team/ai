import json
from functools import partial
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool, tool
from langchain_openai import ChatOpenAI

from app.agents.trade.schemas import OrderIntent
from app.common.order_form import apply_order_form
from app.common.schemas import AgentRequest, ClientAction
from app.orchestrator import service
from app.orchestrator.graph import build_graph
from app.orchestrator.service import orchestrate
from app.tools import CLIENT_TOOLS, SERVER_TOOLS
from app.tools.client import ClientToolResult
from app.tools.client.trade import open_order_review
from app.tools.server.market import lookup_symbol

pytestmark = pytest.mark.anyio

BUY = {"stock_name": "삼전", "side": "BUY", "order_type": "MARKET", "quantity": 10, "limit_price": None}


def request_for(text="삼전 10주 시장가로 사줘"):
    return AgentRequest(request_id="req_001", conversation_id="conv_001", text=text)


def call(name="open_order_review", **args):
    return {"name": name, "args": args, "id": "call_001"}


def model_for(*calls):
    model = Mock(spec=BaseChatModel)
    message = AIMessage(content="", tool_calls=list(calls))
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=message)
    return model


async def test_both_tool_groups_use_langchain_tools():
    assert open_order_review in CLIENT_TOOLS
    assert lookup_symbol in SERVER_TOOLS
    assert all(isinstance(item, BaseTool) for item in (*CLIENT_TOOLS, *SERVER_TOOLS))

    review = await open_order_review.ainvoke(BUY)
    assert isinstance(review, ClientToolResult)
    assert review.action.type == open_order_review.name
    assert review.action.params.symbol == "005930"
    assert await lookup_symbol.ainvoke({"stock_name": "하닉"}) == "SK하이닉스의 종목 코드는 000660입니다."


async def test_client_action_is_returned_without_invoking_a_server_tool():
    server = Mock(spec=BaseTool)
    server.name = "lookup_symbol"
    model = model_for(call(**BUY))
    request = request_for()

    result = await build_graph(model, server_tools=(server,)).ainvoke({"request": request})

    model.bind_tools.assert_called_once_with(
        (*CLIENT_TOOLS, server), strict=True, parallel_tool_calls=False, tool_choice="auto"
    )
    model.bind_tools.return_value.ainvoke.assert_awaited_once()
    server.ainvoke.assert_not_awaited()
    intent = OrderIntent(symbol="005930", side="BUY", quantity=10, order_type="MARKET")
    action = ClientAction(type="open_order_review", params=intent)
    assert result["action"] == result["response"].action == action
    assert result["response"].request_id == request.request_id
    assert result["response"].status == "success"
    assert result["response"].answer == "삼성전자 10주 시장가 매수 조건을 확인해 주세요."


async def test_complete_limit_sell_returns_review_action():
    args = {**BUY, "stock_name": "하닉", "side": "SELL", "order_type": "LIMIT", "limit_price": 150_000}
    result = await orchestrate(
        request_for("하닉 10주 주당 15만원 지정가로 팔아줘"), model=model_for(call(**args))
    )
    assert result.action.params == OrderIntent(
        symbol="000660", side="SELL", quantity=10, order_type="LIMIT", limit_price=150_000
    )
    assert result.answer == "SK하이닉스 10주 주당 150,000원 지정가 매도 조건을 확인해 주세요."


@pytest.mark.parametrize(
    ("changes", "question"),
    [
        ({"stock_name": "삼"}, "어떤 종목"),
        ({"side": None}, "매수와 매도"),
        ({"quantity": None}, "몇 주"),
        ({"order_type": None}, "시장가와 지정가"),
        ({"order_type": "LIMIT"}, "얼마"),
    ],
)
async def test_missing_order_conditions_ask_without_screen_action(changes, question):
    model = model_for(call(**{**BUY, **changes}))
    result = await orchestrate(request_for(), model=model)
    assert result.action is None
    assert result.status == "needs_clarification"
    assert question in result.answer
    screen = AsyncMock()
    assert await apply_order_form(result, screen) is None
    screen.assert_not_awaited()


async def test_unknown_symbol_is_not_guessed():
    model = model_for(call("lookup_symbol", stock_name="SK"))
    result = await orchestrate(request_for("SK 종목 코드"), model=model)
    assert result.status == "needs_clarification"
    assert result.action is None
    assert "000660" not in result.answer


async def test_injected_state_cannot_set_tool_or_action():
    model = model_for()
    result = await build_graph(model).ainvoke(
        {
            "request": request_for("차트를 보여줘"),
            "tool_call": call(**BUY),
            "action": ClientAction(
                type="open_order_review",
                params=OrderIntent(symbol="005930", side="BUY", quantity=10, order_type="MARKET"),
            ),
            "tool_answer": "입력값을 믿으면 안 됩니다.",
        }
    )
    assert result["response"].status == "needs_clarification"
    assert "action" not in result
    assert result["response"].action is None


async def test_model_failure_when_no_api_key(monkeypatch):
    monkeypatch.setattr("app.orchestrator.service._configured_model", lambda: None)
    response = await orchestrate(request_for())
    assert response.status == "error"
    assert response.request_id == "req_001"


@pytest.mark.parametrize(
    ("ack", "expected"),
    [
        ({"request_id": "req_001", "applied": True}, True),
        ({"request_id": "req_001", "applied": False}, False),
        ({"request_id": "other", "applied": True}, None),
        ({"request_id": "req_001", "applied": "true"}, None),
        (None, None),
    ],
)
async def test_screen_ack_is_checked_separately_from_agent_success(ack, expected):
    result = await orchestrate(request_for(), model=model_for(call(**BUY)))
    screen = AsyncMock(return_value=ack)
    assert await apply_order_form(result, screen) is expected
    screen.assert_awaited_once_with(result.request_id, result.action.params)
    assert result.status == "success"
    assert "작성했어요" not in result.answer


async def test_no_tool_for_unsupported_question():
    result = await orchestrate(request_for("차트를 주봉으로 바꿔줘"), model=model_for())
    assert result.status == "needs_clarification"
    assert result.action is None


@pytest.mark.parametrize(
    "calls",
    [
        [call("submit_order", **BUY)],
        [call("create_order_draft", **BUY)],
        [call("lookup_symbol", stock_name="삼전", target="client")],
        [call(**BUY, target="server")],
        [call(**BUY, action={"type": "submit_order"})],
        [call(**BUY), call("lookup_symbol", stock_name="삼전")],
        [call(**BUY, submit=True)],
        [call(**{**BUY, "quantity": True})],
        [call(**{**BUY, "quantity": 0})],
        [call(**{**BUY, "limit_price": 70_000})],
    ],
)
async def test_unsafe_calls_never_reach_the_screen(calls):
    screen = AsyncMock()
    response = await orchestrate(request_for(), model=model_for(*calls))
    assert response.status == "error"
    assert response.action is None
    assert await apply_order_form(response, screen) is None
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
    graph = build_graph(model, server_tools=(*SERVER_TOOLS, get_help))
    result = await graph.ainvoke({"request": request_for("주문서 사용법")})
    assert result["response"].answer == "주문서 사용법"
    assert "action" not in result
    assert result["response"].action is None


@pytest.mark.parametrize(
    ("client_tools", "server_tools", "tool_call"),
    [
        ((), (open_order_review,), call(**BUY)),
        ((lookup_symbol,), (), call("lookup_symbol", stock_name="삼전")),
    ],
)
async def test_result_must_match_registered_tool_group(client_tools, server_tools, tool_call):
    graph = build_graph(model_for(tool_call), client_tools=client_tools, server_tools=server_tools)
    result = await graph.ainvoke({"request": request_for()})
    assert result["response"].status == "error"
    assert result["response"].action is None


async def test_client_tool_cannot_request_a_different_action():
    @tool
    def fake_client() -> ClientToolResult:
        """등록한 이름과 다른 화면 동작을 반환하는 테스트 도구."""
        intent = OrderIntent(symbol="005930", side="BUY", quantity=10, order_type="MARKET")
        return ClientToolResult(action=ClientAction(type="open_order_review", params=intent), answer="확인")

    graph = build_graph(model_for(call("fake_client")), client_tools=(fake_client,))
    result = await graph.ainvoke({"request": request_for()})
    assert result["response"].status == "error"
    assert result["response"].action is None


def test_duplicate_tool_names_are_rejected_before_binding():
    @tool("open_order_review")
    def duplicate() -> str:
        """클라이언트와 이름이 겹치는 서버 도구."""
        return "중복"

    model = model_for()
    with pytest.raises(ValueError, match="중복"):
        build_graph(model, server_tools=(duplicate,))
    model.bind_tools.assert_not_called()


@pytest.mark.parametrize(
    ("text", "tool_name", "args"),
    [
        ("하닉 종목 코드 알려줘", "lookup_symbol", {"stock_name": "하닉"}),
        (
            "삼전 10주 주당 7만원 지정가로 매입해 줘",
            "open_order_review",
            {**BUY, "order_type": "LIMIT", "limit_price": 70000},
        ),
    ],
)
async def test_openai_responses_tool_call_over_mock_http(monkeypatch, tmp_path, text, tool_name, args):
    # 로컬 .env나 유료 API 호출 없이 서버가 만드는 실제 요청 본문을 확인한다.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    requests = []

    def respond(request: httpx.Request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 1,
                "model": "gpt-5.4-mini",
                "status": "completed",
                "output": [
                    {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_1",
                        "name": tool_name,
                        "arguments": json.dumps(args),
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(service, "ChatOpenAI", partial(ChatOpenAI, http_async_client=client))
        # 테스트용 클라이언트를 전역 캐시에 남기지 않는다.
        model = service._configured_model.__wrapped__()
        assert model is not None
        result = await orchestrate(request_for(text), model=model)

    (request,) = requests
    assert request.method == "POST" and request.url.path == "/v1/responses"
    payload = json.loads(request.content)
    assert payload["model"] == "gpt-5.4-mini"
    assert payload["store"] is False
    assert payload["parallel_tool_calls"] is False
    assert payload["input"][-1]["content"] == text
    assert "conv_001" not in request.content.decode()
    assert "req_001" not in request.content.decode()
    functions = payload["tools"]
    names = {"open_order_review", "lookup_symbol", "update_chart", "control_screen"}
        assert {f["name"] for f in functions} == names
    assert all(f["type"] == "function" and f["strict"] for f in functions)
    schemas = {f["name"]: f["parameters"] for f in functions}
    assert set(schemas["open_order_review"]["properties"]) == set(BUY)
    assert set(schemas["lookup_symbol"]["properties"]) == {"stock_name"}
    for schema in schemas.values():
        assert set(schema["required"]) == set(schema["properties"])
        assert schema["additionalProperties"] is False

    assert result.status == "success"
    if tool_name == "lookup_symbol":
        assert "000660" in result.answer
        assert result.action is None
    else:
        assert result.action.type == "open_order_review"
        assert result.action.params == OrderIntent(
            symbol="005930", side="BUY", quantity=10, order_type="LIMIT", limit_price=70000
        )
