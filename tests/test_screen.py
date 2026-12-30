import json
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from app.common.schemas import AgentRequest, ClientAction
from app.orchestrator.graph import build_graph
from app.speech.runtime import ACTION_TIMEOUTS
from app.tools import CLIENT_TOOLS
from app.tools.client.screen import control_screen

CHART = dict(
    kind="set_chart",
    stock_name="하이닉스",
    frame="5m",
    enable=["RSI"],
    disable=[],
    clear_all=False,
    ma_mode=None,
    periods=[],
)


def plan(*steps):
    return control_screen.invoke({"steps": list(steps)}).action


def test_steps_keep_the_spoken_order():
    action = plan(CHART, {"kind": "set_block", "block": "호가", "action": "enlarge"})
    assert action.type == "control_screen"
    sent = json.loads(action.model_dump_json())["params"]["steps"]
    assert [step["kind"] for step in sent] == ["set_chart", "set_block"]
    assert sent[0]["frame"] == "5m" and sent[0]["stock_name"] == "하이닉스"


@pytest.mark.parametrize(
    "step",
    [
        {"kind": "set_block", "block": "주문", "action": "show"},
        {"kind": "set_block", "block": "오늘 주문", "action": "hide"},
        {"kind": "make_tab", "name": None, "blocks": ["차트", "주문"], "from_usage": False},
        {"kind": "submit_order", "stock_name": "삼성전자"},
        {"kind": "go_page", "page": "order"},
    ],
)
def test_order_blocks_and_unknown_steps_are_rejected(step):
    with pytest.raises(ValidationError):
        plan(step)


@pytest.mark.parametrize(
    "step",
    [
        {**CHART, "frame": "2m"},
        {**CHART, "enable": [], "frame": None, "stock_name": None},
        {"kind": "set_chart_style", "chart_type": None, "support_lines": None},
        {"kind": "make_tab", "name": None, "blocks": [], "from_usage": False},
        {"kind": "make_tab", "name": None, "blocks": ["차트"], "from_usage": True},
        {"kind": "set_flow_term", "days": 3},
        {"kind": "show_stock", "stock_name": " "},
        {"kind": "undo", "target": "order"},
    ],
)
def test_invalid_steps_are_rejected(step):
    with pytest.raises(ValidationError):
        plan(step)


@pytest.mark.parametrize("count", [0, 7])
def test_step_count_is_limited(count):
    with pytest.raises(ValidationError):
        plan(*[{"kind": "undo"}] * count)


def test_action_type_and_params_must_match():
    action = plan({"kind": "undo"})
    with pytest.raises(ValidationError):
        ClientAction(type="update_chart", params=action.params)


def test_voice_waits_for_every_client_action():
    assert {tool.name for tool in CLIENT_TOOLS} == ACTION_TIMEOUTS.keys()


def test_strict_schema_has_no_unsupported_keywords():
    schema = json.dumps(convert_to_openai_tool(control_screen, strict=True))
    assert not any(f'"{word}"' in schema for word in ("oneOf", "allOf", "default", "minLength", "maxLength"))


@pytest.mark.anyio
async def test_graph_returns_the_screen_action():
    call = {"name": "control_screen", "args": {"steps": [{"kind": "go_page", "page": "my_tab"}]}, "id": "c1"}
    model = Mock(spec=BaseChatModel)
    model.bind_tools.return_value.ainvoke = AsyncMock(return_value=AIMessage(content="", tool_calls=[call]))
    request = AgentRequest(request_id="r1", conversation_id="c1", text="내 탭으로 이동해 줘")
    response = (await build_graph(model).ainvoke({"request": request}))["response"]
    assert response.status == "success" and response.action.type == "control_screen"
    assert response.action.params.steps[0].page == "my_tab"
