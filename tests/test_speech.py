import httpx
import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from app.main import app
from app.speech import session
from app.speech.stt import LISTENING, LiveEvent, Turns, normalize

URL = "/__jay/voice"
HEADERS = {"origin": "http://localhost:5173", "x-jay-voice": "1", "content-type": "application/sdp"}
BACKEND_HEADERS = {
    **HEADERS,
    "origin": "https://just-say.me",
    "authorization": "Bearer test-backend",
}
BACKEND_WS = "ws://ai:8000" + URL + "/events"
JOB = {
    "type": "session.delegation.created",
    "delegation": {"target": "client", "id": "one"},
    "offset_ms": 1300,
}


@pytest.fixture(autouse=True)
def local_voice(monkeypatch):
    monkeypatch.setenv("VOICE_ACCESS_MODE", "local")


@pytest.fixture
def backend(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    monkeypatch.chdir(tmp_path)  # 개발자 .env와 분리해 배포 기본값을 확인한다.
    monkeypatch.delenv("VOICE_ACCESS_MODE")
    monkeypatch.setenv("VOICE_ALLOWED_HOSTS", '["ai:8000", "ai.default.svc.cluster.local:8000"]')
    monkeypatch.setenv("VOICE_ALLOWED_ORIGINS", '["https://just-say.me"]')
    monkeypatch.setenv("VOICE_BACKEND_TOKEN", "test-backend")
    monkeypatch.setenv("OPENAI_API_KEY", "test-live")
    monkeypatch.setattr(session, "create_session", AsyncMock(return_value="v=0 answer"))
    with TestClient(app, base_url="http://ai:8000") as client:
        yield client


def test_backend_access(backend):
    headers = BACKEND_HEADERS.copy()
    del headers["origin"]
    assert backend.get(URL, headers=headers).status_code == 200
    headers = {**BACKEND_HEADERS, "host": "ai.default.svc.cluster.local:8000"}
    response = backend.post(URL, headers=headers, content="v=0 m=audio 1")
    assert response.json()["sdp"] == "v=0 answer"
    session.create_session.assert_awaited_once_with("v=0 m=audio 1", "test-live")
    with backend.websocket_connect(BACKEND_WS, headers=BACKEND_HEADERS) as ws:
        ws.send_json(delta("삼전", 1000))
        assert ws.receive_json() == {"type": "caption", "text": "삼전"}
    assert backend.get("/health").status_code == 200


def test_voice_auth_schema():
    paths = app.openapi()["paths"]
    for method in ("get", "post"):
        operation = paths[URL][method]
        assert operation["security"] == [{"VoiceBackendToken": []}]
        assert {"401", "403", "503"} <= operation["responses"].keys()
    assert "security" not in paths["/health"]["get"]
    assert "security" not in paths["/agent/requests"]["post"]


def assert_access_denied(client, headers, status):
    response = client.post(URL, headers=headers, content="v=0 m=audio 1")
    assert response.status_code == status
    if status == 401:
        assert response.headers["www-authenticate"] == "Bearer"
    session.create_session.assert_not_awaited()
    with pytest.raises(WebSocketDisconnect) as denied, client.websocket_connect(BACKEND_WS, headers=headers):
        pytest.fail("인증 실패 시 WebSocket이 열리면 안 된다.")
    assert denied.value.code == 1008


@pytest.mark.parametrize(
    ("name", "value", "status"),
    [
        ("host", "ai:9000", 403),
        ("host", "localhost:5173", 403),
        ("origin", "http://just-say.me", 403),
        ("origin", "https://just-say.me.example.com", 403),
        ("origin", None, 403),
        ("authorization", None, 401),
        ("authorization", "Basic test-backend", 401),
        ("authorization", "Bearer wrong", 401),
        ("authorization", "Bearer", 401),
    ],
)
def test_backend_rejects_invalid_headers(backend, name, value, status):
    headers = BACKEND_HEADERS.copy()
    if value is None:
        del headers[name]
    else:
        headers[name] = value
    if "origin" in headers:
        assert backend.get(URL, headers=headers).status_code == status
    assert_access_denied(backend, headers, status)


@pytest.mark.parametrize("name", ["host", "origin", "authorization"])
def test_backend_rejects_duplicate_headers(backend, name):
    headers = {**BACKEND_HEADERS, "host": "ai:8000"}
    duplicate = backend.headers.copy()
    duplicate.update([*headers.items(), (name, "other")])
    assert_access_denied(backend, duplicate, 401 if name == "authorization" else 403)


@pytest.mark.parametrize("token", [None, "", "   "])
def test_backend_requires_configured_token(backend, monkeypatch, token):
    if token is None:
        monkeypatch.delenv("VOICE_BACKEND_TOKEN")
    else:
        monkeypatch.setenv("VOICE_BACKEND_TOKEN", token)
    assert_access_denied(backend, BACKEND_HEADERS, 503)
    assert backend.get("http://localhost:5173" + URL, headers=HEADERS).status_code == 403


@pytest.mark.parametrize("setting", ["VOICE_ALLOWED_HOSTS", "VOICE_ALLOWED_ORIGINS"])
def test_backend_requires_allowlists(backend, monkeypatch, setting):
    monkeypatch.delenv(setting)
    assert_access_denied(backend, BACKEND_HEADERS, 403)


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


BUY = "삼성전자 10주를 주당 7만 원에 지정가로 매수해 줘"
SELL = "하이닉스 2주를 주당 20만 원에 지정가로 매도해 줘"
BUY_ARGS = dict(stock_name="삼성전자", side="BUY", quantity=10, order_type="LIMIT", limit_price=70000)
SELL_ARGS = dict(stock_name="하이닉스", side="SELL", quantity=2, order_type="LIMIT", limit_price=200000)


def order_call(args):
    from langchain_core.messages import AIMessage

    return AIMessage(content="", tool_calls=[{"name": "open_order_review", "args": args, "id": "c1"}])


@pytest.fixture
def voice_client(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from app.orchestrator import service

    model = Mock()
    invoke = AsyncMock()
    model.bind_tools.return_value.ainvoke = invoke
    monkeypatch.setattr(service, "_configured_model", lambda: model)
    with TestClient(app, base_url="http://localhost:5173") as client:
        with client.websocket_connect("ws://localhost:5173" + URL + "/events", headers=HEADERS) as ws:
            yield client, ws, invoke


def start_turn(ws, text, end=1000, job="one"):
    ws.send_json(delta(text, end))
    assert ws.receive_json() == {"type": "caption", "text": text}
    ws.send_json({**JOB, "delegation": {"target": "client", "id": job}, "offset_ms": end + 300})
    started = ws.receive_json()
    assert started["type"] == "request_started"
    assert started["delegation_id"] == job
    assert started["request_id"]
    return started["request_id"]


@pytest.mark.parametrize(
    ("text", "stock_name", "frame", "disable"),
    [
        ("하이닉스 주봉 다시 알려 줘", "하이닉스", "week", []),
        ("삼성전자 일봉 다시 읽어 줘", "삼성전자", "day", []),
        ("RSI 끄고 주봉으로 다시 알려 줘", None, "week", ["RSI"]),
    ],
)
def test_chart_request_with_repeat_suffix(voice_client, text, stock_name, frame, disable):
    from langchain_core.messages import AIMessage

    _, ws, invoke = voice_client
    params = dict(
        stock_name=stock_name,
        frame=frame,
        enable=[],
        disable=disable,
        clear_all=False,
        ma_mode=None,
        periods=[],
    )
    invoke.return_value = AIMessage(
        content="", tool_calls=[{"name": "update_chart", "args": params, "id": "c1"}]
    )
    request_id = start_turn(ws, text)
    result = ws.receive_json()
    assert result["request_id"] == request_id
    assert result["repeat"] is False
    assert result["action"] == {"type": "update_chart", "params": params}
    invoke.assert_awaited_once()
    assert invoke.await_args.args[0][-1].content == text


def test_chart_request_with_repeat_suffix_without_delegation():
    turns = Turns()
    turns.accept(LiveEvent(**delta("하이닉스 주봉 ", 1000)), 0)
    turns.accept(LiveEvent(**delta("다시 알려 줘.", 1500)), 0.3)
    assert turns.flush() == {
        "type": "command",
        "text": "하이닉스 주봉 다시 알려 줘.",
        "delegation_id": None,
        "repeat": False,
    }


@pytest.mark.parametrize(
    "text", ["다시 알려 줘", "방금 답변 다시 읽어 주세요.", "한 번 더 들려줘", "다시 듣기"]
)
def test_repeat_only_does_not_start_request(voice_client, text):
    _, ws, invoke = voice_client
    ws.send_json(delta(text, 1000))
    ws.send_json(JOB)
    assert ws.receive_json()["type"] == "caption"
    assert ws.receive_json() == {"type": "command", "text": text, "delegation_id": "one", "repeat": True}
    invoke.assert_not_awaited()


@pytest.mark.parametrize(
    ("text", "args", "symbol"),
    [
        (BUY, BUY_ARGS, "005930"),
        (SELL, SELL_ARGS, "000660"),
        ("삼성전자 열 주를 주당 칠만 원에 지정가로 매입해 줘", BUY_ARGS, "005930"),
        ("하이닉스 두 주를 시장가 말고 주당 20만 원 지정가로 처분해 줘", SELL_ARGS, "000660"),
    ],
)
def test_voice_review_matches_text(voice_client, text, args, symbol):
    client, ws, invoke = voice_client
    invoke.return_value = order_call(args)
    response = client.post(
        "/agent/requests", json={"request_id": "typed", "conversation_id": "conv", "text": text}
    ).json()
    request_id = start_turn(ws, text)
    result = ws.receive_json()
    assert result == {
        **response,
        "request_id": request_id,
        "type": "command",
        "text": text,
        "delegation_id": "one",
        "repeat": False,
    }
    assert result["status"] == "success"
    assert result["action"] == {
        "type": "open_order_review",
        "params": {"symbol": symbol, **{k: v for k, v in args.items() if k != "stock_name"}},
    }
    assert "접수" not in result["answer"] and "체결" not in result["answer"]
    assert invoke.await_args.args[0][-1].content == text
    ws.send_json(delta(text, 1000))
    ws.send_json(JOB)
    ws.send_json(delta("다시 읽어 줘", 3000))
    assert ws.receive_json()["type"] == "caption"
    assert ws.receive_json() == {
        "type": "command",
        "text": "다시 읽어 줘",
        "delegation_id": None,
        "repeat": True,
    }
    assert invoke.await_count == 2


@pytest.mark.parametrize(
    ("text", "args", "status", "hint"),
    [
        ("삼전 지정가 7만원 매수", {"quantity": None}, "needs_clarification", "몇 주"),
        ("삼전 1.5주 지정가 7만 원 매수", {"quantity": None}, "needs_clarification", "몇 주"),
        ("삼전 10주 주당 -7만 원 지정가 매수", {"limit_price": None}, "needs_clarification", "주당"),
        ("삼성 10주 지정가 7만원 매수", {"stock_name": "삼성"}, "needs_clarification", "종목"),
        ("삼전 10주 지정가 매수", {"limit_price": None}, "needs_clarification", "주당"),
        ("삼전 10주 주당 7만 원 지정가", {"side": None}, "needs_clarification", "매수"),
        ("삼전 10주 매수", {"order_type": None, "limit_price": None}, "needs_clarification", "지정가"),
        (
            "삼전 10주 시장가 매수",
            {"order_type": "MARKET", "limit_price": None},
            "needs_clarification",
            "지정가",
        ),
        # 아래는 모델 해석과 별개로 잘못된 도구 인자를 직접 주입해 서버의 검증을 확인한다.
        ("삼전 0주 지정가 7만 원 매수", {"quantity": 0}, "error", "입력값"),
        ("삼전 1.5주 지정가 7만 원 매수", {"quantity": 1.5}, "error", "입력값"),
        ("삼전 10주 지정가 0원 매수", {"limit_price": 0}, "error", "입력값"),
    ],
)
def test_voice_no_review(voice_client, text, args, status, hint):
    _, ws, invoke = voice_client
    invoke.return_value = order_call({**BUY_ARGS, **args})
    request_id = start_turn(ws, text)
    result = ws.receive_json()
    invoke.assert_awaited_once()
    assert invoke.await_args.args[0][-1].content == text
    assert result["request_id"] == request_id
    assert result["status"] == status and hint in result["answer"]
    assert result["action"] is None


def test_unsupported_order_delegated_without_action(voice_client):
    from langchain_core.messages import AIMessage

    _, ws, invoke = voice_client
    invoke.return_value = AIMessage(content="")
    text = "삼성전자 예약 주문 취소해 줘"
    request_id = start_turn(ws, text)
    result = ws.receive_json()
    invoke.assert_awaited_once()
    assert invoke.await_args.args[0][-1].content == text
    assert result["request_id"] == request_id
    assert result["status"] == "needs_clarification"
    assert result["action"] is None


@pytest.mark.parametrize("next_text", ["취소해 줘", SELL])
def test_pending_review_superseded(voice_client, next_text):
    import asyncio

    _, ws, invoke = voice_client

    async def delayed(messages):
        if messages[-1].content == BUY:
            await asyncio.Event().wait()
        return order_call(SELL_ARGS)

    invoke.side_effect = delayed
    first = start_turn(ws, BUY)
    ws.send_json(delta(next_text, 3000))
    assert ws.receive_json() == {"type": "request_cancelled", "request_id": first}
    caption = ws.receive_json()
    if next_text == SELL:
        assert caption["text"] == SELL
        ws.send_json({"type": JOB["type"], "delegation": {"target": "client", "id": "two"}})
        second = ws.receive_json()
        assert second["type"] == "request_started" and second["request_id"] != first
        result = ws.receive_json()
        assert result["request_id"] == second["request_id"]
        assert result["action"]["params"]["side"] == "SELL"
    else:
        assert caption["text"] == LISTENING
        ws.send_json(delta("네", 4000))
        assert ws.receive_json() == {"type": "caption", "text": "네"}


@pytest.mark.parametrize("suffix", ["다시 듣기", "다시 한 번 듣기", "한 번 더 듣기"])
def test_repeat_before_flush_skips_order(voice_client, suffix):
    _, ws, invoke = voice_client
    ws.send_json(delta(BUY, 1000))
    ws.send_json(JOB)
    ws.send_json(delta(" " + suffix, 1500))
    assert ws.receive_json()["type"] == "caption"
    assert ws.receive_json()["type"] == "caption"
    result = ws.receive_json()
    assert result["repeat"] and "action" not in result and "request_id" not in result
    invoke.assert_not_awaited()
