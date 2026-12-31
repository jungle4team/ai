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


def news(content, *, publisher=None):
    payload = deepcopy(CASES["news_live"]["request"])
    payload["input"]["content"] = content
    if publisher is not None:
        payload["input"]["publisher"] = publisher
    return payload


def check_response(payload):
    result = normalize_news(NewsRequest.model_validate(payload)).model_dump(mode="json")
    assert send(payload) == result
    return result


def test_literal_titles_and_html_in_the_same_article():
    title = "신간 <ABC, 기업의 미래>는 다음 주에 나온다."
    raw = "😀 <BTS> &amp; <b>가상전자</b> 영업이익 < 100억원, 매출 > 1조원"
    content = f"{title}\r\n<p>{raw}</p><div class='ad'><ABC> 다른은행</div>"
    result = check_response(news(content))
    first, second = result["blocks"]
    assert first["text"] == title
    assert second["text"] == "😀 <BTS> & 가상전자 영업이익 < 100억원, 매출 > 1조원"
    for block, original in [(first, title), (second, raw)]:
        loc = block["locator"]
        assert content[loc["start"] : loc["end"]] == original
    assert [(c["name"], c["block_index"]) for c in result["company_candidates"]] == [("가상전자", 1)]
    escaped = content.replace("<ABC, 기업의 미래>", "&lt;ABC, 기업의 미래&gt;")
    assert result["body_hash"] == send(news(escaped))["body_hash"]
    assert result["body_hash"] != send(news(content.replace("ABC", "XYZ")))["body_hash"]


def test_title_or_ratio_sharing_an_html_tag_name():
    raw = '신간 <A New Hope>와 <a href="/news">지표</a> <P/E>, <P/B>를 소개한다.'
    content = f"<p>{raw}</p><p>둘째 문단<br/>마지막 문장</p>"
    result = check_response(news(content))
    first, second, third = result["blocks"]
    assert first["text"] == "신간 <A New Hope>와 지표 <P/E>, <P/B>를 소개한다."
    assert first["locator"] == {"start": 3, "end": 3 + len(raw)}
    assert [second["text"], third["text"]] == ["둘째 문단", "마지막 문장"]


@pytest.mark.parametrize("separator", ["\n", " "], ids=["standalone", "inline"])
def test_angle_bracket_copyright_is_not_a_title(separator):
    body = "신간 <Copyright Wars>가 출간됐다."
    footer = "<Copyright ⓒ 예시일보. All rights reserved. 무단 전재 및 재배포 금지>"
    result = check_response(news(body + separator + footer))
    (block,) = result["blocks"]
    assert block["text"] == body
    assert block["locator"] == {"start": 0, "end": len(body)}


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


KBS_TIP = (
    "■ 제보하기\n▷ 카카오톡 : 'KBS제보' 검색, 채널 추가\n"
    "▷ 전화 : 02-000-0000, 1111\n▷ 이메일 : news@example.org"
)
TF_TIP = (
    "- 발로 뛰는 <더팩트>는 24시간 여러분의 제보를 기다립니다.\n"
    "· 카카오톡: '더팩트제보' 검색\n· 이메일: news@example.org\n"
    "· 뉴스 홈페이지: https://example.org/news\n"
    "· 네이버 메인 더팩트 구독하고 [특종보자→]\n· 그곳이 알고싶냐? [영상보기→]"
)
YONHAP_TIP = (
    "연합뉴스TV 기사문의 및 제보 : 카톡/라인 jebo23\n당신이 담은 순간이 뉴스입니다!\n"
    "- 좋아요 0\n- 응원해요 7\n- 후속 원해요 2,000\nADVERTISEMENT"
)
ENGLISH_LINK = "영문기사 보기 (View English Article)"
TRANSLATION = "※ This article has been translated by AI. Share your feedback here."


@pytest.mark.parametrize(
    ("publisher", "footer"),
    [
        ("뉴스웨이", "저작권자\n댓글"),
        ("뉴스웨이", "관련기사\n저작권자\n댓글"),
        ("노컷뉴스", ENGLISH_LINK),
        ("조선비즈", TRANSLATION),
        ("스포츠서울", "기사추천\n0"),
        ("디지털타임스", "세종=홍길동 기자(news@example.org)"),
        ("더팩트", TF_TIP),
        ("더팩트", "[연예부 | news@example.org]\n" + TF_TIP),
        ("연합뉴스TV", YONHAP_TIP),
    ],
    ids=["copyright", "related", "english", "translation", "votes", "city", "tips", "desk", "tv"],
)
def test_publisher_footer_only_at_article_end(publisher, footer):
    body = "광고 매출은 −3.2% 줄었다.\n가상전자는 1,250억 원 계약을 체결하지 않았다."
    result = check_response(news(f"{body}\n{footer}", publisher=publisher))
    assert result == send(news(body, publisher=publisher))
    quoted = f"{body}\n{footer}\n기자는 이 안내의 변경을 보도했다."
    assert [b["text"] for b in send(news(quoted, publisher=publisher))["blocks"]] == quoted.splitlines()
    other = send(news(f"{body}\n{footer}", publisher="다른신문"))
    assert other["blocks"][-1]["text"] == footer.splitlines()[-1]


