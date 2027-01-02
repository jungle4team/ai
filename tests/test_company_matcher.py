"""#49 뉴스 기업 후보 탐색. company_matcher_cases.json은 ID·시장·사건을 임의로 정한 합성 자료다."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.news.aho_corasick import Automaton
from app.news.article import normalize_news
from app.news.common import NormalizationError
from app.news.company_matcher import MATCH_RULE, CompanyMatcher, MatcherCache
from app.news.schemas import NewsRequest
from app.stock_dictionary import DictionaryError, DictionaryStore, NotReady
from app.stock_dictionary.build import Policy
from app.stock_dictionary.refresh import refresh
from tests.document_samples import CASES as CONTRACT_CASES

FIXTURE = json.loads(Path(__file__).with_name("company_matcher_cases.json").read_text(encoding="utf-8"))
CASES = {case["case"]: case for case in FIXTURE["cases"]}


def stock(stock_id: int, name: str, market: str = "KOSPI") -> dict:
    return {
        "id": stock_id,
        "symbol": f"{stock_id:06d}",
        "name": name,
        "market": market,
        "stockType": "COMMON",
    }


def alias(name: str, stock_id: int) -> dict:
    return {
        "alias": name,
        "stock_id": stock_id,
        "kind": "ALIAS",
        "valid_from": "2026-01-01",
        "valid_until": None,
        "source": "synthetic-review",
        "reviewed": True,
    }


def publish(root: Path, names=None, aliases=None, at: str = FIXTURE["observed_at"]) -> str:
    """names를 생략하면 합성 자료 그대로, 주면 그 종목만 담은 사전을 공개한다."""
    if names is None:
        rows = [row for page in FIXTURE["market_pages"] for row in page["response"]["data"]]
        aliases = FIXTURE["reviewed_aliases"] if aliases is None else aliases
    else:
        rows = [stock(number, name) for number, name in enumerate(names, start=1)]
        rows.append(stock(999, "더미코스닥", "KOSDAQ"))

    def handler(request: httpx.Request) -> httpx.Response:
        market, offset = request.url.params["market"], int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        found = [row for row in rows if row["market"] == market]
        return httpx.Response(200, json={"data": found[offset : offset + limit]})

    alias_path = root / "aliases.json"
    alias_path.write_text(json.dumps({"reviewed_aliases": aliases or []}), encoding="utf-8")
    with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://backend.test") as client:
        return refresh(
            DictionaryStore(root / "store"),
            client,
            alias_path,
            observed_at=datetime.fromisoformat(at).astimezone(UTC),
            policy=Policy(min_per_market=1),
            sleep=lambda _: None,
        ).dictionary_version


def news(case: dict) -> NewsRequest:
    request = deepcopy(CONTRACT_CASES["news_live"]["request"])
    request["input"] = case["raw_input"]
    return NewsRequest.model_validate(request)


def article(content: str) -> NewsRequest:
    raw = {**CASES["기업 없음"]["raw_input"], "content": content}
    return news({"raw_input": raw})


def match_news(request: NewsRequest, matchers: MatcherCache):
    """워커와 같은 순서: 사전 버전을 고정하고, 정제한 문단에서 찾는다."""
    matcher = matchers.open()
    result = normalize_news(request)
    return result, matcher.match(result.blocks, published_at=request.input.published_at)


def found(mention) -> dict:
    return {
        "block_index": mention.block_index,
        "surface": mention.surface,
        "start": mention.start,
        "end": mention.end,
        "outcome": mention.lookup.outcome,
        "stock_ids": [s.stock_id for s in mention.lookup.candidates],
        "unverified_ids": [s.stock_id for s in mention.lookup.unverified],
    }


def surfaces(matcher: CompanyMatcher, text: str) -> list[str]:
    return [text[start:end] for start, end in matcher.spans(text)]


@pytest.fixture
def matchers(tmp_path) -> MatcherCache:
    assert publish(tmp_path) == FIXTURE["dictionary_version"]
    return MatcherCache(DictionaryStore(tmp_path / "store"))


def matcher_for(tmp_path, names, aliases=None) -> CompanyMatcher:
    publish(tmp_path, names, aliases)
    return MatcherCache(DictionaryStore(tmp_path / "store")).open()


# 합성 사례 ---------------------------------------------------------------


@pytest.mark.parametrize("name", CASES)
def test_synthetic_case(matchers, name):
    case = CASES[name]
    result, matches = match_news(news(case), matchers)

    # 탐색은 정제 결과를 바꾸지 않는다.
    assert [b.model_dump() for b in result.blocks] == case["expected_blocks"]
    assert result.body_hash == case["body_hash"]
    assert result.company_candidates == []
    assert result.normalizer_version == news(case).normalizer_version

    assert [found(m) for m in matches.mentions] == case["expected_mentions"]
    assert matches.dictionary_version == FIXTURE["dictionary_version"]
    assert matches.match_rule == MATCH_RULE
    for mention in matches.mentions:
        assert result.blocks[mention.block_index].text[mention.start : mention.end] == mention.surface
        assert (mention.candidate_index is None) == (mention.lookup.outcome == "EMPTY")
    # #40의 근거 검사: 후보 표기는 지정한 문단에 실제로 있어야 한다.
    for candidate in matches.candidates:
        assert candidate.name in result.blocks[candidate.block_index].text
        assert candidate.corp_code is None and candidate.stock_code is None


def candidate_summary(matches) -> list[tuple]:
    return [
        (c.name, c.block_index, sum(m.candidate_index == i for m in matches.mentions))
        for i, c in enumerate(matches.candidates)
    ]


@pytest.mark.parametrize(
    "name,expected",
    [
        ("별칭과 정식명은 같은 기업", [("LG엔솔", 0, 2)]),
        ("태그로 나뉜 이름과 반복", [("SK하이닉스", 0, 2)]),
        ("각각 등장한 두 종목", [("가상전자", 0, 1), ("가상전자우", 0, 1)]),
        ("동명 후보 유지", [("별빛", 0, 1)]),
        ("사전 첫 관측 이전", [("현대차", 0, 1)]),
        ("사전 첫 관측 366일 전", [("현대차", 0, 1)]),
        ("기간이 끝난 옛 이름", []),
        ("기업 없음", []),
    ],
)
def test_candidates_group_confirmed_stock_and_keep_every_mention(matchers, name, expected):
    _, matches = match_news(news(CASES[name]), matchers)
    assert candidate_summary(matches) == expected


def test_ambiguous_name_is_not_merged_into_one_of_its_companies(matchers):
    _, matches = match_news(article("<p>예시전자와 별빛, 별빛이 발표했다.</p>"), matchers)
    assert candidate_summary(matches) == [("예시전자", 0, 1), ("별빛", 0, 2)]
    assert [s.stock_id for s in matches.mentions[1].lookup.candidates] == [102, 103]


def test_publication_date_decides_the_lookup(matchers):
    case = deepcopy(CASES["기간이 끝난 옛 이름"])
    case["raw_input"]["published_at"] = "2024-06-01T00:00:00Z"
    _, matches = match_news(news(case), matchers)
    assert [(found(m)["outcome"], found(m)["stock_ids"]) for m in matches.mentions] == [("SINGLE", [103])]


# 경계·공백·겹침 -----------------------------------------------------------

NAMES = [
    "가상전자",
    "가상전자우",
    "현대차",
    "SK",
    "SKC",
    "SK하이닉스",
    "F&F",
    "F&F홀딩스",
    "미래산업",
    "KB금융",
]


@pytest.mark.parametrize(
    "text,expected",
    [
        # 조사·"이다"·회사 자체를 가리키는 접미사
        ("현대차는 올랐다", ["현대차"]),
        ("현대차와의 계약", ["현대차"]),
        ("현대차로부터는 답이 없다", ["현대차"]),
        ("주인공은 현대차였다.", ["현대차"]),
        ("현대차 측은 부인했다", ["현대차"]),
        ("현대차측은 부인했다", ["현대차"]),
        ("KB금융지주가 밝혔다", ["KB금융"]),
        # 더 긴 단어의 일부
        ("가상전자기기는 새 상품", []),
        ("현대차그룹은 밝혔다", []),
        ("현대차증권은 밝혔다", []),
        ("구현대차는", []),
        ("현대차2는", []),
        ("SKT가 밝혔다", []),
        # 기호와 한자
        ("(현대차)와 '현대차'·현대차,", ["현대차", "현대차", "현대차"]),
        ("美현대차와 현대차株", ["현대차", "현대차"]),
        ("F&F홀딩스가 공시했다", ["F&F홀딩스"]),
        ("F&F는 올랐다", ["F&F"]),
        ("SK&C는 옛 이름", []),
        ("SK C&C는 옛 이름", ["SK"]),
        # 조사처럼 보이는 글자를 아무 순서로나 이으면 다른 낱말이 된다
        ("현대차인도가 상장했다.", []),
        ("현대차인도는 올랐다", []),
        ("현대차인도의 목표", []),
        ("가상전자도서가 나왔다", []),
    ],
)
def test_word_boundaries(tmp_path, text, expected):
    assert surfaces(matcher_for(tmp_path, NAMES), text) == expected


@pytest.mark.parametrize(
    "tail",
    "에서부터 에게서는 까지만은 만으로는 에서만큼은 와만 뿐만 뿐이다 만이 부터다 까지였다 "
    "인데도 라고도 임에도 이면서 라서 인가 서만 에선 와의 보다는 만큼이나 로부터의 이라고는 "
    "라고만 였다고 였다면 는커녕 인만큼".split(),
)
def test_particle_combinations_are_still_accepted(tmp_path, tail):
    assert surfaces(matcher_for(tmp_path, NAMES), f"현대차{tail} 밝혔다") == ["현대차"]


def test_expired_longer_name_does_not_hide_a_current_shorter_one(tmp_path):
    old = {**alias("현대차AI", 2), "valid_from": "2020-01-01", "valid_until": "2025-01-01"}
    publish(tmp_path, ["현대차", "가상전자"], [old])
    matchers = MatcherCache(DictionaryStore(tmp_path / "store"))

    _, matches = match_news(article("<p>현대차 AI 투자 확대</p>"), matchers)

    assert [(m.surface, m.lookup.outcome) for m in matches.mentions] == [("현대차", "SINGLE")]
    assert [c.name for c in matches.candidates] == ["현대차"]


def test_date_outside_korean_calendar_is_invalid_input(tmp_path):
    publish(tmp_path)
    bad = {**CASES["각각 등장한 두 종목"]["raw_input"], "published_at": "9999-12-31T15:00:00Z"}
    with pytest.raises(NormalizationError):
        match_news(news({"raw_input": bad}), MatcherCache(DictionaryStore(tmp_path / "store")))


def test_ending_after_a_longer_name_does_not_leave_only_its_prefix(tmp_path):
    assert surfaces(matcher_for(tmp_path, NAMES), "공급사는 SK 하이닉스라고만 밝혔다.") == ["SK 하이닉스"]


@pytest.mark.parametrize("tail", ["인가를", "인가는", "인가가", "인가요", "인가에도"])
@pytest.mark.parametrize("name", ["SK 하이닉스", "SK하이닉스"])
def test_particles_after_inga_keep_the_whole_name(tmp_path, name, tail):
    assert surfaces(matcher_for(tmp_path, NAMES), f"{name}{tail} 확인했다.") == [name]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("sk 하이닉스가", ["sk 하이닉스"]),
        ("SK\u00a0하이닉스가", ["SK\u00a0하이닉스"]),
        ("F&F 홀딩스가", ["F&F 홀딩스"]),
        # 일반 문구가 공백을 지우면 회사명이 되는 경우
        ("미래 산업을 이끌", []),
        ("가상 전자 시장", []),
        # 영문 낱말 둘이 이어 붙은 경우
        ("s k 표기", []),
    ],
)
def test_spacing(tmp_path, text, expected):
    assert surfaces(matcher_for(tmp_path, NAMES), text) == expected


def test_registered_spelling_allows_its_own_spaces(tmp_path):
    names = ["CJ ENM", "가상에너지솔루션"]
    matcher = matcher_for(tmp_path, names)
    assert surfaces(matcher, "CJ ENM과 cj enm은") == ["CJ ENM", "cj enm"]
    assert surfaces(matcher, "가상 에너지 솔루션이") == []

    reviewed = matcher_for(tmp_path, names, [alias("가상 에너지 솔루션", 2)])
    assert surfaces(reviewed, "가상 에너지 솔루션이") == ["가상 에너지 솔루션"]
    # 허용은 자리 단위다. 등록된 자리 중 일부만 띄어 써도 되고, 다른 자리는 안 된다.
    assert surfaces(reviewed, "가상에너지 솔루션이") == ["가상에너지 솔루션"]
    assert surfaces(reviewed, "가 상에너지솔루션이") == []


def test_longer_name_that_fails_the_boundary_does_not_hide_a_shorter_one(tmp_path):
    matcher = matcher_for(tmp_path, ["ALPHA", "ALPHA BE"])
    assert surfaces(matcher, "ALPHA BETA") == ["ALPHA"]


def test_overlap_with_different_starts_keeps_the_earlier_one(tmp_path):
    matcher = matcher_for(tmp_path, ["ALPHA BETA", "BETA GAMMA OMEGA", "GAMMA"])
    # 먼저 시작한 것이 이기고, 겹치지 않는 뒤의 언급은 남는다.
    assert surfaces(matcher, "ALPHA BETA GAMMA OMEGA") == ["ALPHA BETA", "GAMMA"]
    assert surfaces(matcher, "BETA GAMMA OMEGA") == ["BETA GAMMA OMEGA"]


def test_one_character_name_is_not_searched(tmp_path):
    matcher = matcher_for(tmp_path, ["원", "현대차"])
    assert surfaces(matcher, "현대차는 100억 원을 투자했다.") == ["현대차"]
    assert matcher.skipped_terms == 1


def test_long_run_without_spaces_is_not_matched(tmp_path):
    assert surfaces(matcher_for(tmp_path, NAMES), "현대차" * 3000) == []


def test_automaton_finds_every_overlapping_term():
    terms = ["he", "she", "his", "hers", "e"]
    text = "ahishers"
    expected = sorted(
        (start, start + len(term))
        for term in terms
        for start in range(len(text))
        if text.startswith(term, start)
    )
    assert sorted(Automaton(terms).finditer(text)) == expected


# 사전 버전 ---------------------------------------------------------------


def test_same_input_gives_same_result_and_reuses_the_matcher(matchers):
    request = news(CASES["별칭과 정식명은 같은 기업"])
    first = match_news(request, matchers)[1]
    matcher = matchers.open()
    for _ in range(9):
        assert match_news(request, matchers)[1] == first
    assert matchers.open() is matcher


def test_document_keeps_its_version_while_new_documents_use_the_next(tmp_path):
    publish(tmp_path)
    matchers = MatcherCache(DictionaryStore(tmp_path / "store"))
    blocks = normalize_news(article("<p>새별칭이 올랐다.</p>")).blocks
    published_at = "2026-12-31T01:00:00Z"

    in_progress = matchers.open()
    added = [*FIXTURE["reviewed_aliases"], alias("새별칭", 102)]
    new_version = publish(tmp_path, aliases=added, at="2026-12-30T12:00:00Z")
    later = matchers.open()

    assert in_progress.dictionary.version == FIXTURE["dictionary_version"]
    assert later.dictionary.version == new_version != in_progress.dictionary.version
    assert in_progress.match(blocks, published_at=published_at).mentions == ()
    assert [m.surface for m in later.match(blocks, published_at=published_at).mentions] == ["새별칭"]

    # 캐시는 두 버전까지다. 밀려난 객체를 쥔 문서는 계속 쓸 수 있다.
    for name in ["셋째", "넷째"]:
        publish(tmp_path, aliases=[*added, alias(name, 102)], at="2026-12-30T13:00:00Z")
        matchers.open()
    assert len(matchers._matchers) == 2
    assert in_progress.match(blocks, published_at=published_at).mentions == ()


def test_no_dictionary_yet_is_an_error_not_an_empty_result(tmp_path):
    matchers = MatcherCache(DictionaryStore(tmp_path / "store"))
    with pytest.raises(NotReady):
        match_news(article("<p>현대차는 올랐다.</p>"), matchers)


def test_failed_refresh_keeps_using_the_previous_version(tmp_path, matchers):
    before = matchers.open()
    with pytest.raises(DictionaryError):
        publish(tmp_path, aliases=[alias("가", 102)])  # 한 글자 별칭은 갱신이 거부한다
    assert matchers.open() is before


def test_common_words_keep_lookups_without_candidates(tmp_path):
    names = (
        "대상 남성 NEW DB YTN SBS 진영 서한 영광 배럴 진도 태양 "
        "서산 신원 대원 전방 미래산업 레이 풍산 동서 노을 사람인 나무가 혜인"
    ).split()
    publish(tmp_path, names)
    cache = MatcherCache(DictionaryStore(tmp_path / "store"))
    _, matches = match_news(article(", ".join(names)), cache)
    assert [m.surface for m in matches.mentions] == names
    assert all(m.lookup.outcome == "SINGLE" and m.candidate_index is None for m in matches.mentions)
    assert not matches.candidates


def test_only_clued_names_get_dense_indexes(tmp_path):
    publish(tmp_path, ["대상", "남성", "NEW", "가상전자"])
    cache = MatcherCache(DictionaryStore(tmp_path / "store"))
    _, matches = match_news(
        article("<p>규탄 대상이 됐다. New drama, 남성, 가상전자</p><p>(주)남성, Happy New Year, new</p>"),
        cache,
    )
    assert [m.candidate_index for m in matches.mentions] == [None, None, 0, 1, 0, None, None]
    assert candidate_summary(matches) == [("남성", 0, 2), ("가상전자", 0, 1)]


def test_company_clues_apply_to_all_mentions_in_document(tmp_path):
    publish(tmp_path, ["대상", "NEW", "풍산", "동서", "사람인"])
    cache = MatcherCache(DictionaryStore(tmp_path / "store"))
    for clue in (
        "대상(000001)",
        "대상 (000001)",
        "대상[000001]",
        "대상(000001.KS)",
        "㈜대상",
        "(주)대상",
        "주식회사 대상",
        "대상㈜",
        "대상(주)",
        "대상(22,150원 ▲100 +0.45%)",
        "대상(500원 ▼10)",
        "청정원",
        "종가집",
        "대상웰라이프",
    ):
        _, matches = match_news(article(f"<p>대상</p><p>{clue}</p>"), cache)
        assert matches.mentions[0].candidate_index == 0, clue
        assert all(m.candidate_index == 0 for m in matches.mentions)
    for name, clue in [
        ("New", "NEW(000002)"),
        ("new", "넥스트엔터테인먼트월드"),
        ("풍산", "풍산홀딩스"),
        ("동서", "동서식품"),
        ("사람인", "사람인HR"),
    ]:
        _, matches = match_news(article(f"<p>{name}, 대상</p><p>{clue}</p>"), cache)
        assert [c.name for c in matches.candidates] == [name]
        assert matches.mentions[1].candidate_index is None


def test_non_clues_do_not_release_another_mention(tmp_path):
    publish(tmp_path, ["대상"])
    cache = MatcherCache(DictionaryStore(tmp_path / "store"))
    for phrase in (
        "청약 대상 주식",
        "조사 대상 주주",
        "대상 주가",
        "대상 실적",
        "종가",
        "대상(005930)",
        "대상(0000010)",
        "감면 대상(5,000원)",
        "㈜대상에너지",
        "(주)남성",
    ):
        _, matches = match_news(article(f"규탄 대상이 됐다. {phrase}"), cache)
        assert matches.mentions[0].candidate_index is None, phrase
        assert not matches.candidates


def test_unverified_symbol_releases_only_its_folded_name(tmp_path):
    matcher = matcher_for(tmp_path, ["NEW", "대상"])
    blocks = normalize_news(article("New drama, NEW(000001), 대상(000001)")).blocks
    matches = matcher.match(blocks, published_at="2024-06-01T00:00:00Z")
    assert [m.lookup.outcome for m in matches.mentions] == ["UNVERIFIED"] * 3
    assert [m.candidate_index for m in matches.mentions] == [0, 0, None]
    assert candidate_summary(matches) == [("New", 0, 2)]


def test_kosdaq_suffix_only_in_parentheses(tmp_path):
    matcher = matcher_for(tmp_path, ["대상", "NEW"])
    for text, expected in [
        ("NEW(000002.KQ)가 배급한다.", ["NEW"]),
        ("NEW[000002.KQ]", []),
        ("NEW(000002.KX)", []),
    ]:
        request = article(text)
        matches = matcher.match(normalize_news(request).blocks, published_at=request.input.published_at)
        assert [c.name for c in matches.candidates] == expected, text
