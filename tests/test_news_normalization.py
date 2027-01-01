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


def assert_paragraphs(content, expected):
    blocks = check_response(news(content))["blocks"]
    cursor = 0
    for block, (text, raw) in zip(blocks, expected, strict=True):
        start = content.index(raw, cursor)
        cursor = start + len(raw)
        assert block["text"] == text
        assert block["locator"] == {"start": start, "end": cursor}


@pytest.mark.parametrize(
    "line",
    [
        "올해는 PER<PBR 종목이 늘었다.",
        "<A군 / 수능 수험생＞ “안경을 …",
        "<B 부품업체 사장> “다 열면 안 된다.”",
        "영화 <!여성 예술 혁명: 감춰진 역사>, <에이다>도 상영한다.",
        "영화 <Source Code>가 재개봉한다.",
        "저서 <Option B>에서 밝혔다.",
        "드라마 <Small Town>이 방영된다.",
        "앨범 <Body Talk>를 냈다.",
        "신간 <Head First Java>가 나왔다.",
        "전시 <Script Writing>이 열린다.",
        "화보 <Style Now>를 공개했다.",
        "미국 저작권청(U.S. Copyright Office)은 AI 생성물의 등록을 거부했다.",
        "Digital Millennium Copyright Act 개정안이 발의됐다.",
        "정부는 뉴스의 무단 전재 금지 조항을 신설했다.",
        "협회는 기사 무단 전재 및 재배포 금지 원칙을 확인했다.",
        "로고에 © 표시를 넣지 않았다고 밝혔다.",
        "로고에 © 마크를 넣지 않았다고 밝혔다.",
        "회사는 GoodNews paper © 상표를 출원했다.",
        "The business failed due to copyright issues, causing losses to the company.",
        "Ideas, copyright, and technology have been infringed.",
        "[화면출처 Example Copyright Settlement Website]",
        "지표는 </PBR 기준이다.",
        "알림 <![속보] 가상전자",
        "표시 <!-- 가상전자",
        "질문 <?가상전자",
        *(f"신곡 <{name}>을 발표했다." for name in ("Style", "Head", "Script", "Source", "Small", "Body")),
    ],
)
def test_literal_news_line(line):
    following = "가상전자는 계약을 체결했다."
    assert_paragraphs(f"{line}\n{following}", [(line, line), (following, following)])


def test_mixed_title_and_markup():
    title = "책 <A new hope>를 냈다."
    other = "펴낸 <sky와>에도 …"
    assert_paragraphs(
        f'<p>{title}</p><a href="/x">링크</a>\n{other}</sky와>',
        [(title, title), ("링크", "링크"), (other, other)],
    )


def test_collected_html():
    content = (
        "<P>하나<BR>둘<br />셋<br>넷</P><p><b>다섯</b><hr /><hr ><i>여섯</i></p>"
        '<li>일곱</li><tbody><tr><td style="padding: 0 10px 5px 2px;" align="center">여덟</td></tr></tbody>'
        '<h2>아홉</h2><h3 data-path-to-node="8">열</h3><h1 dir="ltr" class="">열하나</h1>'
        '<section dmcf-sid="u5nOQnEoD6"><strong style="color:inherit">열둘</strong></section>'
        "<input type=“hidden” name=“title” value=“제목 글자”><img class=“” src=“https://…”>"
        '<div class="ad">제외</div><span id="banner">제외</span>'
    )
    for tag in "script style head aside iframe noscript template".split():
        content += f"<{tag}>제외</{tag}>"
    expected = [(s, s) for s in "하나 둘 셋 넷".split()]
    expected.append(("다섯여섯", "다섯</b><hr /><hr ><i>여섯"))
    expected.extend((s, s) for s in "일곱 여덟 아홉 열 열하나 열둘 끝".split())
    assert_paragraphs(content + "끝", expected)


