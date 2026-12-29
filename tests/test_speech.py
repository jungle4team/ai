import asyncio
import json
from contextlib import asynccontextmanager
from queue import Queue
from threading import Event
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.common.schemas import AgentResponse
from app.main import app
from app.orchestrator import service
from app.speech import commands, router, runtime, session, sideband
from app.speech.stt import LiveEvent, Turns, normalize
from app.tools.client.trade import open_order_review

URL = "/__jay/voice"
WS = "ws://localhost:5173" + URL + "/events"
HEADERS = {"origin": "http://localhost:5173", "x-jay-voice": "1", "content-type": "application/sdp"}
CONNECTION = "X-Jay-Voice-Connection-Id"
SDP = "v=0 m=audio 1"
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
    assert turns.accept(LiveEvent(**delta(" 잠깐만!", 3900)), 5) == "interrupt"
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


class FakeLive:
    """OpenAI 네트워크 경계만 대체하고 두 웹소켓의 이벤트를 분리한다."""

    def __init__(self, client):
        self.client = client
        self.incoming = asyncio.Queue()
        self.sent = Queue()
        self.closed = Event()
        self.ack_close = True

    def emit(self, event):
        self.client.portal.call(self.incoming.put_nowait, json.dumps(event))

    async def recv(self):
        data = await self.incoming.get()
        if isinstance(data, Exception):
            raise data
        return data

    async def send(self, raw):
        event = json.loads(raw)
        self.sent.put(event)
        if self.ack_close and event["type"] == "session.close":
            self.incoming.put_nowait('{"type":"session.closed"}')

    def check_speech(self, text, job="one"):
        event = self.sent.get(timeout=3)
        assert event.pop("event_id")
        assert event == {"type": "session.commentary.append", "delegation_id": job, "content": text}

    @asynccontextmanager
    async def connect(self, uri, **kwargs):
        assert uri == "wss://api.openai.com/v1/live/sessions/live_private/attach"
        assert kwargs["additional_headers"] == {"Authorization": "Bearer test"}
        assert 65536 <= kwargs["max_size"] <= 2**21
        try:
            yield self
        finally:
            self.closed.set()


def ready(ws):
    hello = ws.receive_json()
    assert hello["type"] == "connection_ready" and hello["connection_id"]
    return {**HEADERS, CONNECTION: hello["connection_id"]}


def open_session(client, ws):
    headers = ready(ws)
    response = client.post(URL, headers=headers, content=SDP)
    assert response.json() == {"sdp": "v=0 answer", "limit": 120}
    assert ws.receive_json() == {"type": "sideband_ready"}
    return headers


def result(ws, request_id, status="applied", message="화면에 반영했어요."):
    ws.send_json({"type": "action_result", "request_id": request_id, "status": status, "message": message})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("MAX_SESSION_SECONDS", "500")
    with TestClient(app, base_url="http://localhost:5173") as client:
        yield client
    assert not router.waiting
    assert not session.opening.locked()


@pytest.fixture
def live(client, monkeypatch):
    async def fake(self, url, *, headers, json):
        assert url == "https://api.openai.com/v1/live/sessions"
        assert headers["Authorization"] == "Bearer test"
        assert json["session"]["store"] is False
        assert json["session"]["model"] == "gpt-live-1.2"
        assert json["session"]["delegation"] == {"type": "client"}
        assert json["transport"] == {"type": "webrtc", "sdp": SDP}
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"session": {"id": "live_private"}, "transport": {"sdp": "v=0 answer"}},
        )

    live = FakeLive(client)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake)
    monkeypatch.setattr(sideband, "connect", live.connect)
    return live


@pytest.fixture
def voice_client(client, live, monkeypatch):
    model = Mock()
    invoke = AsyncMock()
    model.bind_tools.return_value.ainvoke = invoke
    monkeypatch.setattr(service, "_configured_model", lambda: model)
    with client.websocket_connect(WS, headers=HEADERS) as ws:
        open_session(client, ws)
        yield live, ws, invoke
        ws.send_json({"type": "session_stop"})
        assert ws.receive_json() == {"type": "session_closed"}
        assert live.closed.wait(1)
        assert live.sent.get(timeout=1) == {"type": "session.close"}
        assert live.sent.empty()


