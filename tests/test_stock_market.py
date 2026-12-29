from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.tools import ToolException

from app.tools import stocks
from app.tools.client.trade import open_order_review
from app.tools.server.market import lookup_symbol

pytestmark = pytest.mark.anyio


async def review(text, name="카카오", **changes):
    args = dict(stock_name=name, side="BUY", quantity=2, order_type="MARKET", limit_price=None)
    return await open_order_review.ainvoke(args | changes, config={"configurable": {"order_text": text}})


async def test_search_and_review_share_exact_match(market_backend):
    assert "035720" in await lookup_symbol.ainvoke({"stock_name": "카카오"})
    result = await review("카카오 두 주 시장가로 사 줘")
    assert result.action.params.symbol == "035720"
    assert [r.url.params["query"] for r in market_backend] == ["카카오", "카카오"]
    assert (await review("삼성전자우 2주 시장가 매수", "005935")).action.params.symbol == "005935"


@pytest.mark.parametrize(
    "text",
    [
        "카카오뱅크 2주 매수",
        "카카오 삼성전자 2주 매수",
        "카카오 000660 2주 매수",
        "삼전 말고 카카오 2주 매수",
        "카카오와 하닉 두 주 매수",
        "1035720 2주 매수",
        "삼성중공업 2주 매수",
    ],
)
async def test_mismatch_or_multiple_stocks_are_not_reviewed(text):
    with pytest.raises(ToolException, match="종목 하나"):
        await review(text)


async def test_ambiguous_search_and_empty_search_are_distinct():
    with pytest.raises(ToolException, match="삼성전자.*삼성중공업"):
        await review("삼성 두 주 매수", "삼성")
    with pytest.raises(ToolException, match="없어요"):
        await review("미등록 두 주 매수", "미등록")


@pytest.mark.parametrize("rows", [None, [{"name": "카카오", "symbol": "bad"}], httpx.ReadTimeout("private")])
async def test_failed_search_does_not_guess(monkeypatch, rows):
    fetch = AsyncMock(side_effect=rows) if isinstance(rows, Exception) else AsyncMock(return_value=rows)
    monkeypatch.setattr(stocks, "market_data", fetch)
    with pytest.raises(ToolException, match="검색에 실패"):
        await review("카카오 두 주 매수")


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("삼성 2주 사줘", "삼성"),
        ("모르는종목 2주 사줘", "모르는종목"),
        ("카카오 2주 사줘", None),
        ("카카오뱅크 2주 사줘", "카카오"),
        ("카카오 삼전 2주 사줘", "카카오"),
        ("카카오 2주 시장가 매수", "카카오"),
        ("카카오 2주 주당 0원 매수", "카카오"),
        ("카카오 2주 -1만원 매수", "카카오"),
        ("카카오 2주 지정가 매수", "카카오"),
        ("카카오 2주 사지 마", "카카오"),
        ("2주 사줘 아니 취소", None),
        ("2주 매수하고 2주 매도", None),
        ("2주 팔아줘", None),
        ("KRX NXT 2주 매수", None),
        ("2.5주 매수", None),
        ("3주 매수", None),
        ("매수해 줘", None),
    ],
)
async def test_missing_model_order_type_never_implies_reference(text, name):
    with pytest.raises(ToolException):
        await review(text, name, order_type=None)


@pytest.mark.parametrize("verb", ["사줘", "사 주세요", "매수해 주세요"])
async def test_reference_preserves_stock_code_and_venue(verb):
    result = await review(f"NXT에서 005930 2주 {verb}", "005930", order_type="REFERENCE", venue="NXT")
    assert result.action.type == "request_limit_reference"
    assert result.action.params.symbol == "005930"
    assert result.action.params.venue == "NXT"


@pytest.mark.parametrize(
    "text",
    [
        "카카오 2주 주당 4만원에 매수해줘",
        "카카오 2주 주당 4만원에 매수할래",
        "카카오 2주만 4만원에 매수 주문서 열어줘",
        "부탁 하나만 할게요. 카카오 2주 주당 4만원으로 주문서 좀 띄워주시겠어요?",
    ],
)
async def test_order_wording_does_not_change_limit_review(text):
    result = await review(text, order_type="LIMIT", limit_price=40000)
    assert result.action.type == "open_order_review"
    assert result.action.params.symbol == "035720"
    assert result.action.params.limit_price == 40000


@pytest.mark.parametrize("text", ["카카오 2주 매수할래", "카카오 2주만 매수 주문서 열어줘"])
async def test_order_wording_does_not_change_reference(text):
    result = await review(text, order_type="REFERENCE")
    assert result.action.type == "request_limit_reference"
    assert result.action.params.symbol == "035720"


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("삼성전자우 2주 매수할래", "삼성전자"),
        ("삼전 말고 삼성중공업 2주 매수할래", "삼성전자"),
        ("카카오 삼성전자 2주 매수 주문서 열어줘", "카카오"),
        ("카카오뱅크 2주 매수할래", "카카오"),
    ],
)
@pytest.mark.parametrize("kind", ["LIMIT", "REFERENCE"])
async def test_wrong_stock_still_rejected(text, name, kind):
    with pytest.raises(ToolException, match="종목 하나"):
        await review(text, name, order_type=kind, limit_price=40000 if kind == "LIMIT" else None)
