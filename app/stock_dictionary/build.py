"""수집한 목록, 검수 별칭, 직전 버전으로 새 사전 내용을 조립하고 검증한다."""

from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.news.schemas import StockCode

from .errors import RefreshError
from .source import MARKETS, Listing
from .text import KEY_RULE, search_key

type Market = Literal["KOSPI", "KOSDAQ"]
type AliasKind = Literal["ALIAS", "FORMER_NAME"]


class ReviewedAlias(BaseModel):
    """사람이 검수한 입력. 오타 난 필드가 조용히 무시되지 않게 extra를 막는다."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    alias: str = Field(min_length=1)
    stock_id: int = Field(gt=0)
    kind: AliasKind
    valid_from: date | None  # 모르면 null을 직접 적는다
    valid_until: date | None
    source: str = Field(min_length=1)
    reviewed: bool
    # stock_id는 DB가 만든 값이라 환경마다 다를 수 있다. 적어 두면 같은 회사인지 대조한다.
    symbol: StockCode | None = None
    market: Market | None = None


class AliasFile(BaseModel):
    reviewed_aliases: list[ReviewedAlias]


class NameWindow(BaseModel):
    """백엔드 목록에서 이 정식명을 직접 확인한 구간. 법적 효력일이 아니다."""

    name: str
    first_seen_on: date
    last_seen_on: date | None = None  # None이면 지금도 목록에 있다
    gone_on: date | None = None  # 이름이 바뀌었거나 사라진 것을 처음 확인한 날


class StockRecord(BaseModel):
    stock_id: int
    symbol: str
    market: Market
    stock_type: str
    names: list[NameWindow]  # 오래된 것부터. 마지막이 canonical_name

    @property
    def listed(self) -> bool:
        return self.names[-1].last_seen_on is None


class AliasRecord(BaseModel):
    stock_id: int
    alias: str
    kind: AliasKind
    valid_from: date | None
    valid_until: date | None
    source: str


class Content(BaseModel):
    schema_version: Literal[1] = 1
    key_rule: str = KEY_RULE
    stocks: list[StockRecord]
    aliases: list[AliasRecord]


@dataclass(frozen=True)
class Policy:
    min_per_market: int = 500  # 실제 목록은 시장당 1,000개가 넘는다. 합성 자료에서는 낮춘다
    max_drop_ratio: float = 0.1  # 백엔드 마스터 갱신과 같은 기준
    drop_check_min: int = 100


def load_aliases(path: Path) -> list[ReviewedAlias]:
    try:
        return AliasFile.model_validate_json(path.read_bytes()).reviewed_aliases
    except OSError as exc:
        raise RefreshError("INVALID_ALIASES", f"별칭 파일을 읽을 수 없습니다: {path.name}") from exc
    except ValidationError as exc:
        # 입력값 전체를 메시지에 옮기지 않고 위치만 남긴다.
        first = exc.errors()[0]
        location = ".".join(map(str, first["loc"]))
        raise RefreshError("INVALID_ALIASES", f"별칭 형식 오류 {location}: {first['msg']}") from exc


def build(
    listings: list[Listing],
    aliases: list[ReviewedAlias],
    *,
    observed_on: date,
    baseline: Content | None,
    baseline_checked_on: date | None,
    policy: Policy,
) -> tuple[Content, dict]:
    previous = {record.stock_id: record for record in baseline.stocks} if baseline else {}
    _validate_listings(listings, previous, policy)

    records: dict[int, StockRecord] = {}
    report = {"listed": dict(Counter(row.market for row in listings)), "added": [], "renamed": []}
    for row in listings:
        name = normalize("NFC", row.name)
        old = previous.get(row.id)
        names = list(old.names) if old else []
        current = names[-1] if names and names[-1].last_seen_on is None else None
        if current is None or current.name != name:
            if current is not None:
                names[-1] = _close(current, baseline_checked_on, observed_on)
                report["renamed"].append(
                    {"stock_id": row.id, "symbol": row.symbol, "from": current.name, "to": name}
                )
            names.append(NameWindow(name=name, first_seen_on=observed_on))
        if baseline and old is None:
            report["added"].append({"stock_id": row.id, "symbol": row.symbol, "name": name})
        records[row.id] = StockRecord(
            stock_id=row.id, symbol=row.symbol, market=row.market, stock_type=row.stockType, names=names
        )

    # 목록에서 사라진 종목도 버리지 않는다. 과거 기사의 근거가 된다.
    report["delisted"] = []
    for stock_id, old in previous.items():
        if stock_id in records:
            continue
        if old.listed:
            closed = _close(old.names[-1], baseline_checked_on, observed_on)
            old = old.model_copy(update={"names": [*old.names[:-1], closed]})
            report["delisted"].append(
                {"stock_id": stock_id, "symbol": old.symbol, "market": old.market, "name": closed.name}
            )
        records[stock_id] = old

    accepted = _accept_aliases(aliases, records, report)
    content = Content(stocks=[records[key] for key in sorted(records)], aliases=accepted)
    return content, report


def _close(window: NameWindow, last_seen_on: date, gone_on: date) -> NameWindow:
    return window.model_copy(update={"last_seen_on": last_seen_on, "gone_on": gone_on})


def _validate_listings(listings: list[Listing], previous: dict[int, StockRecord], policy: Policy) -> None:
    ids = Counter(row.id for row in listings)
    codes = Counter((row.market, row.symbol) for row in listings)
    if any(count > 1 for count in ids.values()) or any(count > 1 for count in codes.values()):
        raise RefreshError("CONFLICTING_IDENTITY", "같은 stock_id나 시장·코드가 두 번 이상 왔습니다.")

    for row in listings:
        old = previous.get(row.id)
        # 백엔드는 (market, symbol)마다 ID를 유지한다. 달라졌다면 다른 DB를 읽고 있을 수 있다.
        if old and (old.market, old.symbol) != (row.market, row.symbol):
            raise RefreshError(
                "CONFLICTING_IDENTITY",
                f"stock_id={row.id}의 시장·코드가 바뀌었습니다: "
                f"{old.market}:{old.symbol} → {row.market}:{row.symbol}",
            )

    for market in MARKETS:
        count = sum(row.market == market for row in listings)
        if count < policy.min_per_market:
            raise RefreshError(
                "TOO_FEW_STOCKS", f"{market} {count}건은 최소 기준 {policy.min_per_market}건보다 적습니다."
            )
        before = {r.stock_id for r in previous.values() if r.market == market and r.listed}
        missing = len(before - ids.keys())
        if len(before) >= policy.drop_check_min and missing > len(before) * policy.max_drop_ratio:
            raise RefreshError(
                "SUSPICIOUS_DROP", f"{market} 기존 {len(before)}건 중 {missing}건이 사라졌습니다."
            )


def _accept_aliases(
    aliases: list[ReviewedAlias], records: dict[int, StockRecord], report: dict
) -> list[AliasRecord]:
    accepted: dict[tuple, AliasRecord] = {}
    report.update(excluded_unreviewed=0, unresolved_aliases=[], aliases_on_delisted=[])
    # 입력 순서가 달라도 같은 결과가 나오도록 먼저 정렬한다.
    for entry in sorted(aliases, key=lambda a: (a.stock_id, a.alias, a.source)):
        if not entry.reviewed:
            report["excluded_unreviewed"] += 1
            continue
        alias = normalize("NFC", entry.alias)
        key = search_key(alias)
        if len(key) < 2:
            raise RefreshError("INVALID_ALIASES", f"한 글자 별칭은 쓸 수 없습니다: {alias!r}")
        if entry.valid_from and entry.valid_until and entry.valid_until <= entry.valid_from:
            raise RefreshError("INVALID_ALIASES", f"{alias}: valid_until은 valid_from보다 뒤여야 합니다.")
        record = records.get(entry.stock_id)
        if record is None:
            report["unresolved_aliases"].append({"alias": alias, "stock_id": entry.stock_id})
            continue
        if entry.symbol not in (None, record.symbol) or entry.market not in (None, record.market):
            raise RefreshError(
                "ALIAS_IDENTITY_MISMATCH",
                f"{alias}: stock_id={entry.stock_id}는 {record.market}:{record.symbol}입니다.",
            )
        if not record.listed:
            report["aliases_on_delisted"].append({"alias": alias, "stock_id": entry.stock_id})
        identity = (entry.stock_id, key, entry.kind, entry.valid_from, entry.valid_until, entry.source)
        accepted.setdefault(
            identity,
            AliasRecord(
                stock_id=entry.stock_id,
                alias=alias,
                kind=entry.kind,
                valid_from=entry.valid_from,
                valid_until=entry.valid_until,
                source=entry.source,
            ),
        )
    report["aliases"] = len(accepted)
    return sorted(accepted.values(), key=lambda a: a.model_dump_json())
