import pytest
from pydantic import ValidationError

from app.common.schemas import ClientAction
from app.tools.client.chart import update_chart

PARAMS = dict(
    stock_name=None, frame="day", enable=[], disable=["RSI"], clear_all=False, ma_mode="add", periods=[120]
)


@pytest.mark.parametrize(
    "override",
    [
        {"periods": [1]},
        {"periods": [401]},
        {"periods": [True]},
        {"periods": [5] * 6},
        {"enable": ["RSI"]},
        {"frame": "year"},
        {"enable": ["unknown"]},
        {"ma_mode": None},
        {"periods": [], "ma_mode": None, "disable": [], "frame": None},
        {"target": "server"},
        {"ma_mode": "remove", "enable": ["이동평균선"]},
        {"disable": ["이동평균선"]},
    ],
)
def test_reject_invalid_chart(override):
    with pytest.raises(ValidationError):
        update_chart.invoke({**PARAMS, **override})


@pytest.mark.parametrize("ma_mode", ["add", "replace"])
def test_moving_average_with_periods_is_one_request(ma_mode):
    params = {**PARAMS, "disable": [], "enable": ["이동평균선", "RSI"], "ma_mode": ma_mode, "periods": [20]}
    result = update_chart.invoke(params).action.params
    assert result.enable == ["RSI"] and result.periods == [20] and result.ma_mode == ma_mode


def test_action_type_and_params_must_match():
    action = update_chart.invoke(PARAMS).action
    assert action.type == "update_chart"
    assert action.params.periods == [120]
    with pytest.raises(ValidationError):
        ClientAction(type="open_order_review", params=action.params)
