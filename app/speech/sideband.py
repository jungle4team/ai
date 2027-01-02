"""WebRTC 세션에 붙는 서버 전용 연결. 오디오 복사본은 전사 검증 전에 버린다."""

import asyncio
import json
from contextlib import asynccontextmanager, suppress
from urllib.parse import quote
from uuid import uuid4

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from app.speech.stt import LiveEvent

CLOSE_TIMEOUT = 2
SPEECH_EVENTS = ("session.input_transcript.delta", "session.delegation.created")


class Sideband:
    def __init__(self, socket: ClientConnection):
        self.socket = socket
        self.closed = False

    async def receive(self) -> LiveEvent | None:
        while True:
            data = json.loads(await self.socket.recv())
            if not isinstance(data, dict):
                raise ValueError("Invalid Live event")
            kind = data.get("type")
            if kind == "session.closed":
                self.closed = True
                return None
            if kind in ("session.error", "error"):
                raise ValueError("Live session error")
            if kind in SPEECH_EVENTS:
                return LiveEvent.model_validate(data)

    async def say(self, message: str, delegation_id: str | None):
        await self.socket.send(
            json.dumps(
                {
                    "type": "session.commentary.append",
                    "event_id": uuid4().hex,
                    "delegation_id": delegation_id,
                    "content": message,
                },
                ensure_ascii=False,
            )
        )

    async def finish(self):
        """일반 수신 작업을 정리한 뒤 종료 응답만 기다린다."""
        if self.closed:
            return
        with suppress(TimeoutError, WebSocketException, OSError, ValueError):
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await self.socket.send(json.dumps({"type": "session.close"}))
                while not self.closed:
                    await self.receive()


@asynccontextmanager
async def attach(session_id: str, key: str):
    uri = f"wss://api.openai.com/v1/live/sessions/{quote(session_id, safe='')}/attach"
    async with connect(
        uri,
        additional_headers={"Authorization": f"Bearer {key}"},
        max_size=1024 * 1024,
        open_timeout=8,
        close_timeout=CLOSE_TIMEOUT,
    ) as socket:
        live = Sideband(socket)
        try:
            yield live
        finally:
            await live.finish()
