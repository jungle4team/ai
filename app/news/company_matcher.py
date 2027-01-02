"""정제 문단에서 종목명·별칭이 쓰인 위치를 찾는다. 어느 종목인지 확정하거나 관련성을 판정하지 않는다.

사용법과 규칙은 docs/company-matcher.md.
"""

import re
from bisect import bisect_left
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from threading import Lock

from app.stock_dictionary import DictionaryStore, Lookup, StockDictionary, business_date, fold

from .aho_corasick import Automaton
from .common import NormalizationError
from .schemas import Candidate, NewsParagraph

# 아래 탐색 규칙을 바꾸면 이 값을 올린다. 같은 사전이라도 결과가 달라진다.
MATCH_RULE = "name-match-6"
CACHED_MATCHERS = 2
# 사전은 한 글자 별칭을 거부하지만 한 글자 정식명은 받는다. "원"이라는 상장사가 "100억 원"에 걸린다.
MIN_KEY_LENGTH = 2

# fold 검색 키별 추가 단서. 빈 튜플이면 이름 바로 옆의 표시만 인정한다.
COMPANY_CLUES = {
    "대상": ("청정원", "종가집", "대상웰라이프"),
    "NEW": ("넥스트엔터테인먼트월드",),
    "풍산": ("풍산홀딩스",),
    "동서": ("동서식품",),
    "사람인": ("사람인HR",),
    **dict.fromkeys(
        (
            "남성 DB YTN SBS 진영 서한 영광 배럴 진도 태양 서산 신원 대원 전방 미래산업 레이 노을 나무가 혜인"
        ).split(),
        (),
    ),
}
SYMBOL_MARK = re.compile(r" ?(?:\(([0-9A-Z]{6})(?:\.K[SQ])?\)|\[([0-9A-Z]{6})\])")
PRICE_MARK = re.compile(r"\((?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)원 *[▲▼][^()]*\)")


def _marked(text: str, start: int, end: int, result: Lookup) -> bool:
    if text.endswith(("㈜", "(주)", "주식회사 "), 0, start) or text.startswith(("㈜", "(주)"), end):
        return True
    if PRICE_MARK.match(text, end):
        return True
    code = SYMBOL_MARK.match(text, end)
    if not code:
        return False
    symbol = code.group(1) or code.group(2)
    return any(stock.symbol == symbol for stock in (*result.candidates, *result.unverified))


# 이름 앞뒤에 붙어 있으면 더 긴 다른 단어로 보는 글자. 한자(美, 株)는 넣지 않는다.
WORD = "가-힣A-Za-z0-9"
WORD_CHAR = re.compile(f"[{WORD}]")
# 이름 뒤에 붙여 써도 그 회사를 가리키는 말. "그룹", "증권"처럼 다른 대상이 되는 명사는 넣지 않는다.
SUFFIXES = ("측", "발", "향", "지주")
# 조사와 "이다"의 활용형. 종류를 가리지 않고 잇는다. 허용 조합을 좁히면 "라고만", "였다고" 같은
# 정상 표현이 빠지는데, 후보를 뽑는 단계에서 놓친 기업은 뒤에서 되살릴 수 없다.
PARTICLES = (
    "은 는 이 가 을 를 의 에 와 과 만 로 으로 랑 이랑 나 이나 든 이든 야 이야 에서 에게 께 께서 한테 서 "
    "부터 까지 보다 처럼 만큼 마저 조차 밖에 마다 대로 뿐 라 이라 란 이란 라는 이라는 라며 이라며 "
    "라고 이라고 라면 이라면 라도 이라도 로서 으로서 로써 으로써 로부터 으로부터 에선 에겐 커녕 "
    "다 이다 였다 이었다 였던 이었던 였고 이었고 이며 며 이고 고 일 임 이지만 지만 인데 이면 면 "
    "입니다 이자"
).split()
# "도"와 "인"은 뒤에 다른 조각을 이으면 딴 낱말이 된다("가상전자도서", "현대차인도"). 그래서 끝에만 온다.
# "인가"는 어미라 조사가 더 붙는다("SK하이닉스인가를"). 놓치면 앞부분만 같은 다른 종목(SK)이 남는다.
LAST = "(?:도|인(?:만큼은?|가(?:에[는도]|[를는가도에의와요])?)?)?"


def _either(words: Sequence[str]) -> str:
    return "|".join(sorted(words, key=len, reverse=True))


# 이름 뒤에서 (접미사)(조사 4개까지)(도·인)을 읽고 거기서 단어가 끝나야 한다. "F&F"처럼 &는 단어를 잇는다.
TAIL = re.compile(f"(?:{_either(SUFFIXES)})?(?:{_either(PARTICLES)}){{0,4}}{LAST}(?![{WORD}]|&[{WORD}])")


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


def _first_longest(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """시작 순(같으면 긴 것 먼저)으로 받아 겹치지 않는 것만 남긴다."""
    accepted: list[tuple[int, int]] = []
    for start, end in spans:
        if not accepted or start >= accepted[-1][1]:
            accepted.append((start, end))
    return accepted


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
    candidate_index: int | None  # EMPTY 또는 회사 단서가 없는 일반어는 None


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

        current, empty = [], []
        for span in sorted(found, key=lambda span: (span[0], -span[1])):
            (empty if is_empty(text[span[0] : span[1]]) else current).append(span)
        accepted = _first_longest(current)
        starts = [start for start, _ in accepted]
        # accepted는 겹치지 않고 시작 순이라, 끝보다 앞에서 시작한 마지막 하나만 보면 된다.
        free = [
            (start, end)
            for start, end in empty
            if not (i := bisect_left(starts, end)) or accepted[i - 1][1] <= start
        ]
        return sorted(accepted + _first_longest(free))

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
        occurrences = []
        clued = {
            key
            for key, words in COMPANY_CLUES.items()
            if any(word in block.text for word in words for block in blocks)
        }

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
                occurrences.append((block_index, start, end, result))
                if result.key in COMPANY_CLUES and _marked(block.text, start, end, result):
                    clued.add(result.key)

        # 뒤 문단의 단서도 첫 언급에 적용한 뒤 본문 순서로 번호를 매긴다.
        for block_index, start, end, result in occurrences:
            surface = result.surface
            index = None
            if result.outcome != "EMPTY" and (result.key not in COMPANY_CLUES or result.key in clued):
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
