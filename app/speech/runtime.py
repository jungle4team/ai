"""한 음성 연결의 발화, 오케스트레이터 작업, 화면 결과 대기를 관리한다."""

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect, WebSocketException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator

from app.speech.commands import process_command
from app.speech.sideband import Sideband
from app.speech.stt import Turns

logger = logging.getLogger(__name__)

ACTION_TIMEOUTS = {"open_order_review": 20.0, "update_chart": 5.0, "control_screen": 15.0}
TIMEOUT_MESSAGE = "화면에 반영됐는지 확인하지 못했어요. 화면을 확인해 주세요."
NO_RESULT = "아직 안내한 결과가 없어요."


class ActionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_min_length=1)

    type: Literal["action_result"]
    request_id: str = Field(max_length=80)
    status: Literal["applied", "failed", "skipped"]
    message: str | None = Field(max_length=300)

    @field_validator("message")
    @classmethod
    def check_message(cls, message: str | None, info: ValidationInfo) -> str | None:
        status = info.data.get("status")
        if status is not None and (status == "skipped") != (message is None):
            raise ValueError("건너뛴 경우에만 안내 문구를 생략합니다.")
        if message and not message.isprintable():
            raise ValueError("안내 문구는 한 줄로 보내 주세요.")
        return message


@dataclass
class ActiveRequest:
    request_id: str
    delegation_id: str | None
    task: asyncio.Task | None
    action_deadline: float | None = None


class VoiceRuntime:
    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.conversation_id = uuid4().hex
        self.turns = Turns()
        self.active: ActiveRequest | None = None
        self.last_result = ""
        self.clock = asyncio.get_running_loop().time

    async def cancel(self):
        old, self.active = self.active, None
        if old is None:
            return
        if old.task:
            old.task.cancel()
            await asyncio.gather(old.task, return_exceptions=True)
        await self.ws.send_json({"type": "request_cancelled", "request_id": old.request_id})

    async def start_turn(self, live: Sideband):
        command = self.turns.flush()
        if not command or command["type"] != "command":
            return
        delegation_id = command.pop("delegation_id")
        if command.pop("repeat"):
            await live.say(self.last_result or NO_RESULT, delegation_id)
            return
        # 화면 처리 중인 이전 요청은 새 업무 명령이 확정된 뒤에만 교체한다.
        await self.cancel()
        request_id = uuid4().hex
        await self.ws.send_json({"type": "request_started", "request_id": request_id})
        command["request_id"] = request_id
        task = asyncio.create_task(process_command(command, self.conversation_id))
        self.active = ActiveRequest(request_id, delegation_id, task)

    async def announce(self, live: Sideband, text: str, delegation_id: str | None):
        await live.say(text, delegation_id)
        self.last_result = text

    async def command_ready(self, live: Sideband):
        active = self.active
        if not active or not active.task or not active.task.done():
            return
        command = active.task.result()
        active.task = None
        await self.ws.send_json(command)
        if command["action"] is not None:
            active.action_deadline = self.clock() + ACTION_TIMEOUTS[command["action"]["type"]]
        else:
            self.active = None
            await self.announce(live, command["answer"], active.delegation_id)

    async def action_result(self, live: Sideband, data: dict):
        active = self.active
        if not active or active.action_deadline is None or data.get("request_id") != active.request_id:
            return
        try:
            result = ActionResult.model_validate(data)
        except ValidationError as exc:
            # 입력값, 예외 원문, 클라이언트가 임의로 붙인 키는 기록하지 않는다.
            fields = {
                name if name in ActionResult.model_fields else "extra"
                for error in exc.errors(include_input=False, include_context=False, include_url=False)
                for name in error["loc"][:1]
            }
            logger.warning(
                "Invalid action_result request_id=%s fields=%s", active.request_id, ",".join(sorted(fields))
            )
            return
        self.active = None
        if result.message is not None:
            await self.announce(live, result.message, active.delegation_id)

    async def run(self, live: Sideband):
        await self.ws.send_json({"type": "sideband_ready"})
        speech = asyncio.create_task(live.receive())
        client = asyncio.create_task(receive_control(self.ws))
        try:
            while True:
                tasks = [speech, client]
                deadlines = [self.turns.deadline] if self.turns.deadline else []
                if self.active:
                    if self.active.task:
                        tasks.append(self.active.task)
                    elif self.active.action_deadline:
                        deadlines.append(self.active.action_deadline)
                timeout = max(0, min(deadlines) - self.clock()) if deadlines else None
                done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)

                control = client.result() if client in done else None
                if control and control["type"] == "session_stop":
                    return
                # 같은 회차에 도착한 취소·정정은 화면 결과와 모델 응답보다 우선한다.
                if speech in done:
                    event = speech.result()
                    if event is None:
                        return
                    speech = asyncio.create_task(live.receive())
                    signal = self.turns.accept(event, self.clock())
                    if len(self.turns.text) > 8192 or len(self.turns.seen) > 10000:
                        raise ValueError("Live event limit exceeded")
                    if signal == "interrupt" or (signal == "speech" and self.active and self.active.task):
                        await self.cancel()

                if self.turns.deadline and self.clock() >= self.turns.deadline:
                    await self.start_turn(live)
                active = self.active
                if active and active.action_deadline and self.clock() >= active.action_deadline:
                    await self.cancel()
                    await self.announce(live, TIMEOUT_MESSAGE, active.delegation_id)
                if control:
                    await self.action_result(live, control)
                    client = asyncio.create_task(receive_control(self.ws))
                await self.command_ready(live)
        finally:
            remaining = [speech, client]
            if self.active and self.active.task:
                remaining.append(self.active.task)
            self.active = None
            for task in remaining:
                task.cancel()
            await asyncio.gather(*remaining, return_exceptions=True)


async def receive_control(ws: WebSocket) -> dict:
    """브라우저가 보낸 전사나 위임은 업무 실행에 사용하지 않는다."""
    while True:
        frame = await ws.receive()
        if frame["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(frame["code"])
        raw = frame.get("text")
        if not isinstance(raw, str):
            raise WebSocketException(code=1003)
        if len(raw) > 16384:
            raise WebSocketException(code=1009)
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise WebSocketException(code=1007) from exc
        if isinstance(data, dict) and data.get("type") in ("session_stop", "action_result"):
            return data
