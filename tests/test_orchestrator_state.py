import pytest
from pydantic import ValidationError

from app.agents.trade.schemas import OrderIntent
from app.common.schemas import AgentRequest, AgentResponse, ClientAction


def test_blank_command_is_rejected():
    with pytest.raises(ValidationError):
        AgentRequest(request_id="req_001", conversation_id="conv_001", text="  ")


def test_limit_order_requires_price():
    fields = {"symbol": "005930", "side": "BUY", "quantity": 10, "order_type": "LIMIT"}
    assert OrderIntent(**fields).missing_fields == ["limit_price"]
    assert OrderIntent(**fields, limit_price=70_000).missing_fields == []


def test_order_type_is_not_assumed():
    intent = OrderIntent(symbol="005930", side="BUY", quantity=10)
    assert intent.order_type is None
    assert intent.missing_fields == ["order_type"]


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
        OrderIntent(**fields)


def test_existing_three_field_request_defaults_to_text():
    request = AgentRequest(request_id="req_001", conversation_id="conv_001", text="  삼성전자 10주 매수  ")
    assert request.input_type == "text"
    assert request.text == "삼성전자 10주 매수"


def test_only_complete_order_reviews_are_allowed_as_client_actions():
    intent = OrderIntent(symbol="005930", side="BUY", quantity=10, order_type="MARKET")
    with pytest.raises(ValidationError):
        ClientAction(type="submit_order", params=intent)
    with pytest.raises(ValidationError):
        ClientAction(type="open_order_review", params=OrderIntent(symbol="005930"))


@pytest.mark.parametrize("status", ["needs_clarification", "error", "cancelled"])
def test_non_success_responses_cannot_carry_an_action(status):
    action = ClientAction(
        type="open_order_review",
        params=OrderIntent(symbol="005930", side="BUY", quantity=10, order_type="MARKET"),
    )
    with pytest.raises(ValidationError):
        AgentResponse(request_id="req_001", status=status, answer="처리하지 않았어요.", action=action)


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol_source": "CURRENT_CHART"},
        {"symbol": None},
        {"symbol": "invalid"},
        {"quantity": 0},
        {"side": "UNKNOWN"},
        {"venue": "SESSION"},
        {"limit_price": 10000},
        {"account_id": "123"},
    ],
)
def test_invalid_reference_params_are_rejected(changes):
    params = dict(symbol_source="EXPLICIT", symbol="035720", quantity=2, side="BUY", venue=None)
    with pytest.raises(ValidationError):
        ClientAction(type="request_limit_reference", params=params | changes)
