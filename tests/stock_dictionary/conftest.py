"""종목 사전 테스트의 백엔드 대역. 실제 API 코드는 돌지 않는다."""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.stock_dictionary import DictionaryStore
from app.stock_dictionary.build import Policy
from app.stock_dictionary.refresh import refresh

SYNTHETIC = json.loads(Path(__file__).with_name("synthetic.json").read_text(encoding="utf-8"))
SMALL = Policy(min_per_market=1)


def stock(stock_id: int, symbol: str, name: str, market: str = "KOSPI", stock_type: str = "COMMON") -> dict:
    return {"id": stock_id, "symbol": symbol, "name": name, "market": market, "stockType": stock_type}


def alias(name: str, stock_id: int, **changes) -> dict:
    return {
        "alias": name,
        "stock_id": stock_id,
        "kind": "ALIAS",
        "valid_from": "2026-01-01",
        "valid_until": None,
        "source": "synthetic-review",
        "reviewed": True,
        **changes,
    }


class FakeBackend:
    """백엔드처럼 시장으로 거르고 코드 순으로 정렬해 offset·limit을 적용한다."""

    def __init__(self):
        pages = SYNTHETIC["market_pages"]
        self.stocks = [dict(row) for page in pages for row in page["response"]["data"]]
        self.requests: list[tuple[str, int]] = []
        self.override = None  # (market, offset) → httpx.Response 또는 None

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/stocks"
        # 빈 query를 보내면 실제 백엔드는 400이다.
        assert set(request.url.params) == {"market", "limit", "offset"}
        market = request.url.params["market"]
        limit, offset = int(request.url.params["limit"]), int(request.url.params["offset"])
        self.requests.append((market, offset))
        if self.override and (response := self.override(market, offset)) is not None:
            return response
        rows = sorted((s for s in self.stocks if s["market"] == market), key=lambda s: s["symbol"])
        return httpx.Response(200, json={"data": rows[offset : offset + limit]})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler), base_url="http://backend.test")


class Harness:
    def __init__(self, root: Path):
        self.backend = FakeBackend()
        self.store = DictionaryStore(root / "store")
        self.alias_path = root / "aliases.json"
        self.aliases = [dict(entry) for entry in SYNTHETIC["reviewed_aliases"]]
        self.waits: list[float] = []

    def refresh(self, at: str = "2026-12-30T00:00:00Z", policy: Policy = SMALL):
        self.alias_path.write_text(json.dumps({"reviewed_aliases": self.aliases}), encoding="utf-8")
        with self.backend.client() as client:
            return refresh(
                self.store,
                client,
                self.alias_path,
                observed_at=datetime.fromisoformat(at).astimezone(UTC),
                policy=policy,
                sleep=self.waits.append,
            )


@pytest.fixture
def harness(tmp_path) -> Harness:
    return Harness(tmp_path)
