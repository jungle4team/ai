"""수집 검증, 버전 교체, 장애 복구."""

import json
import os
from datetime import date

import httpx
import pytest
from conftest import SMALL, alias, stock

from app.stock_dictionary import DictionaryError, DictionaryStore, NotReady, RefreshError
from app.stock_dictionary.build import Policy


def many(count: int, market: str = "KOSPI", first_id: int = 1000) -> list[dict]:
    return [stock(first_id + n, f"{first_id + n:06d}", f"합성{first_id + n}", market) for n in range(count)]


def fail_with(harness, response_or_error, *, market="KOSDAQ", offset=0):
    def override(requested_market, requested_offset):
        if (requested_market, requested_offset) != (market, offset):
            return None
        if isinstance(response_or_error, Exception):
            raise response_or_error
        return response_or_error

    harness.backend.override = override


def published(harness) -> str:
    return harness.refresh().dictionary_version


@pytest.mark.parametrize("count, offsets", [(250, [0, 100, 200]), (200, [0, 100, 200])])
def test_reads_every_page_of_both_markets_twice(harness, count, offsets):
    harness.backend.stocks = many(count) + many(101, "KOSDAQ", 5000)
    result = harness.refresh()
    assert result.report["listed"] == {"KOSPI": count, "KOSDAQ": 101}
    one_pass = [("KOSPI", o) for o in offsets] + [("KOSDAQ", 0), ("KOSDAQ", 100)]
    assert harness.backend.requests == one_pass * 2


def test_lookups_do_not_call_the_api(harness):
    harness.refresh()
    calls = len(harness.backend.requests)
    for _ in range(20):
        dictionary = harness.store.open()
        dictionary.lookup("별빛", on=date(2026, 12, 30))
        dictionary.terms()
    assert len(harness.backend.requests) == calls


@pytest.mark.parametrize(
    "failure, code",
    [
        (httpx.Response(503), "UPSTREAM_ERROR"),
        (httpx.Response(429), "RATE_LIMITED"),
        (httpx.Response(400), "UPSTREAM_REJECTED"),
        (httpx.Response(200, text="{broken"), "INVALID_RESPONSE"),
        (httpx.Response(200, json={"items": []}), "INVALID_RESPONSE"),
        (httpx.Response(200, json={"data": [stock(1, "1", "짧은코드", "KOSDAQ")]}), "INVALID_RESPONSE"),
        (httpx.Response(200, json={"data": [stock("1", "000001", "문자ID", "KOSDAQ")]}), "INVALID_RESPONSE"),
        (httpx.Response(200, json={"data": [stock(1, "000001", "시장다름", "KOSPI")]}), "INVALID_RESPONSE"),
        (httpx.Response(200, json={"data": []}), "EMPTY_MARKET"),
        (httpx.ReadTimeout("synthetic"), "UPSTREAM_UNAVAILABLE"),
    ],
    ids=["503", "429", "400", "broken-json", "no-data", "symbol", "id", "market", "empty", "timeout"],
)
def test_one_market_failure_keeps_previous_version(harness, failure, code):
    version = published(harness)
    harness.backend.stocks.append(stock(110, "000110", "새상장"))  # KOSPI만 성공해도 공개하면 안 된다
    fail_with(harness, failure)
    with pytest.raises(RefreshError) as error:
        harness.refresh("2026-12-31T00:00:00Z")
    assert error.value.code == code
    assert harness.store.open().version == version
    assert harness.store.open().candidates("새상장") == ()
    assert harness.store.last_refresh()["code"] == code


def test_first_failure_is_not_ready_not_an_empty_dictionary(harness):
    fail_with(harness, httpx.Response(503))
    with pytest.raises(RefreshError):
        harness.refresh()
    with pytest.raises(NotReady):
        harness.store.open()
    assert harness.store.last_refresh()["status"] == "FAILED"


def test_transient_errors_are_retried_with_retry_after(harness):
    responses = [httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(502)]
    harness.backend.override = lambda market, offset: responses.pop(0) if responses else None
    harness.refresh()
    assert harness.waits == [3.0, 1.0]