@pytest.mark.parametrize("separator", [" ", "\n"])
@pytest.mark.parametrize(
    ("footer", "inline", "standalone"),
    [
        ("<저작권자(c) 연합뉴스, 무단 전재-재배포, AI 학습 및 활용 금지>", "", ""),
        ("<Copyright ⓒ 한국일보. All rights reserved. 무단 전재 및 재배포 금지>", "", ""),
        (
            "☞공감언론 뉴시스 [email protected] <저작권자ⓒ 공감언론 뉴시스통신사. 무단전재-재배포 금지.>",
            "☞공감언론 뉴시스 [email protected]",
            "",
        ),
        (
            "제보는 카카오톡 okjebo <저작권자(c) 연합뉴스, 무단 전재-재배포, AI 학습 및 활용 금지"
            "> 2026년12월29일 02시43분 송고",
            "제보는 카카오톡 okjebo",
            "",
        ),
        ("Copyright © NEWSIS.COM, 무단 전재 및 재배포 금지", "", ""),
        ("© 한경매거진&북, 무단전재 및 재배포 금지", "", ""),
        ("- ⓒ마이데일리(www.mydaily.co.kr).", "-", "-"),
        ("Copyright ⓒ 서울신문 All rights reserved. 무단 전재-재배포, AI 학습 및 활용 금지", "", ""),
        ("[저작권자(c) YTN 무단전재, 재배포 및 AI 데이터 활용 금지]", "", ""),
        ("Copyright ⓒ 세계일보. 무단 전재 및 재배포 금지", "", ""),
        (
            "GoodNews paper ⓒ 국민일보(www.kmib.co.kr), 무단전재, 수집, 재배포 및 AI학습 이용 금지",
            "GoodNews paper",
            "GoodNews paper",
        ),
        ("Copyright Ⓒ SBS. All rights reserved. 무단 전재, 재배포 및 AI학습 이용 금지", "", ""),
        ("<저작권자 ⓒ ‘존중받는 개인, 부강한 대한민국’ 시대신문, 무단전재 및 재배포 금지>", "", ""),
        ("저작권자(c) 오마이뉴스(시민기자), 무단 전재 및 재배포 금지", "", ""),
        ("오늘의 운세 © 무단전재 및 재배포 금지", "오늘의 운세", "오늘의 운세"),
    ],
)
def test_collected_copyright(footer, inline, standalone, separator):
    body = "가상전자는 계약을 체결했다."
    expected = [body]
    if separator == " " and inline:
        expected = [f"{body} {inline}"]
    elif separator == "\n" and standalone:
        expected.append(standalone)
    assert_paragraphs(body + separator + footer, [(line, line) for line in expected])


@pytest.mark.parametrize("body", ["로고에 © 마크를 넣었다.", "Copyright Act 개정안이 발의됐다."])
def test_copyright_in_sentence_before_notice(body):
    assert_paragraphs(body + " Copyright © 예시신문 무단전재 금지", [(body, body)])


def test_mydaily_trailing_notice():
    content = (
        '" 홍길동 기자 writer@example.org\n- ⓒ마이데일리(www.mydaily.co.kr).\n'
        + " " * 40
        + "무단전재&재배포 금지 -"
    )
    assert_paragraphs(content, [('"', '"'), ("-", "-")])


@pytest.mark.parametrize(
    "notice",
    [
        "Copyright 조선일보. All rights reserved.",
        "무단전재 및 재배포 금지)",
        "<저작권자 © 예시신문>",
        "[저작권자 ⓒ 예시신문]",
    ],
)
@pytest.mark.parametrize("separator", [" ", "\n"])
def test_notice_ending(notice, separator):
    body = "본문이다."
    assert_paragraphs(body + separator + notice, [(body, body)])


@pytest.mark.parametrize(
    ("markup", "text"),
    [
        (
            '<h2 style="box-sizing:border-box; margin:0px; font:700 22px / 1.28 Archivo, '
            '"Helvetica Neue", Helvetica, Arial, sans-serif; text-wrap:pretty; color:#000000; '
            'text-decoration-color:initial"> </h2>업계 관계자는 …',
            "업계 관계자는 …",
        ),
        ('<iframe src="https://example.org/v" frameborder="0" allowfullscreen></iframe>', ""),
        ('<div itemprop="articleBody" itemscope>본문이다.</div>', "본문이다."),
        ('<video controls autoplay muted><source src="a.mp4"></video>', ""),
        ('<a href="x"title="y">링크</a>', "링크"),
        ("<table border=1 nowrap><tr><td nowrap>셀</td></tr></table>", "셀"),
        ('<script type="module" nomodule>var a = "코드";</script>', ""),
        ("<!-- 제외 --><p>내용</p>", "내용"),
        ("<P><BR><br /><hr><li>항목", "항목"),
    ],
)
def test_html_in_plain_news(markup, text):
    body = "앞 문단"
    expected = [(body, body)]
    if text:
        expected.append((text, text))
    assert_paragraphs(body + "\n" + markup, expected)