def test_stream(voice_client):
    live, ws, invoke = voice_client
    params = dict(
        stock_name="하이닉스",
        frame="week",
        enable=["RSI"],
        disable=[],
        clear_all=False,
        ma_mode=None,
        periods=[],
    )
    invoke.return_value = AIMessage(
        content="", tool_calls=[{"name": "update_chart", "args": params, "id": "c1"}]
    )
    # 구 프론트에서 중계한 전사·위임은 실행 경로가 아니다.
    ws.send_json(delta("엉뚱한 요청", 400))
    ws.send_json({**JOB, "delegation": {"target": "client", "id": "browser"}})
    live.emit({"type": "session.input_audio.append", "audio": "A" * 90000})
    live.emit({"type": "session.output_audio.delta", "delta": "A" * 90000})
    live.emit({"type": "session.output_transcript.delta", "delta": "A" * 9000})
    live.emit(JOB)
    live.emit(delta("하이닉스 주 봉 ", 1000))
    live.emit(delta("알 에스 아이 켜 줘", 1600))
    live.emit(delta("알 에스 아이 켜 줘", 1600))
    live.emit(JOB)
    started = ws.receive_json()
    assert started["type"] == "request_started"
    assert ws.receive_json() == {
        "type": "command",
        "request_id": started["request_id"],
        "status": "success",
        "answer": "차트 변경 요청을 준비했어요.",
        "text": "하이닉스 주봉 RSI 켜 줘",
        "action": {"type": "update_chart", "params": params},
    }
    assert live.sent.empty()
    result(ws, started["request_id"], message="주봉과 RSI를 표시했어요.")
    live.check_speech("주봉과 RSI를 표시했어요.")
    invoke.assert_awaited_once()
    assert invoke.await_args.args[0][-1].content == "하이닉스 주봉 RSI 켜 줘"


def test_session(client, live, monkeypatch):
    assert client.get(URL, headers=HEADERS).json() == {"limit": 120}
    assert client.post(URL, headers=HEADERS, content=SDP).status_code == 422
    invalid = {**HEADERS, CONNECTION: "invalid"}
    assert client.post(URL, headers={**invalid, "origin": "http://other"}).status_code == 403
    assert client.post(URL, headers=invalid, content="bad").status_code == 400
    assert client.post(URL, headers=invalid, content=SDP).status_code == 409
    with client.websocket_connect(WS, headers=HEADERS) as ws:
        headers = open_session(client, ws)
        assert client.post(URL, headers=headers, content=SDP).status_code == 409
        ws.send_json({"type": "session_stop"})
        assert ws.receive_json() == {"type": "session_closed"}
        assert live.closed.is_set()
        assert live.sent.get(timeout=1) == {"type": "session.close"}
    monkeypatch.setenv("OPENAI_API_KEY", "")
    assert client.get(URL, headers=HEADERS).status_code == 503


@pytest.mark.parametrize("code", [401, 403, 429, 500])
def test_session_errors(monkeypatch, client, code):
    async def fail(self, url, **kwargs):
        return httpx.Response(code, request=httpx.Request("POST", url), text="private account information")

    monkeypatch.setattr(httpx.AsyncClient, "post", fail)
    with client.websocket_connect(WS, headers=HEADERS) as ws:
        headers = ready(ws)
        response = client.post(URL, headers=headers, content=SDP)
        assert response.status_code == 502
        assert str(code) in response.json()["error"]
        assert "private" not in response.text
        assert ws.receive_json() == {"type": "session_closed"}
        assert client.post(URL, headers=headers, content=SDP).status_code == 409


BUY = "삼성전자 10주를 주당 7만 원에 지정가로 매수해 줘"
SELL = "하이닉스 2주를 주당 20만 원에 지정가로 매도해 줘"
BUY_ARGS = dict(stock_name="삼성전자", side="BUY", quantity=10, order_type="LIMIT", limit_price=70000)
SELL_ARGS = dict(stock_name="하이닉스", side="SELL", quantity=2, order_type="LIMIT", limit_price=200000)


def order_call(args):
    return AIMessage(content="", tool_calls=[{"name": "open_order_review", "args": args, "id": "c1"}])


