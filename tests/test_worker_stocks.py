import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from threading import Barrier, Lock

import httpx
import pytest

from app.document_worker.events import ProcessingError
from app.document_worker.stocks import Match, StockLookup
from app.news.schemas import Candidate

ROOT = Path(__file__).resolve().parents[1] / "docs/document-pipeline-v1"
CASES = json.loads((ROOT / "stock-lookup.examples.json").read_text(encoding="utf8"))
ROW = CASES["code_exact"]["body"]["data"][0]
CANDIDATE = Candidate(**CASES["code_exact"]["company_candidates"][0])


def client(handler):
    return httpx.Client(base_url="https://backend.invalid", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("key", CASES)
def test_stock_contract(key):
    case = CASES[key]
    calls = []

    def respond(request):
        assert request.method == "GET" and request.url.path == "/api/stocks"
        calls.append(request.url.params["query"])
        return httpx.Response(case["http_status"], json=case["body"])

    candidates = [Candidate(**c) for c in case["company_candidates"]]
    with client(respond) as api:
        lookup = StockLookup(api, 1)
        if case["expected"]["retry"]:
            with pytest.raises(ProcessingError) as failure:
                lookup.match(candidates)
            assert failure.value.retryable
            assert failure.value.code == "TEMPORARY_UNAVAILABLE"
        else:
            assert [asdict(m) for m in lookup.match(candidates)] == case["expected"]["matches"]
    assert calls == ([case["query"]] if candidates else [])


def test_exact_name_at_page_boundary():
    candidate = CANDIDATE.model_copy(update={"name": "Test A", "stock_code": None})
    offsets = []

    def respond(request):
        offsets.append(int(request.url.params["offset"]))
        assert request.url.params["query"] == "Test A"
        partials = [ROW | {"name": "TEST Alpha", "id": i + 1} for i in range(19)]
        first = [*partials, ROW | {"name": "TeSTA"}]
        second = [ROW | {"id": 302, "symbol": "0001A0", "name": "TEST A"}]
        return httpx.Response(200, json={"data": second if offsets[-1] else first})

    with client(respond) as api:
        assert StockLookup(api, 1).match([candidate]) == [Match(0, "AMBIGUOUS")]
    assert offsets == [0, 20]


def test_code_stays_a_string_and_skips_partial_first_result():
    candidate = CANDIDATE.model_copy(update={"stock_code": "0001A0"})
    rows = [ROW | {"name": "가상전자우"}, ROW | {"symbol": "0001A0"}]

    def respond(request):
        assert request.url.params["query"] == "0001A0"
        return httpx.Response(200, json={"data": rows})

    with client(respond) as api:
        assert StockLookup(api, 1).match([candidate]) == [Match(0, "MATCHED", 101, "0001A0", "KOSPI")]


def test_repeating_page_does_not_block_worker():
    # A name identical to the query code also ranks as an exact hit in the backend.
    page = [ROW | {"id": i + 1, "name": "000001", "symbol": f"1{i:05d}"} for i in range(20)]
    with (
        client(lambda _: httpx.Response(200, json={"data": page})) as api,
        pytest.raises(ProcessingError) as failure,
    ):
        StockLookup(api, 1).match([CANDIDATE])
    assert failure.value.code == "INVALID_STOCK_RESPONSE"


def test_preserve_candidate_order_and_uncertain_history():
    def respond(request):
        return httpx.Response(200, json={"data": [ROW]})

    with client(respond) as api:
        lookup = StockLookup(api, 1)
        other = CANDIDATE.model_copy(update={"name": "가상통신", "stock_code": None})
        assert lookup.match([other, CANDIDATE]) == [
            Match(0, "NOT_FOUND"),
            Match(1, "MATCHED", 101, "000001", "KOSPI"),
        ]
        assert lookup.match([CANDIDATE], historical=True) == [Match(0, "AMBIGUOUS")]


@pytest.mark.parametrize(
    "body",
    [{}, {"data": {}}, {"data": [ROW | {"id": True}]}, {"data": [ROW | {"symbol": 1}]}],
)
def test_malformed_response_is_permanent_failure(body):
    with client(lambda _: httpx.Response(200, json=body)) as api, pytest.raises(ProcessingError) as failure:
        StockLookup(api, 1).match([CANDIDATE])
    assert failure.value.code == "INVALID_STOCK_RESPONSE" and not failure.value.retryable


@pytest.mark.parametrize("status", [400, 429, 502, None])
def test_stock_errors(status):
    def respond(request):
        if status is None:
            raise httpx.ReadTimeout("test", request=request)
        return httpx.Response(status, headers={"Retry-After": "12"})

    with client(respond) as api, pytest.raises(ProcessingError) as failure:
        StockLookup(api, 1).match([CANDIDATE])
    error = failure.value
    assert error.retryable == (status != 400)
    if status in (429, 502):
        assert error.retry_after == 12
    if status == 429:
        assert error.code == "RATE_LIMITED"


def test_concurrent_documents_share_one_api_budget():
    active = peak = 0
    lock = Lock()
    pair = Barrier(2, timeout=5)

    def respond(request):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        pair.wait()
        with lock:
            active -= 1
        return httpx.Response(200, json={"data": []})

    with client(respond) as api, ThreadPoolExecutor(max_workers=6) as pool:
        lookup = StockLookup(api, 2)
        results = list(pool.map(lookup.match, [[CANDIDATE]] * 6))
    assert results == [[Match(0, "NOT_FOUND")]] * 6 and peak == 2
