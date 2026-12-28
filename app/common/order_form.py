"""화면과 직접 연결된 호출자가 에이전트 응답을 받은 뒤 사용할 선택적 전달 함수."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypedDict

from pydantic import TypeAdapter

from app.agents.trade.schemas import OrderIntent
from app.common.schemas import AgentResponse


class OrderFormAck(TypedDict):
    request_id: str
    applied: bool


ApplyForm = Callable[[str, OrderIntent], Awaitable[OrderFormAck]]
_ack_adapter = TypeAdapter(OrderFormAck)


async def apply_order_form(response: AgentResponse, apply_form: ApplyForm) -> bool | None:
    """현재 요청의 화면 반영 여부를 반환한다. 확인할 수 없으면 None이다."""
    action = response.action
    if response.status != "success" or action is None or action.type != "open_order_review":
        return None

    try:
        result = await asyncio.wait_for(apply_form(response.request_id, action.params), timeout=5)
        ack = _ack_adapter.validate_python(result, strict=True)
    except Exception:
        return None

    return ack["applied"] if ack["request_id"] == response.request_id else None