def start_turn(live, ws, text, end=1000, job="one"):
    live.emit(delta(text, end))
    live.emit({**JOB, "delegation": {"target": "client", "id": job}, "offset_ms": end + 300})
    started = ws.receive_json()
    assert started["type"] == "request_started"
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
    live, ws, invoke = voice_client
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
    request_id = start_turn(live, ws, text)
    result = ws.receive_json()
    assert result["request_id"] == request_id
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
    live, ws, invoke = voice_client
    live.emit(delta(text, 1000))
    live.emit(JOB)
    live.check_speech(runtime.NO_RESULT)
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
    live, ws, invoke = voice_client
    client = live.client
    invoke.return_value = order_call(args)
    response = client.post(
        "/agent/requests", json={"request_id": "typed", "conversation_id": "conv", "text": text}
    ).json()
    request_id = start_turn(live, ws, text)
    result = ws.receive_json()
    assert result == {
        **response,
        "request_id": request_id,
        "type": "command",
        "text": text,
    }
    assert result["status"] == "success"
    assert result["action"] == {
        "type": "open_order_review",
        "params": {"symbol": symbol, **{k: v for k, v in args.items() if k != "stock_name"}},
    }
    assert "접수" not in result["answer"] and "체결" not in result["answer"]
    assert invoke.await_args.args[0][-1].content == text
    assert live.sent.empty()
    ws.send_json(
        {"type": "action_result", "request_id": request_id, "status": "applied", "message": result["answer"]}
    )
    live.check_speech(result["answer"])
    live.emit(delta(text, 1000))
    live.emit(JOB)
    live.emit(delta("다시 읽어 줘", 3000))
    live.check_speech(result["answer"], job=None)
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
    live, ws, invoke = voice_client
    invoke.return_value = order_call({**BUY_ARGS, **args})
    request_id = start_turn(live, ws, text)
    result = ws.receive_json()
    invoke.assert_awaited_once()
    assert invoke.await_args.args[0][-1].content == text
    assert result["request_id"] == request_id
    assert result["status"] == status and hint in result["answer"]
    assert result["action"] is None
    live.check_speech(result["answer"])


def test_unsupported_order_delegated_without_action(voice_client):
    live, ws, invoke = voice_client
    invoke.return_value = AIMessage(content="")
    text = "삼성전자 예약 주문 취소해 줘"
    request_id = start_turn(live, ws, text)
    result = ws.receive_json()
    invoke.assert_awaited_once()
    assert invoke.await_args.args[0][-1].content == text
    assert result["request_id"] == request_id
    assert result["status"] == "needs_clarification"
    assert result["action"] is None
    live.check_speech(result["answer"])


@pytest.mark.parametrize("next_text", ["잠깐", "취소해 줘", SELL])
def test_pending_review_superseded(voice_client, next_text):
    live, ws, invoke = voice_client

    async def delayed(messages):
        if messages[-1].content == BUY:
            await asyncio.Event().wait()
        return order_call(SELL_ARGS)

    invoke.side_effect = delayed
    first = start_turn(live, ws, BUY)
    live.emit(delta(next_text, 3000))
    assert ws.receive_json() == {"type": "request_cancelled", "request_id": first}
    if next_text == SELL:
        live.emit({"type": JOB["type"], "delegation": {"target": "client", "id": "two"}})
        second = ws.receive_json()
        assert second["type"] == "request_started" and second["request_id"] != first
        result = ws.receive_json()
        assert result["request_id"] == second["request_id"]
        assert result["action"]["params"]["side"] == "SELL"
    assert live.sent.empty()


def test_voice_filters_market_orders_and_reuses_conversation(voice_client, monkeypatch):
    live, ws, _ = voice_client
    order = open_order_review.invoke(
        dict(stock_name="삼전", side="BUY", quantity=1, order_type="MARKET", limit_price=None)
    )

    async def market(request):
        return AgentResponse(
            request_id=request.request_id, status="success", action=order.action, answer="주문"
        )

    mock = AsyncMock(side_effect=market)
    monkeypatch.setattr(commands, "orchestrate", mock)
    for n, text in enumerate(["삼전 사 줘", "다시 말해 줘", "일봉으로"], start=1):
        if n == 2:
            live.emit(delta(text, n * 2000))
            live.emit({"type": JOB["type"], "delegation": {"target": "client", "id": str(n)}})
        else:
            request_id = start_turn(live, ws, text, n * 2000, str(n))
            message = ws.receive_json()
            assert message["request_id"] == request_id
            assert message["status"] == "needs_clarification"
            assert message["action"] is None
        live.check_speech(commands.LIMIT_ONLY, job=str(n))
    a, b = [call.args[0] for call in mock.await_args_list]
    assert a.request_id != b.request_id
    assert a.conversation_id == b.conversation_id
    assert a.input_type == b.input_type == "voice"


