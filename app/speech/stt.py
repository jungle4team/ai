"""GPT-Live 전사와 위임을 한 발화로 묶는다. 연결마다 별도 인스턴스를 쓴다."""

import re
from typing import Literal

from pydantic import BaseModel, Field


class Delegation(BaseModel):
    id: str
    target: str


class LiveEvent(BaseModel):
    type: str
    event_id: str | None = None
    delta: str = Field(default="", max_length=4096)
    start_ms: float | None = None
    end_ms: float | None = None
    offset_ms: float | None = None
    delegation: Delegation | None = None


STOP = re.compile(
    r"(?:잠깐(?:만요?|요)?|잠시만요?|기다려(?:줘|주세요)?|그만(?:해|해줘)?|^(?:아니)?취소(?:해|해줘|해주세요)?|멈춰(?:줘|주세요)?|스톱)$"
)
WAIT = re.compile(r"(?:말고|아니(?:야|요|고|라)?|정정할게)$")
REPEAT = re.compile(
    r"(?:잠깐만?|아니요?|방금(?:거|꺼|답변)?)?(?:다시(?:한번)?|한번더)"
    r"(?:말(?:씀)?해|읽어|들려|알려|듣기)(?:봐|줘요?|주세요|줄래요?)?$"
)
COMMAND = re.compile(
    r"보여|바꿔|열어|띄워|켜|꺼|넣어|추가|빼줘|설정해|말고|아니|정정할게|"
    r"(?:[일주월]봉|일선|RSI|MACD|알에스아이|맥디)(?:으로|로)?$",
    re.I,
)
LISTENING = "듣고 있어요. 이어서 말씀하세요."


def compact(text: str) -> str:
    return re.sub(r"[\s,，.。!?…]+", "", text)


def days(match: re.Match) -> str:
    digits = "영일이삼사오육칠팔구"
    parts = re.fullmatch(
        r"(?:([일이삼사]?)백)?(?:([일이삼사오육칠팔구]?)십)?([일이삼사오육칠팔구]?)", compact(match[1])
    )
    if not parts:
        return match[0]

    def factor(value: str | None) -> int:
        return 0 if value is None else digits.index(value or "일")

    n = 100 * factor(parts[1]) + 10 * factor(parts[2]) + digits.index(parts[3])
    return f"{n}일선" if 2 <= n <= 400 else match[0]


def normalize(text: str) -> str:
    text = re.sub(r"알\s*에스\s*아이|r\s*s\s*i", "RSI", text, flags=re.I)
    text = re.sub(r"엠\s*에이\s*씨\s*디|맥\s*디|m\s*a\s*c\s*d", "MACD", text, flags=re.I)
    text = re.sub(r"([일주월])\s+봉", r"\1봉", text)
    return re.sub(r"([일이삼사오육칠팔구십백]+(?:\s+[일이삼사오육칠팔구십백]+)*)\s*일\s*선", days, text)


def backchannel(text: str) -> bool:
    said = compact(text)
    return not said or bool(re.fullmatch(r"응+|네+|어+|그래|맞아|음+|알겠어|고마워", said))


class Turns:
    def __init__(self):
        self.seen: set[str] = set()
        self.text = ""
        self.job = None
        self.last_end = self.consumed = -1
        self.deadline = None

    def accept(self, event: LiveEvent, now: float) -> Literal["interrupt", "speech"] | None:
        """중단·정정과 일반 발화를 구분한다. 새 명령 여부는 flush에서 확정한다."""
        if event.event_id:
            if event.event_id in self.seen:
                return None
            self.seen.add(event.event_id)
        if event.type == "session.input_transcript.delta" and event.delta:
            if event.end_ms is not None and event.end_ms <= self.consumed:
                return None
            previous = compact(self.text)
            if (
                event.start_ms is not None
                and self.last_end >= 0
                and event.start_ms - self.last_end > 1800
                and previous
                and not WAIT.search(previous)
            ):
                self.text, self.job = "", None
            self.text += event.delta
            if event.end_ms is not None:
                self.last_end = event.end_ms
            if STOP.search(compact(self.text)):
                self.reset()
                return "interrupt"
        elif event.type == "session.delegation.created":
            d = event.delegation
            if not d or not d.id or d.target != "client" or "job:" + d.id in self.seen:
                return None
            self.seen.add("job:" + d.id)
            if (
                not self.text
                and self.consumed >= 0
                and event.offset_ms is not None
                and event.offset_ms <= self.consumed
            ):
                return None
            self.job = d.id
        else:
            return None

        said = compact(self.text)
        incomplete = re.search(r"(?:으로|바꾸고|보여주고|그리고|이랑|하고|차트를)$", said)
        delay = 1.5
        correcting = WAIT.search(said)
        if correcting:
            delay = 3
        elif not said:
            delay = 2
        elif self.job and not incomplete:
            delay = 0.5
        self.deadline = now + delay
        if event.type == "session.input_transcript.delta" and not backchannel(said):
            return "interrupt" if correcting else "speech"
        return None

    def reset(self):
        self.text = ""
        self.job = self.deadline = None
        self.consumed = self.last_end

    def flush(self) -> dict | None:
        request, job = self.text.strip(), self.job
        self.reset()
        said = compact(request)
        if backchannel(said):
            return None
        if WAIT.search(said):
            return {"type": "caption", "text": LISTENING}
        # “주봉 다시 알려 줘”는 새 요청이다. 명시적인 “다시 듣기”는 앞선 미확정 명령도 실행하지 않는다.
        suffix = REPEAT.search(said)
        command = said[: suffix.start()] if suffix else said
        repeat = bool(suffix and (not command or said.endswith("듣기")))
        if job or repeat or COMMAND.search(command):
            return {"type": "command", "text": normalize(request), "delegation_id": job, "repeat": repeat}
        return None
