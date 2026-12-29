import pytest

from app.news.common import body_hash, clean
from app.news.schemas import DartRequest, DartResponse, NewsRequest, NewsResponse
from tests.document_samples import CASES


@pytest.mark.parametrize(
    ("key", "request_type", "response_type"),
    [
        ("news_live", NewsRequest, NewsResponse),
        ("news_initial", NewsRequest, NewsResponse),
        ("dart_original", DartRequest, DartResponse),
        ("dart_correction", DartRequest, DartResponse),
    ],
)
def test_contract_round_trip(key, request_type, response_type):
    case = CASES[key]
    document = request_type.model_validate(case["request"])
    result = response_type.model_validate(case["response"])
    assert document.model_dump(mode="json") == case["request"]
    assert result.model_dump(mode="json") == case["response"]
    assert body_hash(result.blocks) == result.body_hash


def test_preserve_content_until_parsed():
    raw = "  가상전자\r\n\t−3.2%  "
    case = CASES["news_live"]["request"]
    document = NewsRequest.model_validate(case | {"input": case["input"] | {"content": raw}})
    assert document.input.content == raw
    assert clean(document.input.content) == "가상전자 −3.2%"
