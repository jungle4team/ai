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


async def test_quote_uses_resolved_symbol_and_krx(market_backend):
    stock = await stocks.resolve_stock("카카오")
    assert await stocks.current_price(stock) == 50_000
    assert market_backend[-1].url.path == "/api/stocks/035720/quotes"
    assert market_backend[-1].url.params["venue"] == "KRX"


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol": "005930"},
        {"venue": "NXT"},
        {"price": None},
        {"price": True},
        {"price": "50000"},
        {"price": 0},
        {"price": -1},
        {"price": 1.5},
    ],
)
async def test_unusable_quote_requires_user_price(monkeypatch, changes):
    stock = await stocks.resolve_stock("카카오")
    data = {"symbol": stock.symbol, "venue": "KRX", "price": 50000}
    monkeypatch.setattr(stocks, "market_data", AsyncMock(return_value=data | changes))
    with pytest.raises(ToolException, match="주당 지정가"):
        await stocks.current_price(stock)


@pytest.mark.parametrize(
    ("text", "changes"),
    [
        ("카카오 2주 시장가 매수", {}),
        ("카카오 2주 주당 0원 매수", {}),
        ("카카오 2주 -7만원 매수", {}),
        ("카카오 2주 지정가 매수", {"order_type": "LIMIT"}),
        ("카카오 2주 매수", {"side": None}),
        ("카카오 사줘", {"quantity": None}),
        ("카카오뱅크 2주 매수", {}),
        ("카카오 하닉 2주 매수", {}),
    ],
)
async def test_unclear_conditions_never_fetch_quote(market_backend, text, changes):
    with pytest.raises(ToolException):
        await review(text, **({"order_type": None} | changes))
    assert [r.url.path for r in market_backend] == ["/api/stocks"]


async def test_explicit_price_and_market_are_preserved(market_backend):
    limit = await review("카카오 2주 4만원에 사줘", order_type="LIMIT", limit_price=40000)
    market = await review("카카오 2주 시장가 매수")
    assert limit.action.params.limit_price == 40000
    assert market.action.params.order_type == "MARKET"
    assert market.action.params.limit_price is None
    assert [r.url.path for r in market_backend] == ["/api/stocks"] * 2


async def test_quote_timeout_asks_for_price_without_review(monkeypatch):
    fetch = AsyncMock(side_effect=[[{"name": "카카오", "symbol": "035720"}], httpx.ReadTimeout("private")])
    monkeypatch.setattr(stocks, "market_data", fetch)
    with pytest.raises(ToolException, match="주당 지정가"):
        await review("카카오 2주 사줘", order_type=None)
    assert fetch.await_count == 2
