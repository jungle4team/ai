"""음성 세션 요청과 전사·위임 WebSocket에 같은 접근 정책을 적용한다."""

import asyncio
import re
from secrets import compare_digest
from typing import Annotated, Never
from uuid import uuid4

import httpx
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import HTTPConnection

from app.speech import session
from app.speech.commands import process_command
from app.speech.stt import LiveEvent, Turns, backchannel

bearer = HTTPBearer(scheme_name="VoiceBackendToken", auto_error=False)


async def require_voice_access(
    connection: HTTPConnection,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    def reject(status: int) -> Never:
        if isinstance(connection, WebSocket):
            raise WebSocketException(code=1008)
        headers = {"Cache-Control": "no-store"}
        if status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        raise HTTPException(status_code=status, headers=headers)

    settings = session.VoiceSettings()
    headers = connection.headers
    host = headers.get("host")
    origin = headers.get("origin")
    if not host or len(headers.getlist("host")) != 1 or len(headers.getlist("origin")) > 1:
        reject(403)
    # 브라우저가 GET에 Origin을 생략할 수 있다. POST와 WebSocket에는 반드시 필요하다.
    is_get = isinstance(connection, Request) and connection.method == "GET"
    if origin == "" or (origin is None and not is_get):
        reject(403)
    if settings.voice_access_mode == "local":
        if not re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?", host):
            reject(403)
        if origin is not None and origin != "http://" + host:
            reject(403)
        return

    if host not in settings.voice_allowed_hosts:
        reject(403)
    if origin is not None and origin not in settings.voice_allowed_origins:
        reject(403)
    token = settings.voice_backend_token
    if not token or not token.get_secret_value().strip():
        reject(503)
    if not credentials or len(headers.getlist("authorization")) != 1:
        reject(401)
    if not compare_digest(credentials.credentials.encode(), token.get_secret_value().encode()):
        reject(401)


router = APIRouter(
    prefix="/__jay/voice",
    tags=["speech"],
    dependencies=[Depends(require_voice_access)],
    responses={
        401: {"description": "백엔드 Bearer 토큰 누락 또는 불일치"},
        403: {"description": "허용되지 않은 Host, Origin 또는 음성 요청 헤더"},
        503: {"description": "음성 서비스 인증 설정 누락"},
    },
)


def reply(status: int, **data):
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


@router.get("")
@router.post("")
async def voice(request: Request):
    headers = request.headers
    if headers.get("x-jay-voice") != "1":
        return reply(403)
    if request.method == "POST" and headers.get("content-type") != "application/sdp":
        return reply(403)
    key = session.api_key()
    if not key:
        return reply(503, error="AI 서버에 OPENAI_API_KEY를 설정해 주세요.")
    limit = session.limit_seconds()
    if request.method == "GET":
        return reply(200, limit=limit)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            return reply(413)
        body.extend(chunk)
    if not body.startswith(b"v=0") or b"m=audio " not in body:
        return reply(400)
    if session.opening.locked():
        return reply(409, error="다른 음성 연결을 준비 중이에요.")
    try:
        async with session.opening, asyncio.timeout(25):
            answer = await session.create_session(body.decode(), key)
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
    return reply(200, sdp=answer, limit=limit)


@router.websocket("/events")
async def events(ws: WebSocket):
    await ws.accept()
    turns = Turns()
    clock = asyncio.get_running_loop().time
    # 세션 연결 준비 시간 45초와 실제 시연 시간을 합한 상한.
    expires = clock() + 45 + session.limit_seconds()
    conversation_id = uuid4().hex
    pending = None
    request_id = None
    incoming = asyncio.create_task(ws.receive_text())
    try:
        while clock() < expires:
            deadline = min(turns.deadline or expires, expires)
            tasks = [incoming, pending] if pending else [incoming]
            done, _ = await asyncio.wait(
                tasks, timeout=max(0, deadline - clock()), return_when=asyncio.FIRST_COMPLETED
            )
            if clock() >= expires:
                break
            # 새 발화와 이전 결과가 함께 도착하면 취소/정정을 먼저 처리한다.
            if incoming in done:
                data = incoming.result()
                if len(data) > 16384:
                    await ws.close(code=1009)
                    return
                caption = turns.accept(LiveEvent.model_validate_json(data), clock())
                if len(turns.text) > 8192 or len(turns.seen) > 10000:
                    await ws.close(code=1009)
                    return
                if caption:
                    if pending and not backchannel(caption):
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                        pending = None
                        await ws.send_json({"type": "request_cancelled", "request_id": request_id})
                    await ws.send_json({"type": "caption", "text": caption})
                incoming = asyncio.create_task(ws.receive_text())
            if pending and pending in done:
                await ws.send_json(pending.result())
                pending = None
            if turns.deadline is not None and clock() >= turns.deadline:
                message = turns.flush()
                if message and message["type"] == "command" and not message["repeat"]:
                    request_id = uuid4().hex
                    await ws.send_json(
                        {
                            "type": "request_started",
                            "request_id": request_id,
                            "delegation_id": message["delegation_id"],
                        }
                    )
                    pending = asyncio.create_task(
                        process_command({**message, "request_id": request_id}, conversation_id)
                    )
                elif message:
                    await ws.send_json(message)
        await ws.close()
    except WebSocketDisconnect:
        return
    except (ValueError, KeyError):
        await ws.close(code=1007)
    finally:
        tasks = [incoming, pending] if pending else [incoming]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