def test_stop_cancels_pending_model(voice_client, monkeypatch):
    live, ws, _ = voice_client
    started, cancelled = Event(), Event()

    async def slow(request):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(commands, "orchestrate", slow)
    request_id = start_turn(live, ws, "주봉 보여줘")
    assert started.wait(3)
    live.emit(delta("응", 2000))
    assert not cancelled.wait(0.1)
    live.emit(delta("잠깐만", 3000))
    assert ws.receive_json() == {"type": "request_cancelled", "request_id": request_id}
    assert cancelled.wait(1)


@pytest.mark.parametrize("suffix", ["다시 듣기", "다시 한 번 듣기", "한 번 더 듣기"])
def test_repeat_before_flush_skips_order(voice_client, suffix):
    live, ws, invoke = voice_client
    live.emit(delta(BUY, 1000))
    live.emit(JOB)
    live.emit(delta(" " + suffix, 1500))
    live.check_speech(runtime.NO_RESULT)
    invoke.assert_not_awaited()


def test_result_validation_failure_and_skipped_repeat(voice_client, caplog):
    live, ws, invoke = voice_client
    invoke.return_value = order_call(BUY_ARGS)
    first = start_turn(live, ws, BUY)
    assert ws.receive_json()["request_id"] == first
    live.emit(delta("네", 1700))
    result(ws, "other")
    for status, message in [
        ("success", "잘못된 상태"),
        ("applied", "  "),
        ("failed", None),
        ("skipped", "건너뜀"),
        ("applied", "x" * 301),
        ("failed", "오류\n원문"),
    ]:
        result(ws, first, status, message)
    ws.send_json({"type": "action_result", "request_id": first, "status": "applied", "임의 키": "비공개 값"})
    failed = "주문 확인 창을 닫은 뒤 다시 말씀해 주세요."
    result(ws, first, "failed", failed)
    live.check_speech(failed)
    warnings = [record for record in caplog.records if record.name == runtime.__name__]
    assert [record.getMessage() for record in warnings] == [
        f"Invalid action_result request_id={first} fields={field}"
        for field in ["status", "message", "message", "message", "message", "message", "extra,message"]
    ]
    assert all(record.levelname == "WARNING" and record.exc_info is None for record in warnings)
    assert "원문" not in caplog.text and "잘못된 상태" not in caplog.text
    assert "임의 키" not in caplog.text and "비공개 값" not in caplog.text
    result(ws, first)
    second = start_turn(live, ws, BUY, 4000, "two")
    assert ws.receive_json()["request_id"] == second
    result(ws, first)
    result(ws, second, "skipped", None)
    result(ws, second)
    live.emit(delta("다시 말해 줘", 6000))
    live.emit({**JOB, "delegation": {"target": "client", "id": "three"}, "offset_ms": 6100})
    live.check_speech(failed, job="three")
    assert invoke.await_count == 2


@pytest.mark.parametrize("words", ["네", "빨리", "됐어?"])
def test_screen_wait_survives_non_command(voice_client, words):
    live, ws, invoke = voice_client
    invoke.return_value = order_call(BUY_ARGS)
    first = start_turn(live, ws, BUY)
    assert ws.receive_json()["request_id"] == first
    live.emit(delta(words, 3000))
    result(ws, first)
    live.check_speech("화면에 반영했어요.")
    invoke.assert_awaited_once()


@pytest.mark.parametrize("interrupt", ["잠깐", "아니", "말고", SELL])
def test_cancel_while_waiting_for_screen(voice_client, interrupt):
    live, ws, invoke = voice_client
    invoke.return_value = order_call(BUY_ARGS)
    first = start_turn(live, ws, BUY)
    assert ws.receive_json()["request_id"] == first
    live.emit(delta(interrupt, 3000))
    if interrupt == SELL:
        invoke.return_value = order_call(SELL_ARGS)
        live.emit({"type": JOB["type"], "delegation": {"target": "client", "id": "two"}})
    assert ws.receive_json() == {"type": "request_cancelled", "request_id": first}
    result(ws, first)
    if interrupt == SELL:
        second = ws.receive_json()["request_id"]
        assert second != first
        assert ws.receive_json()["action"]["params"]["side"] == "SELL"
        result(ws, first)
        result(ws, second)
        live.check_speech("화면에 반영했어요.", job="two")


