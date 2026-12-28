"""음성 모듈과 오케스트레이터가 주고받는 요청과 응답."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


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
