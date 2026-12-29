from copy import deepcopy

import pytest

from app.news.article import normalize_news
from app.news.schemas import NewsRequest
from tests.document_samples import CASES, send


@pytest.mark.parametrize("key", ["news_live", "news_initial"])
def test_news_contract(key):
    case = CASES[key]
    result = normalize_news(NewsRequest.model_validate(case["request"]))
    assert result.model_dump(mode="json") == case["response"]
    assert send(case["request"]) == case["response"]


def news(content):
    payload = deepcopy(CASES["news_live"]["request"])
    payload["input"]["content"] = content
    return payload


def test_offsets_and_republication():
    raw = "가상전자\t 12월 30일 <b>−3.2%</b> &amp; 1,250억 원"
    content = (
        f'<div class="ad">😀</div>\r\n<p>  {raw}  </p><p>김민수 기자는 “계약을 체결하지 않았다”고 했다.</p>'
    )
    payload = news(content)
    first = send(payload)
    assert send(payload) == first
    one, two = first["blocks"]
    assert one["text"] == "가상전자 12월 30일 −3.2% & 1,250억 원"
    assert two["text"].startswith("김민수 기자는")
    loc = one["locator"]
    assert content[loc["start"] : loc["end"]] == raw
    payload["raw_ref"].update(source="NAVER", document_id="888")
    payload["input"].update(
        content="<p>광고</p>" + content, publisher="다른신문", url="https://example.org/b"
    )
    second = send(payload)
    assert first["body_hash"] == second["body_hash"]
    assert first["raw_ref"] != second["raw_ref"]
    assert second["blocks"][0]["locator"]["start"] == loc["start"] + len("<p>광고</p>")


@pytest.mark.parametrize(("before", "after"), [("−", "+"), ("체결하지 않았다", "체결했다")])
def test_material_change(before, after):
    sample = CASES["news_live"]
    assert (
        send(news(sample["request"]["input"]["content"].replace(before, after)))["body_hash"]
        != sample["response"]["body_hash"]
    )


def test_empty():
    content = "<script>무시</script><p>광고</p>\n홍길동 기자 abc@example.org\nⓒ 신문\n  "
    assert send(news(content), 422)["code"] == "EMPTY_BODY"


def test_inline_credit_and_wrapped_html():
    content = "<p>[예시일보 홍길동 기자] 기업은\n  +2% 상승했다. ⓒ 예시일보</p>"
    (block,) = send(news(content))["blocks"]
    assert block["text"] == "기업은 +2% 상승했다."
    loc = block["locator"]
    assert content[loc["start"] : loc["end"]] == "기업은\n  +2% 상승했다."


def test_plain_article_without_companies():
    payload = news("12월 30일 광고 매출은 감소하지 않았다.\n김민수 기자는 상황을 설명했다.")
    payload["normalizer_version"] = "norm-1-test"
    result = send(payload)
    assert result["normalizer_version"] == payload["normalizer_version"]
    assert result["company_candidates"] == []
    assert len(result["blocks"]) == 2
