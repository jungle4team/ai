"""로컬 브라우저의 제어 WebSocket과 SDP 요청을 일회용 ID로 연결한다."""

import asyncio
import re
from contextlib import suppress
from uuid import uuid4

import httpx
from fastapi import APIRouter, Header, Request, WebSocket, WebSocketDisconnect, WebSocketException
from fastapi.responses import JSONResponse
from websockets.exceptions import WebSocketException as SidebandError

from app.speech import session, sideband
from app.speech.runtime import VoiceRuntime, receive_control

router = APIRouter(prefix="/__jay/voice", tags=["speech"])
SETUP_TIMEOUT = 45


class PendingConnection:
    """같은 프로세스 안에서 SDP 교환을 기다리는 브라우저 연결."""

    def __init__(self, host: str):
        loop = asyncio.get_running_loop()
        self.host = host
        self.expires = loop.time() + SETUP_TIMEOUT
        self.ready: asyncio.Future[tuple[str, str, float] | None] = loop.create_future()
        self.creating: asyncio.Task | None = None


waiting: dict[str, PendingConnection] = {}


def local(connection: Request | WebSocket) -> bool:
    host = connection.headers.get("host", "")
    return bool(re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?", host))


def reply(status: int, **data):
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


@router.get("")
async def settings(request: Request):
    if not local(request) or request.headers.get("x-jay-voice") != "1":
        return reply(403)
    if not session.api_key():
        return reply(503, error="AI 서버에 OPENAI_API_KEY를 설정해 주세요.")
    return reply(200, limit=session.limit_seconds())


@router.post(
    "", openapi_extra={"requestBody": {"content": {"application/sdp": {"schema": {"type": "string"}}}}}
)
async def voice(request: Request, connection_id: str = Header(alias="X-Jay-Voice-Connection-Id")):
    headers = request.headers
    if not local(request) or headers.get("x-jay-voice") != "1":
        return reply(403)
    if (
        headers.get("origin") != "http://" + headers["host"]
        or headers.get("content-type") != "application/sdp"
    ):
        return reply(403)
    key = session.api_key()
    if not key:
        return reply(503, error="AI 서버에 OPENAI_API_KEY를 설정해 주세요.")
    limit = session.limit_seconds()
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            return reply(413)
        body.extend(chunk)
    if not body.startswith(b"v=0") or b"m=audio " not in body:
        return reply(400)
    if session.opening.locked():
        return reply(409, error="다른 음성 연결을 준비 중이에요.")
    connection = waiting.get(connection_id)
    clock = asyncio.get_running_loop().time
    if not connection or connection.host != headers["host"] or clock() >= connection.expires:
        return reply(409, error="음성 연결이 만료됐어요. 다시 시작해 주세요.")
    # 첫 await 전에 제거해 같은 ID로 세션을 두 번 생성할 수 없게 한다.
    del waiting[connection_id]
    try:
        async with session.opening, asyncio.timeout(25):
            connection.creating = asyncio.create_task(session.create_session(body.decode(), key))
            answer = await connection.creating
            if connection.ready.done():
                return reply(409, error="음성 연결이 종료됐어요.")
            connection.ready.set_result((answer.session_id, key, clock() + limit))
            return reply(200, sdp=answer.sdp, limit=limit)
    except asyncio.CancelledError:
        if connection.ready.cancelled():
            return reply(409, error="음성 연결이 종료됐어요.")
        raise
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        hints = {
            401: "API 키를 확인해 주세요.",
            403: "Live 사용 권한을 확인해 주세요.",
            429: "잔액과 사용 한도를 확인해 주세요.",
        }
        return reply(502, error=f"GPT-Live {code} · " + hints.get(code, "세션 생성에 실패했어요."))
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
        return reply(502, error="GPT-Live에 연결하지 못했어요. 네트워크를 확인해 주세요.")
    finally:
        connection.creating = None
        if not connection.ready.done():
            connection.ready.set_result(None)


async def wait_for_session(ws: WebSocket):
    connection_id = uuid4().hex
    connection = PendingConnection(ws.headers["host"])
    waiting[connection_id] = connection
    client = asyncio.create_task(receive_control(ws))
    try:
        await ws.send_json({"type": "connection_ready", "connection_id": connection_id})
        async with asyncio.timeout_at(connection.expires):
            done, _ = await asyncio.wait([connection.ready, client], return_when=asyncio.FIRST_COMPLETED)
            if client in done:
                client.result()  # 준비 도중 중단 또는 연결 해제
                return None
            return connection.ready.result()
    finally:
        waiting.pop(connection_id, None)
        connection.ready.cancel()
        tasks = [client]
        if connection.creating:
            tasks.append(connection.creating)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/events")
async def events(ws: WebSocket):
    if not local(ws) or ws.headers.get("origin") != "http://" + ws.headers["host"]:
        await ws.close(code=1008)
        return
    await ws.accept()
    code = 1000
    try:
        setup = await wait_for_session(ws)
        if setup:
            session_id, key, expires = setup
            async with sideband.attach(session_id, key) as live:
                # 세션 제한 시간 도달은 정상 종료로 처리한다.
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(expires):
                        await VoiceRuntime(ws).run(live)
    except WebSocketDisconnect:
        return
    except WebSocketException as exc:
        code = exc.code
    except (ValueError, OSError, SidebandError):
        code = 1011
    with suppress(WebSocketDisconnect):
        await ws.send_json({"type": "session_closed"})
        await ws.close(code=code)