def test_long_retry_after_gives_up_instead_of_hammering(harness):
    fail_with(harness, httpx.Response(429, headers={"Retry-After": "600"}), market="KOSPI")
    with pytest.raises(RefreshError):
        harness.refresh()
    assert len(harness.backend.requests) == 1 and harness.waits == []


def test_repeated_page_is_detected(harness):
    harness.backend.stocks = many(150) + many(1, "KOSDAQ", 5000)
    first_page = httpx.Response(200, json={"data": many(100)})
    fail_with(harness, first_page, market="KOSPI", offset=100)
    with pytest.raises(RefreshError) as error:
        harness.refresh()
    assert error.value.code == "DUPLICATE_ROWS"


def test_row_skipped_between_pages_is_detected_by_second_pass(harness):
    harness.backend.stocks = many(150) + many(1, "KOSDAQ", 5000)

    def remove_after_first_page(market, offset):
        # 첫 페이지를 읽은 뒤 앞쪽 종목이 빠지면 101번째 행이 건너뛰어진다.
        if market == "KOSDAQ" and harness.backend.stocks[0]["id"] == 1000:
            harness.backend.stocks.pop(0)
        return None

    harness.backend.override = remove_after_first_page
    with pytest.raises(RefreshError) as error:
        harness.refresh()
    assert error.value.code == "UNSTABLE_SNAPSHOT"


@pytest.mark.parametrize(
    "extra",
    [stock(101, "000777", "같은ID", "KOSDAQ"), stock(101, "0001A0", "다른정보", "KOSDAQ")],
    ids=["other-code", "same-code"],
)
def test_conflicting_identity_is_rejected(harness, extra):
    harness.backend.stocks.append(extra)
    with pytest.raises(RefreshError) as error:
        harness.refresh()
    assert error.value.code == "CONFLICTING_IDENTITY"


def test_id_pointing_to_another_code_is_rejected(harness):
    version = published(harness)
    harness.backend.stocks[0]["symbol"] = "000206"  # 같은 id가 다른 코드: 다른 DB를 읽는 경우
    with pytest.raises(RefreshError) as error:
        harness.refresh("2026-12-31T00:00:00Z")
    assert error.value.code == "CONFLICTING_IDENTITY"
    assert harness.store.open().version == version


def test_default_minimum_rejects_a_partial_first_load(harness):
    with pytest.raises(RefreshError) as error:
        harness.refresh(policy=Policy())
    assert error.value.code == "TOO_FEW_STOCKS"


def test_large_drop_keeps_previous_but_small_drop_passes(harness):
    harness.backend.stocks = many(200) + many(1, "KOSDAQ", 5000)
    version = published(harness)
    removed, harness.backend.stocks = harness.backend.stocks[:21], harness.backend.stocks[21:]
    with pytest.raises(RefreshError) as error:
        harness.refresh("2026-12-31T00:00:00Z")
    assert error.value.code == "SUSPICIOUS_DROP"
    assert harness.store.open().version == version

    harness.backend.stocks = removed[:1] + harness.backend.stocks  # 200건 중 20건(10%)은 허용
    assert len(harness.refresh("2026-12-31T00:00:00Z").report["delisted"]) == 20


def test_opened_dictionary_does_not_change_during_publish(harness):
    old = published(harness)
    document_view = harness.store.open()  # 문서 처리 시작
    harness.aliases.append(alias("새별칭", 101))
    new = harness.refresh("2026-12-31T00:00:00Z").dictionary_version
    assert new != old
    assert document_view.version == old and document_view.candidates("새별칭") == ()
    assert harness.store.open().version == new
    assert harness.store.open(old).candidates("새별칭") == ()


def test_unchanged_input_does_not_create_a_version(harness):
    version = published(harness)
    result = harness.refresh("2026-12-31T00:00:00Z")
    assert (result.dictionary_version, result.changed) == (version, False)
    pointer = harness.store.pointer()
    assert pointer["checked_at"] == "2026-12-31T00:00:00Z"
    assert pointer["activated_at"] == "2026-12-30T00:00:00Z"
    assert len(harness.store.versions()) == 1


