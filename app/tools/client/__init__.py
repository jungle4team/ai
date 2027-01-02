"""프론트에 전달할 동작을 준비한다. 화면 실행은 클라이언트가 담당한다."""

from pydantic import BaseModel, ConfigDict

from app.common.schemas import ClientAction


class ClientToolResult(BaseModel):
    """클라이언트 도구가 만든 화면 동작과 사용자 안내."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_min_length=1, frozen=True)

    action: ClientAction
    answer: str
