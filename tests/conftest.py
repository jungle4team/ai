from functools import partial

import httpx
import pytest

from app.tools import stocks


@pytest.fixture(autouse=True)
def market_backend(monkeypatch):
    catalog = {
        "005930": "삼성전자",
        "005935": "삼성전자우",
        "000660": "SK하이닉스",
        "010140": "삼성중공업",
        "035720": "카카오",
        "323410": "카카오뱅크",
    }
    requests = []

    def respond(request):
        requests.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("/quotes"):
            assert request.url.params["venue"] == "KRX"
            symbol = request.url.path.split("/")[-2]
            assert symbol in catalog
            return httpx.Response(200, json={"data": {"symbol": symbol, "venue": "KRX", "price": 50000}})
        assert request.url.path == "/api/stocks"
        query = request.url.params["query"]
        rows = [
            {"symbol": code, "name": name}
            for code, name in catalog.items()
            if query in code or query in name
        ]
        return httpx.Response(200, json={"data": rows})

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(respond))
    monkeypatch.setattr(stocks, "AsyncClient", client)
    return requests
