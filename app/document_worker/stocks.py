"""기업 후보를 종목 사전의 종목에 연결한다. 문서를 처리하는 동안 백엔드를 부르지 않는다."""

import logging
from dataclasses import dataclass
from datetime import date
from typing import Literal

from app.news.schemas import Candidate
from app.stock_dictionary import DictionaryError, DictionaryStore, StockDictionary

from .events import ProcessingError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Match:
    candidate_index: int
    status: Literal["MATCHED", "AMBIGUOUS", "NOT_FOUND"]
    stock_id: int | None = None
    symbol: str | None = None
    market: str | None = None


class StockLookup:
    """워커에 하나. 문서 스레드들이 사전 저장소를 함께 쓴다."""

    def __init__(self, store: DictionaryStore):
        self.store = store

    def match(self, candidates: list[Candidate], *, on: date) -> list[Match]:
        """on은 문서를 발행한 한국 날짜다. 처리한 날짜가 아니다."""
        if not candidates:
            return []
        try:
            dictionary = self.store.open()  # 문서 하나는 한 버전만 본다
        except DictionaryError as exc:
            # 사전을 못 여는 것은 '종목 없음'이 아니다. 저장하지 않고 다시 시도한다.
            logger.warning("stock_dictionary_unavailable code=%s", exc.code)
            raise ProcessingError(
                "TEMPORARY_UNAVAILABLE", "종목 사전을 열 수 없습니다.", retryable=True
            ) from exc
        logger.info("stock_dictionary_version=%s", dictionary.version)
        return [_match(dictionary, index, candidate, on) for index, candidate in enumerate(candidates)]


def _match(dictionary: StockDictionary, index: int, candidate: Candidate, on: date) -> Match:
    if candidate.stock_code:
        found = dictionary.lookup_symbol(candidate.stock_code, on=on)
    else:
        found = dictionary.lookup(candidate.name, on=on)
    if found.outcome == "EMPTY":
        return Match(index, "NOT_FOUND")
    if found.outcome != "SINGLE":
        return Match(index, "AMBIGUOUS")
    stock = found.candidates[0]
    if candidate.stock_code:
        # 공시의 이름은 법인명이라 종목명과 다를 수 있다. 다른 종목을 가리킬 때만 보류한다.
        named = dictionary.lookup(candidate.name, on=on)
        # 확인된 이름이 있으면 그것과만 비교한다. 섞으면 시점 미확인 별칭이 확인된 충돌을 지운다.
        named_ids = {other.stock_id for other in (named.candidates or named.unverified)}
        if named_ids and stock.stock_id not in named_ids:
            return Match(index, "AMBIGUOUS")
    return Match(index, "MATCHED", stock.stock_id, stock.symbol, stock.market)