def test_sports_contact_before_votes_keeps_source_range():
    body = "😀 가상증권이 실적을 발표했다."
    content = f"{body}   writer@sportsseoul.com\n기사추천\n1,234"
    result = check_response(news(content, publisher="스포츠서울"))
    assert result == send(news(body, publisher="스포츠서울"))
    assert result["blocks"][0]["locator"] == {"start": 0, "end": len(body)}


def test_photo_contact_between_paragraphs_keeps_date_and_following_evidence():
    caption = "회의장에서 발언하고 있다. 2026.12.29 [사진기자단]"
    last = "가상은행은 제보를 받고도 금리를 올리지 않았다."
    content = f"{caption} news@yna.co.kr\n{last}\n{YONHAP_TIP}"
    result = check_response(news(content, publisher="연합뉴스TV"))
    first, second = result["blocks"]
    assert first["text"] == caption
    assert first["locator"] == {"start": 0, "end": len(caption)}
    assert second["text"] == last
    assert second["locator"] == {"start": content.index(last), "end": content.index(last) + len(last)}
    assert result["company_candidates"][0]["block_index"] == 1
    assert result["body_hash"] == send(news(f"{caption}\n{last}"))["body_hash"]


def test_unrelated_contacts_and_partial_controls_are_not_footers():
    cases = {
        "뉴스웨이": "저작권자와 협의를 마쳤다.\n댓글",
        "연합뉴스TV": "문의처는 news@yna.co.kr\n- 좋아요 0\nADVERTISEMENT",
        "더팩트": "제보는 받지 않는다.\n· 이메일: press@example.org",
        "스포츠서울": "문의할 곳은 여기다. help@sportsseoul.com\n접수를 시작했다.\n기사추천\n매출 10% 증가",
    }
    for publisher, content in cases.items():
        result = send(news(content, publisher=publisher))
        assert [b["text"] for b in result["blocks"]] == content.splitlines()


def test_only_publisher_controls_do_not_make_an_article():
    assert send(news(TF_TIP, publisher="더팩트"), 422)["code"] == "EMPTY_BODY"


def test_newsway_copyright_with_symbol_and_comments():
    body = "저작권자는 댓글에 대한 입장을 밝혔다."
    content = f"{body}\n관련기사\n저작권자 ⓒ 예시신문. 무단 전재 금지\n댓글"
    assert check_response(news(content, publisher="뉴스웨이")) == send(news(body, publisher="뉴스웨이"))


@pytest.mark.parametrize(
    "reactions",
    [
        "",
        "\n▷ 유튜브, 네이버, 다음에서도 KBS뉴스를 구독해주세요!\n"
        "이 기사가 좋으셨다면\n- 좋아요 7\n- 응원해요 0\n- 후속 원해요 1,234",
    ],
    ids=["contacts", "contacts-and-reactions"],
)
def test_kbs_tip_and_reactions_only_at_end(reactions):
    body = "가상전자는 제보를 받고도 계약을 체결하지 않았다.\n매출은 −3.2% 줄었다."
    content = f"기사 본문 영역\n{body}\n{KBS_TIP}{reactions}"
    result = check_response(news(content, publisher="KBS"))
    expected = send(news(body))
    assert result["body_hash"] == expected["body_hash"]
    assert result["company_candidates"] == expected["company_candidates"]
    assert [block["text"] for block in result["blocks"]] == body.splitlines()
    for block in result["blocks"]:
        loc = block["locator"]
        assert content[loc["start"] : loc["end"]] == block["text"]


def test_kbs_tip_mention_is_not_a_cutoff():
    content = f"제보 방법을 보도했다.\n{KBS_TIP}\n피해액은 1,250억 원이다."
    payload = news(content, publisher="KBS")
    assert [block["text"] for block in send(payload)["blocks"]] == content.splitlines()


def test_kbs_tip_requires_publisher_and_heading():
    content = f"제보 절차를 설명했다.\n{KBS_TIP}"
    assert [block["text"] for block in send(news(content))["blocks"]] == content.splitlines()
    payload = news(content.replace("■ 제보하기\n", ""), publisher="KBS")
    assert [block["text"] for block in send(payload)["blocks"]] == payload["input"]["content"].splitlines()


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