@pytest.mark.parametrize(
    ("content", "text", "raw"),
    [
        # db91588 leaves the closing curly quote and bracket after the nested caption.
        (
            "<input type=“hidden” name=“caption” value=“회장이 현장 방문을 마친 뒤 답하고 있다. <연합뉴스>”>",
            "”>",
            "”>",
        ),
        ('<p><a href="x" title="<속보> 기사">링크</a> 본문이다.</p>', "링크 본문이다.", "링크</a> 본문이다."),
        (
            '본문이다.<img alt="<사진>" src="a.jpg"> 이어진다.',
            "본문이다. 이어진다.",
            '본문이다.<img alt="<사진>" src="a.jpg"> 이어진다.',
        ),
        ("긴단어<wbr>이어짐이다.", "긴단어이어짐이다.", "긴단어<wbr>이어짐이다."),
        ("본문이다.<img> 끝.", "본문이다. 끝.", "본문이다.<img> 끝."),
    ],
)
def test_html_attribute_and_void_offsets(content, text, raw):
    assert_paragraphs(content, [(text, raw)])


@pytest.mark.parametrize(
    ("caption", "credit"),
    [
        ("", "© dongA.com All rights reserved."),
        ("… 협연하고 있다.", "©반 클라이번 재단"),
        ("필라델피아 오케스트라의 2024년 공연 모습.", "©Jeff Fusco"),
        ("월하 역으로 출연 중이다.", "©CJ ENM"),
        ("", "©CJ ENM"),
        (
            "파블로 피카소의 ‘독서’(1932)",
            "©2026 Succession Pablo Picasso - SACK (Korea) <프랑스 국립피카소미술관>",
        ),
        ("", "© Victoria and Albert Museum, London <국립중앙박물관>"),
        ("화면제공 : … 2026 Planet Labs PBC, Pléiades Neo", "© Airbus DS 2026"),
        ("Today's Horoscope", "© Unauthorized reproduction or distribution prohibited."),
        ("[Photo]", "©Getty Images (Unauthorized reproduction and redistribution prohibited)"),
        ("▲'현대 커미션: 타렉 아투이: Hold' 전시 전경. (출처= Photo", "© Tate (Ben Fisher))"),
        ("본문이다.", "© 2026 AFP"),
        ("Body text.", "© Yonhap News Agency"),
        ("Body text.", "Copyright The Korea Herald"),
    ],
)
def test_photo_and_publisher_credits(caption, credit):
    body = "앞 문단이다."
    line = f"{caption} {credit}" if caption else credit
    expected = [(body, body)]
    if caption:
        expected.append((caption, caption))
    assert_paragraphs(body + "\n" + line, expected)


def test_unfinished_declaration_before_html():
    line = "알림 <![속보] 가상전자"
    assert_paragraphs(f"{line}\n<p>다음 문단</p>", [(line, line), ("다음 문단", "다음 문단")])


@pytest.mark.parametrize(
    "line",
    [
        "PER<PBR 종목의 ROE=12%였다.",
        "수익률 A<B 조건에서 성장률=4.7%다.",
    ],
)
def test_unfinished_comparison_before_notice(line):
    following = "가상전자는 계약을 체결했다."
    content = f"{line}\n{following}\n<저작권자(c) 예시일보, 무단 전재 금지>"
    assert_paragraphs(content, [(line, line), (following, following)])


@pytest.mark.parametrize(
    "line",
    [
        "The deal collapsed over copyright disputes.",
        "He sued for copyright infringement in 2024.",
        "They discussed copyright and AI at the forum.",
        "Experts said Copyright law must change.",
        "정부는 뉴스의 무단 전재 금지 조항을 2027.1.1부터 시행한다.",
        "미국 Copyright Act 개정안은 2.5% 수수료를 규정한다.",
        "로고에 © 표시를 넣은 제품이 3.5% 늘었다.",
        "로고에 © 표시를 넣었어요.",
        "신간 <Head First Java 2판>이 나왔다.",
        "영화 <Body & Soul>을 상영한다.",
        "영화 <Source Code: 비밀>을 상영한다.",
        "전시 <Style 2028: 빛과 색>이 열린다.",
    ],
)
def test_sentence_and_title_variants(line):
    following = "가상전자는 계약을 체결했다."
    assert_paragraphs(f"{line}\n{following}", [(line, line), (following, following)])


@pytest.mark.parametrize(
    "notice",
    [
        "© 무단 전재 및 재배포를 금지합니다.",
        "Copyright by Example News.",
        "Copyright by international news service.",
    ],
)
@pytest.mark.parametrize("separator", [" ", "\n"])
def test_complete_rights_notice(notice, separator):
    body = "본문이다."
    assert_paragraphs(body + separator + notice, [(body, body)])


def test_multiline_markup_with_nested_brackets():
    content = '<p><a href="x"\n title="<속보> 기사">링크</a> 본문이다.</p>'
    assert_paragraphs(content, [("링크 본문이다.", "링크</a> 본문이다.")])