@pytest.mark.anyio
@pytest.mark.parametrize(("action", "seconds"), [("open_order_review", 20), ("update_chart", 5)])
async def test_action_deadline_depends_on_screen(action, seconds):
    voice = runtime.VoiceRuntime(AsyncMock())
    voice.clock = lambda: 100.0
    task = asyncio.create_task(asyncio.sleep(0, result={"action": {"type": action}}))
    await task
    voice.active = runtime.ActiveRequest("r", "one", task)
    await voice.command_ready(AsyncMock())
    assert voice.active.action_deadline == 100 + seconds


def test_action_timeout_does_not_retry(voice_client, monkeypatch):
    live, ws, invoke = voice_client
    monkeypatch.setitem(runtime.ACTION_TIMEOUTS, "open_order_review", 0.05)
    invoke.return_value = order_call(BUY_ARGS)
    first = start_turn(live, ws, BUY)
    assert ws.receive_json()["request_id"] == first
    assert ws.receive_json() == {"type": "request_cancelled", "request_id": first}
    live.check_speech(runtime.TIMEOUT_MESSAGE)
    result(ws, first)
    invoke.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("words", ["됐어?", "주봉 보여줘"])
async def test_screen_result_arrives_as_next_turn_is_finalized(monkeypatch, words):
    ws, live = AsyncMock(), AsyncMock()
    message = {"type": "action_result", "request_id": "old", "status": "applied", "message": "이전 결과"}
    ws.receive.side_effect = [
        {"type": "websocket.receive", "text": json.dumps(message)},
        {"type": "websocket.receive", "text": '{"type":"session_stop"}'},
    ]
    live.receive.side_effect = asyncio.Event().wait
    monkeypatch.setattr(
        runtime, "process_command", AsyncMock(return_value={"action": None, "answer": "새 결과"})
    )
    voice = runtime.VoiceRuntime(ws)
    voice.active = runtime.ActiveRequest("old", "one", None, voice.clock() + 10)
    voice.turns.accept(LiveEvent(**delta(words, 3000)), voice.clock() - 2)
    await voice.run(live)
    events = [call.args[0] for call in ws.send_json.await_args_list]
    if words == "됐어?":
        assert events == [{"type": "sideband_ready"}]
        live.say.assert_awaited_once_with("이전 결과", "one")
    else:
        assert events[1] == {"type": "request_cancelled", "request_id": "old"}
        assert events[2]["type"] == "request_started" and events[2]["request_id"] != "old"
        live.say.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("waiting_action", [True, False])
async def test_simultaneous_stop_wins(waiting_action):
    # 첫 wait 호출 전에 양쪽 수신과 모델 응답을 모두 준비해 동시 도착을 재현한다.
    ws, live = AsyncMock(), AsyncMock()
    message = {"type": "action_result", "request_id": "r", "status": "applied", "message": "완료"}
    ws.receive.side_effect = [
        {"type": "websocket.receive", "text": json.dumps(message)},
        {"type": "websocket.receive", "text": '{"type":"session_stop"}'},
    ]
    live.receive.side_effect = [LiveEvent(**delta("잠깐", 3000)), None]
    voice = runtime.VoiceRuntime(ws)
    pending = None if waiting_action else asyncio.create_task(asyncio.sleep(0, result={"action": None}))
    voice.active = runtime.ActiveRequest("r", "one", pending, voice.clock() + 5 if waiting_action else None)
    await voice.run(live)
    assert [call.args[0] for call in ws.send_json.await_args_list] == [
        {"type": "sideband_ready"},
        {"type": "request_cancelled", "request_id": "r"},
    ]
    live.say.assert_not_awaited()
    assert voice.active is None


def test_connection_expires_before_post(client, live, monkeypatch):
    monkeypatch.setattr(router, "SETUP_TIMEOUT", 0.05)
    with client.websocket_connect(WS, headers=HEADERS) as ws:
        headers = ready(ws)
        assert ws.receive_json() == {"type": "session_closed"}
        assert client.post(URL, headers=headers, content=SDP).status_code == 409
        assert live.sent.empty()


def test_disconnect_during_session_creation(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    started, cancelled = Event(), Event()

    async def delayed(sdp, key):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(session, "create_session", delayed)
    with client.websocket_connect(WS, headers=HEADERS) as ws, ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, URL, headers=ready(ws), content=SDP)
        assert started.wait(2)
        ws.close()
        assert cancelled.wait(2)
        assert request.result(timeout=2).status_code == 409


