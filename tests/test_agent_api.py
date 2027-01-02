from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage

from app.common.schemas import AgentRequest, AgentResponse
from app.main import app
from app.orchestrator import service

pytestmark = pytest.mark.anyio

ORDER = {"stock_name": "삼전", "side": "BUY", "quantity": 10, "order_type": "MARKET", "limit_price": None}


async def post_request(body):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/agent/requests", json=body)


@pytest.mark.parametrize(
    ("text", "tool", "args", "status"),
    [
        ("삼전 10주 시장가로 사줘", "open_order_review", ORDER, "success"),
        ("삼전 시장가로 사줘", "open_order_review", {**ORDER, "quantity": None}, "needs_clarification"),
        ("하닉 종목 코드 알려줘", "lookup_symbol", {"stock_name": "하닉"}, "success"),
        ("삼전 0주 시장가로 사줘", "open_order_review", {**ORDER, "quantity": 0}, "error"),
    ],
)
async def test_http_and_voice_use_the_same_contract(monkeypatch, text, tool, args, status):
    model = Mock(spec=BaseChatModel)
    message = AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": "c1"}])
    invoke = AsyncMock(return_value=message)
    model.bind_tools.return_value.ainvoke = invoke
    monkeypatch.setattr(service, "_configured_model", lambda: model)

    common = {"conversation_id": "conv_001", "text": text}
    http = await post_request({**common, "request_id": "req_text", "input_type": "text"})
    voice = await service.orchestrate(AgentRequest(**common, request_id="req_voice", input_type="voice"))

    assert http.status_code == 200
    assert isinstance(voice, AgentResponse)
    assert voice.status == status
    assert voice.request_id == "req_voice"
    assert http.json() == {**voice.model_dump(mode="json"), "request_id": "req_text"}
    assert set(http.json()) == {"request_id", "status", "answer", "action"}
    if tool == "open_order_review" and status == "success":
        assert http.json()["action"] == {
            "type": "open_order_review",
            "params": {
                "symbol": "005930",
                "side": "BUY",
                "quantity": args["quantity"],
                "order_type": "MARKET",
                "limit_price": None,
            },
        }
    else:
        assert http.json()["action"] is None

    assert invoke.await_count == 2
    assert invoke.await_args_list[0] == invoke.await_args_list[1]
    assert invoke.await_args.args[0][-1].content == text


@pytest.mark.parametrize(
    "override",
    [
        {"input_type": "video"},
        {"request_id": ""},
        {"conversation_id": "x" * 81},
        {"text": " "},
        {"text": "x" * 501},
        {"order_intent": {"symbol": "005930"}},
        {"action": {"type": "open_order_review", "params": ORDER}},
        {"target": "server"},
        {"confirmed": True},
        {"account_id": 1},
        {"tool_call": {"name": "submit_order"}},
    ],
)
async def test_invalid_requests_rejected_before_model_call(monkeypatch, override):
    configured = Mock()
    monkeypatch.setattr(service, "_configured_model", configured)
    body = {"request_id": "req", "conversation_id": "conv", "text": "삼전 사줘", **override}
    assert (await post_request(body)).status_code == 422
    configured.assert_not_called()


async def test_unconfigured_model_returns_common_error_envelope(monkeypatch):
    monkeypatch.setattr(service, "_configured_model", lambda: None)
    response = await post_request({"request_id": "req", "conversation_id": "conv", "text": "삼전 사줘"})
    assert response.status_code == 200
    assert response.json() == {
        "request_id": "req",
        "status": "error",
        "answer": "모델 설정이 필요해요.",
        "action": None,
    }
