"""텍스트 API와 음성 모듈이 공유하는 요청과 응답."""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agents.chart.schemas import ChartParams
from app.agents.trade.schemas import LimitReference, OrderIntent


class AgentRequest(BaseModel):
    """직접 입력한 문장 또는 음성 모듈이 전사·위임 이벤트로 구성한 요청문."""

    model_config = ConfigDict(str_strip_whitespace=True, str_min_length=1, extra="forbid")

    request_id: str = Field(max_length=80)
    conversation_id: str = Field(max_length=80)
    text: str = Field(max_length=500)
    input_type: Literal["text", "voice"] = "text"


class ClientAction(BaseModel):
    """프론트에서 실행할 수 있는 동작과 검증된 인자."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["open_order_review", "request_limit_reference", "update_chart"]
    params: OrderIntent | LimitReference | ChartParams

    @model_validator(mode="after")
    def validate_params(self) -> Self:
        if self.type == "request_limit_reference":
            if not isinstance(self.params, LimitReference):
                raise ValueError("지정가 후보 조회 조건이 필요합니다.")
            return self
        if self.type == "update_chart":
            if not isinstance(self.params, ChartParams):
                raise ValueError("차트 변경 인자가 필요합니다.")
            return self
        if not isinstance(self.params, OrderIntent) or self.params.missing_fields:
            raise ValueError("주문 조건이 모두 있어야 검토를 요청할 수 있습니다.")
        return self


class AgentResponse(BaseModel):
    """주문 요청의 success는 조건 추출 완료를 뜻한다. 화면 반영과 주문 제출은 별개다."""

    model_config = ConfigDict(str_strip_whitespace=True, str_min_length=1, extra="forbid")

    request_id: str
    status: Literal["success", "needs_clarification", "error", "cancelled"]
    answer: str
    action: ClientAction | None = None

    @model_validator(mode="after")
    def check_action_status(self) -> Self:
        if self.action is not None and self.status != "success":
            raise ValueError("성공한 요청에만 클라이언트 동작을 전달할 수 있습니다.")
        return self
