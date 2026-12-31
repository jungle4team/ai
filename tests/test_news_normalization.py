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


@pytest.mark.parametrize(
    "footer",
    [
        "대구=김민수 기자 news@example.org\n관련기사\n다른전자, 80억원 계약",
        "홍길동 예시닷컴 기자 writer@example.org",
        "/홍길동 기자([email protected])",
        "◎예시언론 예시신문 [email protected] <저작권자ⓒ 예시신문. 무단 전재 금지>",
        "홍길동 기자 writer@example.org\n관련뉴스",
        "제보는 카카오톡 okjebo <저작권자(c) 예시신문, 무단 전재-재배포 금지> 12시 송고",
        "[email\u00a0protected]\n(끝)\n<저작권자(c) 예시일보, 무단 전재-재배포 금지>",
        "(끝)\n<저작권자(c) 예시일보, 무단 전재-재배포 금지>\n관련뉴스",
        "YTN 홍길동 (news@example.org)\n※ '당신의 제보가 뉴스가 됩니다'\n"
        "[카카오톡] YTN 검색해 채널 추가\n[전화] 02-000-0000\n[메일] test@example.org\n"
        "[저작권자(c) 예시방송 무단전재, 재배포 및 AI 데이터 활용 금지]\nAD",
    ],
)
def test_footer_does_not_change_article_or_add_candidates(footer):
    body = "가상전자 광고비는 −3.2% 줄었다.\n계약을 체결하지 않았다."
    assert send(news(body + "\n" + footer)) == send(news(body))


def test_preserve_body_around_footer_words():
    body = [
        "김민수 기자는 관련기사 내용을 인용했다.",
        "관련기사",
        "저작권자가 제보한 광고 매출은 1,250억 원이다.",
        "회사는 무단 전재를 금지한다고 밝혔다.",
        "피해 제보는 카카오톡으로 받지 않는다.",
    ]
    content = "\n".join(body) + " <저작권자(c) 예시신문, 무단 전재 금지>"
    blocks = send(news(content))["blocks"]
    assert [block["text"] for block in blocks] == body
    for block in blocks:
        loc = block["locator"]
        assert content[loc["start"] : loc["end"]] == block["text"]


def test_related_list_between_paragraphs():
    start = "원자재 가격이 올랐다."
    end = "가상전자는 판매가를 3.2% 올리지 않았다."
    related = "관련기사\n- 다른전자, 매출 2억 원2026.10.24\n- 예시건설 수주2026.09.05"
    content = f"{start}\n{related}\n{end}"
    result = send(news(content))
    assert [block["text"] for block in result["blocks"]] == [start, end]
    assert result["blocks"][1]["locator"] == {"start": content.index(end), "end": len(content)}
    assert [(c["name"], c["block_index"]) for c in result["company_candidates"]] == [("가상전자", 1)]
    assert result["body_hash"] == send(news(f"{start}\n{end}"))["body_hash"]


def test_garbled_publisher_is_not_a_foreign_language_story():
    payload = news("The company did not sign the contract.")
    assert send(payload)["blocks"][0]["text"] == payload["input"]["content"]
    publisher = payload["input"]["publisher"]
    payload["input"]["content"] = f"[{publisher}] 가상전자 실적 발표".encode().decode("mac_latin2")
    assert send(payload, 422)["code"] == "UNSUPPORTED_FORMAT"
