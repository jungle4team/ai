"""한 버전의 읽기 전용 사전. 만든 뒤에는 바뀌지 않고 API를 부르지 않는다."""

from dataclasses import dataclass
from datetime import date
from typing import Literal

from .build import AliasRecord, Content, NameWindow, StockRecord
from .text import search_key

type Verdict = Literal["VALID", "UNVERIFIED"] | None  # None은 그 날짜에 해당 없음
type Outcome = Literal["EMPTY", "SINGLE", "MULTIPLE", "UNVERIFIED"]
OFFICIAL_SOURCE = "backend:/api/stocks"


@dataclass(frozen=True)
class Evidence:
    """검색어가 이 종목을 가리키는 근거 하나."""

    surface: str  # 등록된 원래 표기
    kind: Literal["OFFICIAL_NAME", "PAST_OFFICIAL_NAME", "ALIAS", "FORMER_NAME"]
    valid_from: date | None  # 정식명은 처음 확인한 날
    valid_until: date | None  # 종료 제외. 정식명은 바뀐 것을 처음 확인한 날
    source: str


@dataclass(frozen=True)
class StockCandidate:
    stock_id: int
    symbol: str
    market: str
    canonical_name: str
    stock_type: str
    listed: bool  # 이 버전을 만들 때 활성 목록에 있었는지
    evidence: tuple[Evidence, ...]


@dataclass(frozen=True)
class Lookup:
    dictionary_version: str
    surface: str
    key: str
    on: date
    candidates: tuple[StockCandidate, ...]  # on 날짜의 근거가 확인된 종목
    unverified: tuple[StockCandidate, ...]  # 이름은 맞지만 그 날짜의 근거가 부족한 종목

    @property
    def outcome(self) -> Outcome:
        if not self.candidates:
            return "UNVERIFIED" if self.unverified else "EMPTY"
        # 확인 안 된 후보가 남아 있으면 하나로 확정하지 않는다.
        return "SINGLE" if len(self.candidates) + len(self.unverified) == 1 else "MULTIPLE"


def _judge_alias(alias: AliasRecord, on: date) -> Verdict:
    if alias.valid_from and on < alias.valid_from:
        return None
    if alias.valid_until and on >= alias.valid_until:
        return None
    # 시작일을 모르거나, 옛 이름인데 언제까지였는지 모르면 확정하지 않는다.
    if alias.valid_from is None or (alias.kind == "FORMER_NAME" and alias.valid_until is None):
        return "UNVERIFIED"
    return "VALID"


def _judge_window(window: NameWindow, on: date, *, allow_earlier: bool) -> Verdict:
    if on < window.first_seen_on:
        return "VALID" if allow_earlier else "UNVERIFIED"
    if window.last_seen_on is None or on <= window.last_seen_on:
        return "VALID"
    return "UNVERIFIED" if on < window.gone_on else None


def _official(window: NameWindow, *, latest: bool) -> Evidence:
    kind = "OFFICIAL_NAME" if latest else "PAST_OFFICIAL_NAME"
    return Evidence(window.name, kind, window.first_seen_on, window.gone_on, OFFICIAL_SOURCE)


def _cap_delisted(verdict: Verdict, record: StockRecord, on: date) -> Verdict:
    """사라진 종목은 마지막으로 확인한 날 뒤에는 별칭이 열려 있어도 확정하지 않는다."""
    last = record.names[-1]
    if verdict is None or record.listed or on <= last.last_seen_on:
        return verdict
    return "UNVERIFIED" if on < last.gone_on else None


