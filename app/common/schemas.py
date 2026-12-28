"""음성 모듈과 오케스트레이터가 주고받는 요청과 응답."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agents.trade.schemas import OrderIntent


class AgentRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, str_min_length=1)

    request_id: str
    conversation_id: str
    text: str


class AgentResponse(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, str_min_length=1)

    request_id: str
    status: Literal["success", "needs_clarification", "error", "cancelled"]
    answer: str


class TextRequest(AgentRequest):
    """Spring에서 받는 텍스트 전용 입력. 호출자가 도구나 계좌를 지정할 수 없다."""

    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(max_length=80)
    conversation_id: str = Field(max_length=80)
    text: str = Field(max_length=500)


class TextResponse(AgentResponse):
    """success는 해석 완료를 뜻한다. 화면 반영, 실제 주문 생성 및 제출과 별개다."""

    order_intent: OrderIntent | None = None
    source: Literal["model", "example"] = "model"
