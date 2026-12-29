import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.speech.stt import LISTENING, LiveEvent, Turns, normalize

URL = "/__jay/voice"
HEADERS = {"origin": "http://localhost:5173", "x-jay-voice": "1", "content-type": "application/sdp"}
JOB = {
    "type": "session.delegation.created",
    "delegation": {"target": "client", "id": "one"},
    "offset_ms": 1300,
}


def delta(text, end):
    return {
        "type": "session.input_transcript.delta",
        "delta": text,
        "start_ms": end - 400,
        "end_ms": end,
        "event_id": str(end),
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("십오일선", "15일선"),
        ("이십 일선", "20일선"),
        ("백 이십 일선", "120일선"),
        ("이백사십일선", "240일선"),
        ("알 에스 아이 맥 디 주 봉", "RSI MACD 주봉"),
    ],
)
def test_normalize(text, expected):
    assert normalize(text) == expected


def test_correction():
    turns = Turns()
    turns.accept(LiveEvent(**delta("삼전 주봉", 1000)), 0)
    turns.accept(LiveEvent(**JOB), 0)
    assert turns.deadline == 0.5
    turns.accept(LiveEvent(**delta(" 말고…", 1500)), 0.4)
    assert turns.deadline == 3.4
    turns.accept(LiveEvent(**delta(" 하닉 일봉", 3900)), 2.7)
    assert turns.deadline == 3.2
    assert turns.flush()["text"] == "삼전 주봉 말고… 하닉 일봉"


def test_cancel_repeat_and_empty():
    turns = Turns()
    turns.accept(LiveEvent(**JOB), 0)
    assert turns.deadline == 2
    assert turns.flush() is None
    turns.accept(LiveEvent(**delta("응, 응.", 2200)), 3)
    assert turns.flush() is None
    turns.accept(LiveEvent(**delta("삼전 보여 줘", 3000)), 4)
    assert turns.accept(LiveEvent(**delta(" 잠깐만!", 3900)), 5) == LISTENING
    assert turns.deadline is None
    assert turns.flush() is None
    turns.accept(LiveEvent(**delta("다시 말해주세요.", 5000)), 6)
    assert turns.flush()["repeat"]


def test_incomplete_and_late():
    turns = Turns()
    turns.accept(LiveEvent(**delta("삼전 일봉으로 바꾸고", 1000)), 0)
    turns.accept(LiveEvent(**JOB), 0)
    assert turns.deadline == 1.5
    turns.accept(LiveEvent(**delta(" 아니 주봉에 RSI 켜 줘", 2400)), 1.1)
    assert turns.flush()["text"] == "삼전 일봉으로 바꾸고 아니 주봉에 RSI 켜 줘"
    assert (
        turns.accept(LiveEvent(type="session.input_transcript.delta", delta="늦게", end_ms=2000), 2) is None
    )
    turns.accept(LiveEvent(**delta("하이닉스 보여줘", 6200)), 3)
    assert turns.deadline == 4.5
    assert turns.flush()["delegation_id"] is None


def test_stream(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from langchain_core.messages import AIMessage

    from app.orchestrator import service

    model = Mock()
    params = dict(
        stock_name="하이닉스",
        frame="week",
        enable=["RSI"],
        disable=[],
        clear_all=False,
        ma_mode=None,
        periods=[],
    )
    invoke = AsyncMock(
        return_value=AIMessage(content="", tool_calls=[{"name": "update_chart", "args": params, "id": "c1"}])
    )
    model.bind_tools.return_value.ainvoke = invoke
    monkeypatch.setattr(service, "_configured_model", lambda: model)
    with TestClient(app, base_url="http://localhost:5173") as client:
        with client.websocket_connect("ws://localhost:5173" + URL + "/events", headers=HEADERS) as ws:
            ws.send_json(JOB)
            ws.send_json(delta("하이닉스 주 봉 ", 1000))
            assert ws.receive_json()["text"] == "하이닉스 주 봉 "
            ws.send_json(delta("알 에스 아이 켜 줘", 1600))
            ws.send_json(delta("알 에스 아이 켜 줘", 1600))
            ws.send_json(JOB)
            assert ws.receive_json()["type"] == "caption"
            started = ws.receive_json()
            assert started["type"] == "request_started"
            assert ws.receive_json() == {
                "type": "command",
                "request_id": started["request_id"],
                "status": "success",
                "answer": "차트 변경 요청을 준비했어요.",
                "text": "하이닉스 주봉 RSI 켜 줘",
                "delegation_id": "one",
                "repeat": False,
                "action": {"type": "update_chart", "params": params},
            }

            invoke.assert_awaited_once()
            assert invoke.await_args.args[0][-1].content == "하이닉스 주봉 RSI 켜 줘"


def test_session(monkeypatch):
    async def fake(self, url, *, headers, json):
        assert url == "https://api.openai.com/v1/live/sessions"
        assert headers["Authorization"] == "Bearer test"
        assert json["session"]["store"] is False
        assert json["session"]["model"] == "gpt-live-1.2"
        assert json["session"]["delegation"] == {"type": "client"}
        assert json["transport"] == {"type": "webrtc", "sdp": "v=0 m=audio 1"}
        return httpx.Response(
            200, request=httpx.Request("POST", url), json={"transport": {"sdp": "v=0 answer"}}
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("MAX_SESSION_SECONDS", "500")
    with TestClient(app, base_url="http://localhost:5173") as client:
        assert client.get(URL, headers=HEADERS).json() == {"limit": 120}
        assert client.post(URL, headers={**HEADERS, "origin": "http://other"}).status_code == 403
        assert client.post(URL, headers=HEADERS, content="bad").status_code == 400
        response = client.post(URL, headers=HEADERS, content="v=0 m=audio 1")
        assert response.json() == {"sdp": "v=0 answer", "limit": 120}
        monkeypatch.setenv("OPENAI_API_KEY", "")
        assert client.get(URL, headers=HEADERS).status_code == 503


@pytest.mark.parametrize("code", [401, 403, 429, 500])
def test_session_errors(monkeypatch, code):
    async def fail(self, url, **kwargs):
        return httpx.Response(code, request=httpx.Request("POST", url), text="private account information")

    monkeypatch.setattr(httpx.AsyncClient, "post", fail)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    with TestClient(app, base_url="http://localhost:5173") as client:
        response = client.post(URL, headers=HEADERS, content="v=0 m=audio 1")
        assert response.status_code == 502
        assert str(code) in response.json()["error"]
        assert "private" not in response.text
