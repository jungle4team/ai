"""정제 문단에서 종목명·별칭이 쓰인 위치를 찾는다. 어느 종목인지 확정하거나 관련성을 판정하지 않는다.

사용법과 규칙은 docs/company-matcher.md.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from threading import Lock

from app.stock_dictionary import DictionaryStore, Lookup, StockDictionary, business_date, fold

from .aho_corasick import Automaton
from .article import normalize_news
from .common import NormalizationError
from .schemas import Candidate, NewsParagraph, NewsRequest, NewsResponse

# 아래 경계·공백·겹침 규칙을 바꾸면 이 값을 올린다. 같은 사전이라도 결과가 달라진다.
MATCH_RULE = "name-match-2"
CACHED_MATCHERS = 2
# 사전은 한 글자 별칭을 거부하지만 한 글자 정식명은 받는다. "원"이라는 상장사가 "100억 원"에 걸린다.
MIN_KEY_LENGTH = 2

# 이름 앞뒤에 붙어 있으면 더 긴 다른 단어로 보는 글자. 한자(美, 株)는 넣지 않는다.
WORD = "가-힣A-Za-z0-9"
WORD_CHAR = re.compile(f"[{WORD}]")
# 이름 뒤에 붙여 써도 그 회사를 가리키는 말. "그룹", "증권"처럼 다른 대상이 되는 명사는 넣지 않는다.
SUFFIXES = ("측", "발", "향", "지주")
# 조사는 아무 순서로나 붙지 않는다. 자리를 나누지 않으면 "인"+"도"가 "현대차인도"를 통과시킨다.
# 뒤에 다른 조사를 더 달 수 있는 것
LEADING = (
    "에 에서 서 에게 께 께서 한테 로 으로 로서 으로서 로써 으로써 로부터 으로부터 와 과 랑 이랑 "
    "부터 까지 보다 처럼 만큼 마저 조차 밖에 마다 대로 뿐 만"
).split()
# 조사 맨 끝에만 오는 것
FINAL = "은 는 이 가 을 를 의 도 나 이나 든 이든 야 이야 라도 이라도 커녕 에선 에겐".split()
# "이다"의 활용형. 뒤에 "도", "는"을 더 달 수 있는 것과 거기서 끝나야 하는 것
OPEN_COPULA = "다 이다 고 이고 면서 이면서 라면서 이라면서 라서 이라서 라고 이라고 인데".split()
COPULA = (
    "였다 이었다 였던 이었던 였고 이었고 이며 며 인 일 이지만 지만 이면 면 입니다 이자 라 이라 "
    "란 이란 라는 이라는 라며 이라며 라면 이라면 인가 임 임은 임이 임을 임에 임에도"
).split()


def _either(words: Sequence[str]) -> str:
    return "|".join(sorted(words, key=len, reverse=True))


# 이름 바로 뒤에서 (접미사)(조사 최대 3개)(끝 조사나 "이다")를 읽고, 거기서 단어가 끝나야 한다.
# "F&F"처럼 &는 단어를 잇는다.
TAIL = re.compile(
    f"(?:{_either(SUFFIXES)})?(?:{_either(LEADING)}){{0,3}}"
    f"(?:{_either(FINAL)}|(?:{_either(OPEN_COPULA)})[도는]?|{_either(COPULA)})?"
    f"(?![{WORD}]|&[{WORD}])"
)


def _starts_word(text: str, start: int) -> bool:
    before = text[max(start - 2, 0) : start]
    if not before:
        return True
    if before[-1] == "&":
        return not WORD_CHAR.match(before[0])
    return not WORD_CHAR.match(before[-1])


def _gaps(offsets: Sequence[int], start: int, end: int) -> list[int]:
    """키의 [start, end) 안에서 원문에 공백이 있던 자리(키 인덱스)."""
    return [i for i in range(start + 1, end) if offsets[i] != offsets[i - 1] + 1]


def _script_seam(left: str, right: str) -> bool:
    """한글과 영문·숫자가 맞닿은 자리. "삼성 SDI", "sk 하이닉스"처럼 띄어 써도 같은 이름이다."""
    for hangul, other in ((left, right), (right, left)):
        if "가" <= hangul <= "힣" and other.isascii() and other.isalnum():
            return True
    return False


@dataclass(frozen=True)
class Mention:
    """본문에 이름이 한 번 쓰인 곳. 위치는 정제 문단 block.text 기준 [start, end)다."""

    block_index: int
    start: int
    end: int
    surface: str
    lookup: Lookup  # 발행일 기준 조회 결과. 후보별 ID·정식명·시장·코드·근거가 들어 있다
    candidate_index: int | None  # 그 날짜의 후보가 없는(EMPTY) 언급은 None


@dataclass(frozen=True)
class CompanyMatches:
    dictionary_version: str
    match_rule: str
    candidates: tuple[Candidate, ...]  # v1 형식. name은 첫 언급의 표기, 코드는 비운다
    mentions: tuple[Mention, ...]  # 본문 순서. EMPTY 언급도 감사용으로 남긴다


class CompanyMatcher:
    """사전 한 버전과 그 버전으로 만든 자동자. 문서 하나를 처리하는 동안 같은 객체를 쓴다."""

    def __init__(self, dictionary: StockDictionary):
        self.dictionary = dictionary
        terms = [term for term in dictionary.terms() if len(term) >= MIN_KEY_LENGTH]
        self.skipped_terms = len(dictionary.terms()) - len(terms)
        self._automaton = Automaton(terms)
        # 검색 키 → 등록 표기에서 띄어 쓴 자리. 띄어 쓴 표기가 없는 키는 넣지 않는다.
        self._seams: dict[str, frozenset[int]] = {}
        for term in terms:
            seams = set()
            for stock in dictionary.candidates(term):
                for evidence in stock.evidence:
                    folded = fold(evidence.surface)
                    seams.update(_gaps(folded.offsets, 0, len(folded.key)))
            if seams:
                self._seams[term] = frozenset(seams)

    def spans(self, text: str, *, is_empty: Callable[[str], bool] = lambda _: False) -> list[tuple[int, int]]:
        """문단 하나에서 경계 검사를 통과한 언급 범위. 겹치면 먼저 시작한 것, 같으면 긴 것.

        is_empty가 참인 표기(그 날짜에 후보가 없음)는 겹치는 다른 이름에 자리를 내준다.
        """
        folded = fold(text)
        found = []
        for i, j in self._automaton.finditer(folded.key):
            start, end = folded.span(i, j)
            if not _starts_word(text, start) or not TAIL.match(text, end):
                continue
            if self._spacing_allowed(folded.key, folded.offsets, i, j):
                found.append((start, end))

        accepted: list[tuple[int, int]] = []
        for start, end in sorted(
            found, key=lambda span: (is_empty(text[span[0] : span[1]]), span[0], -span[1])
        ):
            if all(end <= left or start >= right for left, right in accepted):
                accepted.append((start, end))
        return sorted(accepted)

    def _spacing_allowed(self, key: str, offsets: Sequence[int], start: int, end: int) -> bool:
        """공백을 지우고 찾으므로 "미래 산업"이 "미래산업"에 걸린다. 띄어 쓸 만한 자리만 받는다."""
        seams = self._seams.get(key[start:end], frozenset())
        return all(
            gap - start in seams or _script_seam(key[gap - 1], key[gap]) for gap in _gaps(offsets, start, end)
        )

    def match(self, blocks: Sequence[NewsParagraph], *, published_at: str) -> CompanyMatches:
        try:
            on = business_date(published_at)
        except OverflowError as exc:
            # "9999-12-31T15:00:00Z"처럼 한국 날짜로 바꾸면 범위를 넘는 시각
            raise NormalizationError("INVALID_INPUT") from exc
        candidates: list[Candidate] = []
        indexes: dict[tuple, int] = {}
        lookups: dict[str, Lookup] = {}
        mentions = []

        def look(surface: str) -> Lookup:
            if surface not in lookups:
                lookups[surface] = self.dictionary.lookup(surface, on=on)
            return lookups[surface]

        for block_index, block in enumerate(blocks):
            for start, end in self.spans(
                block.text, is_empty=lambda surface: look(surface).outcome == "EMPTY"
            ):
                surface = block.text[start:end]
                result = look(surface)
                index = None
                if result.outcome != "EMPTY":
                    # 한 종목으로 확인되면 별칭·정식명을 합치고, 나머지는 같은 이름끼리만 합친다.
                    group = (
                        ("stock", result.candidates[0].stock_id)
                        if result.outcome == "SINGLE"
                        else ("name", result.key)
                    )
                    index = indexes.get(group)
                    if index is None:
                        index = indexes[group] = len(candidates)
                        candidates.append(
                            Candidate(name=surface, corp_code=None, stock_code=None, block_index=block_index)
                        )
                mentions.append(Mention(block_index, start, end, surface, result, index))
        return CompanyMatches(self.dictionary.version, MATCH_RULE, tuple(candidates), tuple(mentions))


class MatcherCache:
    """워커에 하나. 사전 버전마다 탐색기를 한 번 만들어 문서들이 함께 쓴다."""

    def __init__(self, store: DictionaryStore):
        self.store = store
        self._matchers: dict[str, CompanyMatcher] = {}
        self._lock = Lock()

    def open(self) -> CompanyMatcher:
        """문서 처리를 시작할 때 한 번 부른다. 사전이 없으면 NotReady를 그대로 던진다.

        캐시에서 밀려나도 이미 받은 객체는 그 문서가 끝날 때까지 유효하다.
        """
        dictionary = self.store.open()
        with self._lock:
            matcher = self._matchers.get(dictionary.version)
            if matcher is None:
                matcher = CompanyMatcher(dictionary)  # 다 만든 뒤에만 공개한다
                self._matchers[dictionary.version] = matcher
                while len(self._matchers) > CACHED_MATCHERS:
                    del self._matchers[next(iter(self._matchers))]
            return matcher


def match_news(request: NewsRequest, matchers: MatcherCache) -> tuple[NewsResponse, CompanyMatches]:
    """기존 정제 결과(norm-1, 접미사 후보 포함)를 그대로 두고 사전 후보를 함께 돌려준다."""
    matcher = matchers.open()
    result = normalize_news(request)
    return result, matcher.match(result.blocks, published_at=request.input.published_at)