def test_attach_failure(client, live, monkeypatch):
    @asynccontextmanager
    async def fail(*args, **kwargs):
        raise OSError("private")
        yield

    monkeypatch.setattr(sideband, "connect", fail)
    with client.websocket_connect(WS, headers=HEADERS) as ws:
        assert client.post(URL, headers=ready(ws), content=SDP).status_code == 200
        assert ws.receive_json() == {"type": "session_closed"}
        assert ws.receive()["code"] == 1011


@pytest.mark.parametrize("source", ["browser", "sideband", "session.closed", "missing_ack"])
def test_disconnect_releases_pending_work(client, live, monkeypatch, source):
    started, cancelled = Event(), Event()

    async def pending(message, conversation_id):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(runtime, "process_command", pending)
    monkeypatch.setattr(sideband, "CLOSE_TIMEOUT", 0.1)
    with client.websocket_connect(WS, headers=HEADERS) as ws:
        open_session(client, ws)
        start_turn(live, ws, BUY)
        assert started.wait(2)
        if source == "browser":
            ws.close()
        elif source == "sideband":
            client.portal.call(live.incoming.put_nowait, OSError("connection lost"))
        elif source == "session.closed":
            live.emit({"type": "session.closed"})
        else:
            live.ack_close = False
            ws.send_json({"type": "session_stop"})
        if source != "browser":
            assert ws.receive_json() == {"type": "session_closed"}
        assert cancelled.wait(2) and live.closed.wait(2)
        if source != "session.closed":
            assert live.sent.get(timeout=1) == {"type": "session.close"}
        assert live.sent.empty()


@pytest.mark.parametrize("frame, code", [(b"binary", 1003), ("{", 1007), ("x" * 16385, 1009)])
def test_browser_frame_limits_are_separate(client, live, frame, code):
    with client.websocket_connect(WS, headers=HEADERS) as ws:
        open_session(client, ws)
        if isinstance(frame, bytes):
            ws.send_bytes(frame)
        else:
            ws.send_text(frame)
        assert ws.receive_json() == {"type": "session_closed"}
        assert ws.receive()["code"] == code
        assert live.closed.is_set()


def test_session_limit_closes_once(client, live, monkeypatch):
    monkeypatch.setattr(session, "limit_seconds", lambda: 0.1)
    with client.websocket_connect(WS, headers=HEADERS) as ws:
        assert client.post(URL, headers=ready(ws), content=SDP).status_code == 200
        assert ws.receive_json() == {"type": "sideband_ready"}
        assert ws.receive_json() == {"type": "session_closed"}
        assert ws.receive()["code"] == 1000
        assert live.sent.get(timeout=1) == {"type": "session.close"}
        assert live.closed.is_set() and live.sent.empty()


def test_two_connections_keep_results_separate(client, live, monkeypatch):
    other = FakeLive(client)
    sockets = iter([live, other])
    monkeypatch.setattr(sideband, "connect", lambda *a, **kw: next(sockets).connect(*a, **kw))

    async def command(message, conversation_id):
        return {**message, "status": "success", "answer": "확인", "action": {"type": "update_chart"}}

    monkeypatch.setattr(runtime, "process_command", command)
    with (
        client.websocket_connect(WS, headers=HEADERS) as first,
        client.websocket_connect(WS, headers=HEADERS) as second,
    ):
        first_headers = ready(first)
        second_headers = ready(second)
        assert first_headers != second_headers
        # WebSocket과 SDP 요청 순서를 뒤집어도 요청을 보낸 연결에만 결과가 전달된다.
        assert client.post(URL, headers=second_headers, content=SDP).status_code == 200
        assert second.receive_json() == {"type": "sideband_ready"}
        assert client.post(URL, headers=first_headers, content=SDP).status_code == 200
        assert first.receive_json() == {"type": "sideband_ready"}
        request_id = start_turn(live, second, "주봉 보여 줘")
        assert second.receive_json()["request_id"] == request_id
        result(first, request_id, message="다른 사용자의 결과")
        result(second, request_id)
        live.check_speech("화면에 반영했어요.")
        for ws in (first, second):
            ws.send_json({"type": "session_stop"})
            assert ws.receive_json() == {"type": "session_closed"}
        assert other.sent.get(timeout=1) == {"type": "session.close"}
        assert other.sent.empty()
