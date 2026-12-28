import pytest
from pydantic import ValidationError

from app.agents.trade.schemas import OrderDraft
from app.common.schemas import AgentRequest
from app.orchestrator.state import OrchestratorState, get_form_applied


def test_blank_command_is_rejected():
    with pytest.raises(ValidationError):
        AgentRequest(request_id="req_001", conversation_id="conv_001", text="  ")


def test_limit_order_requires_price():
    fields = {"symbol": "005930", "side": "BUY", "quantity": 10, "order_type": "LIMIT"}
    assert OrderDraft(**fields).missing_fields == ["limit_price"]
    assert OrderDraft(**fields, limit_price=70_000).missing_fields == []


def test_order_type_is_not_assumed():
    draft = OrderDraft(symbol="005930", side="BUY", quantity=10)
    assert draft.order_type is None
    assert draft.missing_fields == ["order_type"]


@pytest.mark.parametrize(
    "fields",
    [
        {"symbol": "5930"},
        {"side": "HOLD"},
        {"quantity": 0},
        {"quantity": True},
        {"quantity": 1.5},
        {"limit_price": -100},
        {"order_type": "MARKET", "limit_price": 70_000},
        {"submit": True},
    ],
)
def test_invalid_order_fields_are_rejected(fields):
    with pytest.raises(ValidationError):
        OrderDraft(**fields)


def test_form_ack_distinguishes_failure_from_no_matching_result():
    request = AgentRequest(request_id="req_002", conversation_id="conv_001", text="삼성전자 10주 시장가 매수")
    state: OrchestratorState = {"request": request}
    assert get_form_applied(state) is None

    state["form_ack"] = {"request_id": "req_001", "applied": True}
    assert get_form_applied(state) is None

    state["form_ack"] = {"request_id": request.request_id, "applied": False}
    assert get_form_applied(state) is False
