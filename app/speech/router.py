"""로컬 Vite를 통해 세션을 열고, 오디오 대신 전사·위임 이벤트만 받는다."""

import asyncio
import logging
import re
from uuid import uuid4

import httpx
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from app.speech import session
from app.speech.commands import process_command
from app.speech.stt import LiveEvent, Turns, backchannel

router = APIRouter(prefix="/__jay/voice", tags=["speech"])
logger = logging.getLogger("uvicorn.error")


def local(connection: Request | WebSocket) -> bool:
    host = connection.headers.get("host", "")
    return bool(re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?", host))


def reply(status: int, **data):
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store"})


@router.api_route("", methods=["GET", "POST"])
async def voice(request: Request):
    headers = request.headers
    if not local(request) or headers.get("x-jay-voice") != "1":
        return reply(403)
    if request.method == "POST" and (
        headers.get("origin") != "http://" + headers["host"]
        or headers.get("content-type") != "application/sdp"
    ):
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
    if not local(ws) or ws.headers.get("origin") != "http://" + ws.headers["host"]:
        await ws.close(code=1008)
        return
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
                        logger.info("voice request_cancelled id=%s", request_id)
                        await ws.send_json({"type": "request_cancelled", "request_id": request_id})
                    await ws.send_json({"type": "caption", "text": caption})
                incoming = asyncio.create_task(ws.receive_text())
            if pending and pending in done:
                result = pending.result()
                await ws.send_json(result)
                logger.info(
                    "voice command id=%s status=%s action=%s",
                    request_id,
                    result.get("status"),
                    (result.get("action") or {}).get("type"),
                )
                pending = None
            if turns.deadline is not None and clock() >= turns.deadline:
                message = turns.flush()
                if message and message["type"] == "command" and not message["repeat"]:
                    request_id = uuid4().hex
                    logger.info(
                        "voice request_started id=%s delegated=%s",
                        request_id,
                        bool(message["delegation_id"]),
                    )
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
