"""갱신 한 번: 수집 → 검증 → 새 버전 공개. 기사 처리와 따로 실행한다."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .build import Policy, build, load_aliases
from .errors import DictionaryError, RefreshError
from .source import Listing, fetch_listings
from .store import DictionaryStore, utc_text
from .text import business_date


@dataclass(frozen=True)
class RefreshResult:
    dictionary_version: str
    changed: bool  # False면 목록과 별칭이 활성 버전과 같았다
    report: dict


def refresh(
    store: DictionaryStore,
    client: httpx.Client,
    alias_path: Path,
    *,
    observed_at: datetime | None = None,
    policy: Policy | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> RefreshResult:
    """실패하면 활성 버전을 그대로 두고 원인을 기록한 뒤 DictionaryError를 던진다."""
    observed_at = observed_at or datetime.now(UTC)
    at = utc_text(observed_at)
    with store.writer_lock():
        try:
            aliases = load_aliases(alias_path)
            listings = _stable_listings(client, sleep)
            pointer = store.pointer()
            if pointer and observed_at < datetime.fromisoformat(pointer["checked_at"]):
                raise RefreshError("STALE_SNAPSHOT", "활성 버전보다 과거 시각의 목록입니다.")
            content, report = build(
                listings,
                aliases,
                observed_on=business_date(observed_at),
                baseline=store.content(pointer["version"]) if pointer else None,
                baseline_checked_on=business_date(pointer["checked_at"]) if pointer else None,
                policy=policy or Policy(),
            )
            version, changed = store.publish(content, observed_at=at, report=report)
        except DictionaryError as error:
            store.record_refresh({"status": "FAILED", "code": error.code, "message": error.message, "at": at})
            raise
        status = "PUBLISHED" if changed else "UNCHANGED"
        store.record_refresh({"status": status, "dictionary_version": version, "at": at})
    return RefreshResult(version, changed, report)


def _stable_listings(client: httpx.Client, sleep) -> list[Listing]:
    """API에 스냅샷 토큰이 없어서 전체를 두 번 읽고 같을 때만 쓴다.

    페이지 사이에 앞쪽 종목이 빠지면 한 행이 조용히 건너뛰어지는데, 중복 검사로는 알 수 없다.
    """
    first = fetch_listings(client, sleep=sleep)
    second = fetch_listings(client, sleep=sleep)
    if {row.model_dump_json() for row in first} != {row.model_dump_json() for row in second}:
        raise RefreshError("UNSTABLE_SNAPSHOT", "두 번 읽은 종목 목록이 다릅니다. 잠시 뒤 다시 실행하세요.")
    return first
