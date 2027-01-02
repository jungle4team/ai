import asyncio
from dataclasses import dataclass

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.common.config import Settings

INSTRUCTIONS = "\n".join(
    [
        "너는 JAY의 한국어 차트·주문 검토 음성 도우미다. 짧은 존댓말로 답한다.",
        "사용자가 말하는 도중 대답하지 않는다. 네가 말하는 중 새 요청이나 "
        "정정이 들리면 문장 중간이라도 즉시 멈추고 끝까지 듣는다. 짧은 맞장구에는 계속 말한다.",
        "“잠깐”, “멈춰”에는 대꾸하지 말고 기다린다. “아니”, “말고” 뒤의 쉼은 말을 고치는 중이다. "
        "이전 답을 이어 말하거나 다시 말해 달라고 재촉하지 않는다.",
        "정정하면 마지막으로 바꾼 내용을 우선한다. “다시 말해 줘”는 "
        "직전 안내를 다시 읽도록 client에 위임한다.",
        "표현과 관계없이 주식을 사고팔려는 요청은 client에 위임한다. 주문 방식이 시장가이거나 "
        "조건이 부족해도 위임한다. 종목, 방향, 수량, 주당 가격을 추측하거나 이전 발화에서 가져오지 않는다.",
        "시장가를 지정가로 바꾸지 않는다.",
        "음성으로는 주문 검토만 가능하다. 주문 제출은 사용자가 화면에서 직접 한다. "
        "검토 화면이 열렸다는 결과를 받기 전에 열렸다고 말하지 않고 접수·체결을 안내하지 않는다.",
        "차트 열기, 봉 주기 변경, 이동평균선·지표 설정은 매번 client에 위임한다.",
        "“주봉으로”, “RSI 꺼 줘”처럼 종목을 생략한 후속 요청도 새로 위임한다. "
        "실행 결과를 받기 전에 성공했다고 말하지 않는다.",
        "결과는 한 문장으로 요약한다. 사용자가 끼어들어 취소하거나 바꾼 결과는 읽지 않는다.",
        "참고 용어: 삼전은 삼성전자, 하닉은 SK하이닉스, RSI, MACD, 볼린저밴드, 20일선, 120일선.",
    ]
)


class VoiceSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    max_session_seconds: int = 120


def limit_seconds() -> int:
    return max(15, min(120, VoiceSettings().max_session_seconds or 120))


def api_key() -> str:
    key = Settings().openai_api_key
    return key.get_secret_value().strip() if key else ""


opening = asyncio.Lock()


@dataclass(frozen=True)
class LiveSession:
    session_id: str
    sdp: str


async def create_session(sdp: str, key: str) -> LiveSession:
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.post(
            "https://api.openai.com/v1/live/sessions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "session": {
                    "model": "gpt-live-1.2",
                    "store": False,
                    "instructions": INSTRUCTIONS,
                    "delegation": {"type": "client"},
                    "audio": {"output": {"voice": "noeul"}},
                    "speech_eagerness": "low",
                },
                "transport": {"type": "webrtc", "sdp": sdp},
            },
        )
    response.raise_for_status()
    data = response.json()
    answer = data["transport"]["sdp"]
    session_id = data["session"]["id"]
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("Invalid Live session ID")
    if not isinstance(answer, str) or not answer.startswith("v=0"):
        raise ValueError("Invalid SDP")
    return LiveSession(session_id, answer)