def test_restart_and_rollback(harness):
    first = published(harness)
    harness.aliases.append(alias("새별칭", 101))
    second = harness.refresh("2026-12-31T00:00:00Z").dictionary_version
    restarted = DictionaryStore(harness.store.root)
    assert restarted.open().version == second
    assert restarted.activate() == first
    assert DictionaryStore(harness.store.root).open().version == first
    assert restarted.activate(second) == second


def test_damaged_active_version_falls_back_to_previous(harness):
    first = published(harness)
    harness.aliases.append(alias("새별칭", 101))
    second = harness.refresh("2026-12-31T00:00:00Z").dictionary_version
    path = harness.store.root / "versions" / f"{second}.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["content"]["aliases"] = []
    path.write_text(json.dumps(document), encoding="utf-8")

    restarted = DictionaryStore(harness.store.root)
    assert restarted.open().version == first
    with pytest.raises(DictionaryError) as error:
        restarted.open(second)  # 버전을 지정하면 다른 것으로 바꿔 주지 않는다
    assert error.value.code == "CORRUPTED"
    assert {v.get("error") for v in restarted.versions()} == {None, "CORRUPTED"}
    with pytest.raises(DictionaryError):
        harness.refresh("2027-01-01T00:00:00Z")  # 이력을 잃은 채 새로 만들지 않는다
    restarted.activate(first)
    assert harness.refresh("2027-01-01T00:00:00Z").dictionary_version == second  # 같은 내용으로 파일 복구
    assert DictionaryStore(harness.store.root).open(second).version == second


def test_fallback_never_returns_a_version_that_was_rolled_back(harness):
    first = published(harness)
    harness.aliases.append(alias("잘못된별칭", 101))
    harness.refresh("2026-12-31T00:00:00Z")
    harness.store.activate(first)
    (harness.store.root / "versions" / f"{first}.json").write_text("{", encoding="utf-8")
    with pytest.raises(DictionaryError) as error:
        DictionaryStore(harness.store.root).open()
    assert error.value.code == "CORRUPTED"


def test_damaged_pointer_can_be_rewritten(harness):
    version = published(harness)
    (harness.store.root / "active.json").write_text("{", encoding="utf-8")
    with pytest.raises(DictionaryError):
        harness.store.open()
    harness.store.activate(version)
    assert harness.store.open().version == version


@pytest.mark.parametrize("version", ["../active", "dict-../../x", "dict-0000000000000000"])
def test_unknown_or_unsafe_version(harness, version):
    harness.refresh()
    with pytest.raises(DictionaryError) as error:
        harness.store.open(version)
    assert error.value.code == "UNKNOWN_VERSION"


def test_only_one_writer_at_a_time(harness):
    harness.refresh()
    with harness.store.writer_lock():
        with pytest.raises(RefreshError) as error:
            harness.refresh()
        assert error.value.code == "REFRESH_IN_PROGRESS"
        assert harness.store.open()  # 조회는 막지 않는다


def test_failed_write_leaves_previous_version(harness, monkeypatch):
    version = published(harness)
    harness.aliases.append(alias("새별칭", 101))
    real_replace = os.replace

    def disk_full(source, target):
        if str(target).endswith("active.json"):
            raise OSError("synthetic disk full")
        real_replace(source, target)

    monkeypatch.setattr("app.stock_dictionary.store.os.replace", disk_full)
    with pytest.raises(OSError):
        harness.refresh("2026-12-31T00:00:00Z", SMALL)
    assert DictionaryStore(harness.store.root).open().version == version
    assert list(harness.store.root.rglob(".tmp-*")) == []


def test_older_snapshot_is_rejected(harness):
    published(harness)
    with pytest.raises(RefreshError) as error:
        harness.refresh("2026-12-29T00:00:00Z")
    assert error.value.code == "STALE_SNAPSHOT"
