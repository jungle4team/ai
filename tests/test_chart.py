import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.common.schemas import AgentResponse, ClientAction
from app.main import app
from app.speech import commands
from app.tools.client.chart import update_chart

PARAMS = dict(
    stock_name=None, frame="day", enable=[], disable=["RSI"], clear_all=False, ma_mode="add", periods=[120]
)
ORIGIN = "http://localhost:5173"
WS = "ws://localhost:5173/__jay/voice/events"


@pytest.mark.parametrize(
    "override",
    [
        {"periods": [1]},
        {"periods": [401]},
        {"periods": [True]},
        {"periods": [5] * 6},
        {"enable": ["RSI"]},
        {"frame": "year"},
        {"enable": ["unknown"]},
        {"ma_mode": None},
        {"periods": [], "ma_mode": None, "disable": [], "frame": None},
        {"target": "server"},
    ],
)
def test_reject_invalid_chart(override):
    with pytest.raises(ValidationError):
        update_chart.invoke({**PARAMS, **override})


def test_action_type_and_params_must_match():
    action = update_chart.invoke(PARAMS).action
    assert action.type == "update_chart"
    assert action.params.periods == [120]
    with pytest.raises(ValidationError):
        ClientAction(type="open_order_review", params=action.params)


def test_voice_filters_other_actions_and_reuses_conversation(monkeypatch):
    from app.tools.client.trade import open_order_review

    order = open_order_review.invoke(
        dict(stock_name="삼전", side="BUY", quantity=1, order_type="MARKET", limit_price=None)
    )
    mock = AsyncMock(
        return_value=AgentResponse(request_id="1", status="success", action=order.action, answer="주문")
    )
    monkeypatch.setattr(commands, "orchestrate", mock)
    with TestClient(app) as client, client.websocket_connect(WS, headers={"origin": ORIGIN}) as ws:
        for n, text in enumerate(["삼전 사 줘", "다시 말해 줘", "일봉으로"]):
            ws.send_json({"type": "session.input_transcript.delta", "delta": text})
            ws.send_json(
                {"type": "session.delegation.created", "delegation": {"target": "client", "id": str(n)}}
            )
            assert ws.receive_json()["type"] == "caption"
            message = ws.receive_json()
            assert "action" not in message
            assert message["repeat"] == (n == 1)
    a, b = [call.args[0] for call in mock.await_args_list]
    assert a.request_id != b.request_id
    assert a.conversation_id == b.conversation_id
    assert a.input_type == b.input_type == "voice"


def test_stop_cancels_pending_model(monkeypatch):
    from threading import Event

    started, cancelled = Event(), Event()

    async def slow(request):
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.set()

    monkeypatch.setattr(commands, "orchestrate", slow)
    with TestClient(app) as client, client.websocket_connect(WS, headers={"origin": ORIGIN}) as ws:
        ws.send_json({"type": "session.input_transcript.delta", "delta": "주봉 보여줘"})
        ws.send_json({"type": "session.delegation.created", "delegation": {"target": "client", "id": "x"}})
        assert ws.receive_json()["type"] == "caption"
        assert started.wait(3)
        ws.send_json({"type": "session.input_transcript.delta", "delta": "응"})
        assert ws.receive_json()["text"] == "응"
        assert not cancelled.is_set()
        ws.send_json({"type": "session.input_transcript.delta", "delta": "잠깐만"})
        assert ws.receive_json()["type"] == "caption"
        assert cancelled.wait(1)