class StockDictionary:
    def __init__(self, version: str, observed_at: str, content: Content):
        self.version = version
        self.observed_at = observed_at  # 이 내용을 처음 확인한 UTC 시각
        self._records = {record.stock_id: record for record in content.stocks}
        # 검색 키 → [(stock_id, 근거, 판정에 쓸 원본)]
        self._index: dict[str, list[tuple[int, Evidence, NameWindow | AliasRecord]]] = {}
        self._first_seen = min((w.first_seen_on for r in content.stocks for w in r.names), default=None)
        self._former: dict[int, list[AliasRecord]] = {}
        for alias in content.aliases:
            key = search_key(alias.alias)
            if alias.kind == "FORMER_NAME":
                self._former.setdefault(alias.stock_id, []).append(alias)
            evidence = Evidence(alias.alias, alias.kind, alias.valid_from, alias.valid_until, alias.source)
            self._add(key, alias.stock_id, evidence, alias)
        self._symbols: dict[str, list[int]] = {}
        for record in content.stocks:
            self._symbols.setdefault(record.symbol, []).append(record.stock_id)
            for position, window in enumerate(record.names):
                key = search_key(window.name)
                latest = position == len(record.names) - 1
                # 검수한 옛 사명이 있으면 관측으로 추정한 구간보다 그 기록을 따른다.
                if not latest and any(
                    search_key(a.alias) == key for a in self._former.get(record.stock_id, [])
                ):
                    continue
                self._add(key, record.stock_id, _official(window, latest=latest), window)
        self._terms = tuple(sorted(self._index))

    def _add(self, key: str, stock_id: int, evidence: Evidence, origin) -> None:
        self._index.setdefault(key, []).append((stock_id, evidence, origin))

    def terms(self) -> tuple[str, ...]:
        """#49가 탐색기를 만들 때 넣을 검색 키 전체. 날짜로 거르지 않는다."""
        return self._terms

    def candidates(self, surface: str) -> tuple[StockCandidate, ...]:
        """날짜와 무관하게 이 이름에 연결된 적이 있는 모든 종목. stock_id 순서."""
        found: dict[int, list[Evidence]] = {}
        for stock_id, evidence, _ in self._index.get(search_key(surface), []):
            found.setdefault(stock_id, []).append(evidence)
        return tuple(self._candidate(stock_id, found[stock_id]) for stock_id in sorted(found))

    def _allow_earlier_name(self, record: StockRecord, key: str, on: date) -> bool:
        first = record.names[0].first_seen_on
        if first != self._first_seen or not 0 < (first - on).days <= 365:
            return False
        # 다른 옛 사명의 종료일을 모르면 현재 이름으로 바뀐 시점도 추정할 수 없다.
        return all(
            alias.valid_until is not None and on >= alias.valid_until
            for alias in self._former.get(record.stock_id, [])
            if search_key(alias.alias) != key
        )

    def lookup(self, surface: str, *, on: date) -> Lookup:
        """on은 기사 발행 시각을 business_date()로 바꾼 한국 날짜다."""
        key = search_key(surface)
        verdicts: dict[int, dict[str, list[Evidence]]] = {}
        for stock_id, evidence, origin in self._index.get(key, []):
            record = self._records[stock_id]
            if isinstance(origin, NameWindow):
                allow = origin is record.names[0] and self._allow_earlier_name(record, key, on)
                verdict = _judge_window(origin, on, allow_earlier=allow)
            else:
                verdict = _cap_delisted(_judge_alias(origin, on), record, on)
            if verdict:
                verdicts.setdefault(stock_id, {}).setdefault(verdict, []).append(evidence)
        return self._result(surface, key, on, verdicts)

    def lookup_symbol(self, symbol: str, *, on: date) -> Lookup:
        """공시처럼 원문에 6자리 종목 코드가 있을 때 쓴다. 이름은 보지 않는다."""
        verdicts: dict[int, dict[str, list[Evidence]]] = {}
        for stock_id in self._symbols.get(symbol, []):
            names = self._records[stock_id].names
            for position, window in enumerate(names):
                if verdict := _judge_window(window, on, allow_earlier=position == 0):
                    evidence = _official(window, latest=position == len(names) - 1)
                    verdicts.setdefault(stock_id, {}).setdefault(verdict, []).append(evidence)
        return self._result(symbol, symbol, on, verdicts)

    def _result(
        self, surface: str, key: str, on: date, verdicts: dict[int, dict[str, list[Evidence]]]
    ) -> Lookup:
        candidates, unverified = [], []
        for stock_id in sorted(verdicts):
            grouped = verdicts[stock_id]
            if "VALID" in grouped:
                candidates.append(self._candidate(stock_id, grouped["VALID"]))
            else:
                unverified.append(self._candidate(stock_id, grouped["UNVERIFIED"]))
        return Lookup(self.version, surface, key, on, tuple(candidates), tuple(unverified))

    def _candidate(self, stock_id: int, evidence: list[Evidence]) -> StockCandidate:
        record = self._records[stock_id]
        return StockCandidate(
            stock_id=stock_id,
            symbol=record.symbol,
            market=record.market,
            canonical_name=record.names[-1].name,
            stock_type=record.stock_type,
            listed=record.listed,
            evidence=tuple(evidence),
        )
