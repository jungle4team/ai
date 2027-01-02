"""조회 규약: 정규화, 동명 후보, 유효 기간, 이름 이력."""

import json
from datetime import date

import pytest
from conftest import SYNTHETIC, alias, stock

from app.stock_dictionary import RefreshError, business_date, fold, search_key

ON = date(2026, 12, 30)


def ids(candidates) -> list[int]:
    return [candidate.stock_id for candidate in candidates]


@pytest.mark.parametrize("case", SYNTHETIC["lookup_cases"], ids=lambda c: c["query"])
def test_shared_lookup_cases(harness, case):
    harness.refresh()
    result = harness.store.open().lookup(case["query"], on=date.fromisoformat(case["on_date"]))
    assert ids(result.candidates) == case["expected_stock_ids"]
    assert result.unverified == ()


def test_outcomes_distinguish_empty_single_multiple_and_unverified(harness):
    harness.refresh()
    dictionary = harness.store.open()
    assert dictionary.lookup("없는기업", on=ON).outcome == "EMPTY"
    assert dictionary.lookup("가상엔솔", on=ON).outcome == "SINGLE"
    assert dictionary.lookup("별빛", on=ON).outcome == "MULTIPLE"
    for day in (date(2026, 12, 29), date(2025, 12, 30)):
        result = dictionary.lookup("가상에너지솔루션", on=day)
        assert result.outcome == "SINGLE" and ids(result.candidates) == [101]
    past = dictionary.lookup("가상에너지솔루션", on=date(2025, 12, 29))
    assert past.outcome == "UNVERIFIED"
    assert past.candidates == () and ids(past.unverified) == [101]


def test_identifiers_and_evidence_are_preserved(harness):
    harness.refresh()
    (found,) = harness.store.open().lookup(" 가상 엔솔 ", on=ON).candidates
    assert (found.symbol, found.market, found.canonical_name) == ("0001A0", "KOSPI", "가상에너지솔루션")
    (evidence,) = found.evidence
    assert (evidence.surface, evidence.kind, evidence.source) == ("가상엔솔", "ALIAS", "synthetic-review")


def test_same_official_name_in_two_markets_keeps_both(harness):
    harness.backend.stocks.append(stock(104, "000904", "예시전자", "KOSDAQ"))
    harness.refresh()
    result = harness.store.open().lookup("예시전자", on=ON)
    assert [(c.stock_id, c.market) for c in result.candidates] == [(102, "KOSPI"), (104, "KOSDAQ")]
    assert result.outcome == "MULTIPLE"


def test_former_name_period_includes_start_and_excludes_end(harness):
    harness.refresh()
    dictionary = harness.store.open()
    assert dictionary.lookup("가상운수", on=date(2022, 12, 31)).outcome == "EMPTY"
    assert ids(dictionary.lookup("가상운수", on=date(2023, 1, 1)).candidates) == [103]
    assert ids(dictionary.lookup("가상운수", on=date(2024, 12, 31)).candidates) == [103]
    assert dictionary.lookup("가상운수", on=date(2025, 1, 1)).outcome == "EMPTY"
    # 탐색기는 지난 이름도 찾아야 하므로 날짜로 거르지 않는다.
    assert "가상운수" in dictionary.terms()
    assert ids(dictionary.candidates("가상운수")) == [103]


def test_unknown_period_bounds_are_not_treated_as_forever(harness):
    harness.aliases = [
        alias("시작미상", 101, valid_from=None),
        alias("끝미상옛이름", 102, kind="FORMER_NAME", valid_until=None),
    ]
    harness.refresh()
    dictionary = harness.store.open()
    assert dictionary.lookup("시작미상", on=ON).outcome == "UNVERIFIED"
    assert dictionary.lookup("끝미상옛이름", on=ON).outcome == "UNVERIFIED"


def test_unreviewed_and_duplicate_aliases(harness):
    harness.aliases += [alias("미검수", 101, reviewed=False), alias("가상 엔솔", 101)]
    result = harness.refresh()
    dictionary = harness.store.open()
    assert dictionary.candidates("미검수") == ()
    assert result.report["excluded_unreviewed"] == 1
    assert result.report["aliases"] == 4  # 띄어쓰기만 다른 같은 별칭은 하나
    assert len(dictionary.candidates("가상엔솔")[0].evidence) == 1


def test_rename_keeps_observed_history_and_reports_it(harness):
    harness.refresh("2026-12-01T00:00:00Z")
    harness.refresh("2026-12-10T00:00:00Z")
    harness.backend.stocks[0]["name"] = "새예시전자"  # id 102
    result = harness.refresh("2026-12-20T00:00:00Z")
    assert result.report["renamed"] == [
        {"stock_id": 102, "symbol": "000205", "from": "예시전자", "to": "새예시전자"}
    ]
    dictionary = harness.store.open()
    assert ids(dictionary.lookup("예시전자", on=date(2026, 12, 10)).candidates) == [102]
    assert dictionary.lookup("예시전자", on=date(2026, 12, 15)).outcome == "UNVERIFIED"  # 바뀐 날을 모른다
    assert dictionary.lookup("예시전자", on=date(2026, 12, 20)).outcome == "EMPTY"
    old = dictionary.candidates("예시전자")[0]
    assert old.canonical_name == "새예시전자" and old.evidence[0].kind == "PAST_OFFICIAL_NAME"
    assert dictionary.lookup("새예시전자", on=date(2026, 12, 19)).outcome == "UNVERIFIED"
    assert dictionary.lookup("새예시전자", on=date(2026, 12, 20)).outcome == "SINGLE"


def test_reviewed_former_name_overrides_observed_window(harness):
    harness.refresh("2026-12-01T00:00:00Z")
    harness.backend.stocks[0]["name"] = "새예시전자"
    harness.aliases.append(alias("예시전자", 102, kind="FORMER_NAME", valid_until="2026-12-05"))
    harness.refresh("2026-12-20T00:00:00Z")
    dictionary = harness.store.open()
    assert ids(dictionary.lookup("예시전자", on=date(2026, 12, 4)).candidates) == [102]
    assert dictionary.lookup("예시전자", on=date(2026, 12, 5)).outcome == "EMPTY"


def test_delisted_stock_keeps_past_evidence_and_relisting_works(harness):
    harness.backend.stocks.append(stock(104, "000999", "남는회사", "KOSDAQ"))
    harness.refresh("2026-12-01T00:00:00Z")
    removed = harness.backend.stocks.pop(2)  # 모형모빌리티(103)
    result = harness.refresh("2026-12-10T00:00:00Z")
    assert [row["stock_id"] for row in result.report["delisted"]] == [103]
    assert {row["stock_id"] for row in result.report["aliases_on_delisted"]} == {103}
    dictionary = harness.store.open()

    on_listed = dictionary.lookup("모형모빌리티", on=date(2026, 12, 1))
    assert ids(on_listed.candidates) == [103] and not on_listed.candidates[0].listed
    assert dictionary.lookup("모형모빌리티", on=date(2026, 12, 10)).outcome == "EMPTY"
    # 열린 별칭도 사라진 뒤에는 확정하지 않고, 검수한 과거 사명은 그대로 남는다.
    assert ids(dictionary.lookup("별빛", on=date(2026, 12, 10)).candidates) == [102]
    assert ids(dictionary.lookup("가상운수", on=date(2024, 6, 1)).candidates) == [103]

    harness.backend.stocks.append(removed)
    harness.refresh("2026-12-20T00:00:00Z")
    relisted = harness.store.open()
    assert ids(relisted.lookup("모형모빌리티", on=date(2026, 12, 20)).candidates) == [103]
    assert ids(relisted.lookup("모형모빌리티", on=date(2026, 12, 1)).candidates) == [103]
    # 다시 보이기 전 공백 구간은 확정하지 않는다.
    assert relisted.lookup("모형모빌리티", on=date(2026, 12, 15)).outcome == "UNVERIFIED"


def test_alias_for_never_observed_stock_is_reported_not_guessed(harness):
    harness.aliases.append(alias("유령회사", 999))
    result = harness.refresh()
    assert result.report["unresolved_aliases"] == [{"alias": "유령회사", "stock_id": 999}]
    assert harness.store.open().candidates("유령회사") == ()


@pytest.mark.parametrize(
    "bad, code",
    [
        (alias("다른회사", 101, symbol="999999"), "ALIAS_IDENTITY_MISMATCH"),
        (alias("다른시장", 101, market="KOSDAQ"), "ALIAS_IDENTITY_MISMATCH"),
        (alias("거꾸로", 101, valid_until="2025-01-01"), "INVALID_ALIASES"),
        (alias("가", 101), "INVALID_ALIASES"),
        (alias("출처없음", 101, source=""), "INVALID_ALIASES"),
        (alias("오타", 101, valid_untill="2027-01-01"), "INVALID_ALIASES"),
        (alias("문자ID", "101"), "INVALID_ALIASES"),
    ],
    ids=lambda value: value if isinstance(value, str) else value["alias"],
)
def test_bad_alias_input_holds_the_build(harness, bad, code):
    harness.aliases.append(bad)
    with pytest.raises(RefreshError) as error:
        harness.refresh()
    assert error.value.code == code
    assert harness.store.pointer() is None


def test_alias_pin_that_matches_is_accepted(harness):
    harness.aliases.append(alias("고정별칭", 101, symbol="0001A0", market="KOSPI"))
    harness.refresh()
    assert ids(harness.store.open().candidates("고정별칭")) == [101]


def test_fold_maps_matches_back_to_original_positions():
    text = "가상 에너지 솔루션과 s&t가 협력했다."
    folded = fold(text)
    for name, surface in (("가상에너지솔루션", "가상 에너지 솔루션"), ("S&T", "s&t")):
        start = folded.key.index(search_key(name))
        original = folded.span(start, start + len(search_key(name)))
        assert text[slice(*original)] == surface
    assert search_key("s&t") != search_key("ST")  # 기호는 지우지 않는다


def test_overlapping_names_are_separate_terms(harness):
    harness.backend.stocks.append(stock(105, "000207", "예시전자우", stock_type="PREFERRED"))
    harness.refresh()
    dictionary = harness.store.open()
    key = fold("예시전자우 배당").key
    assert [term for term in dictionary.terms() if key.startswith(term)] == ["예시전자", "예시전자우"]


def test_fold_requires_nfc():
    with pytest.raises(ValueError):
        fold("\u1100\u1161")  # 자모로 풀린 '가'
    assert search_key("\u1100\u1161") == "\uac00"  # 이름은 NFC로 합친다


def test_business_date_is_korean_date():
    assert business_date("2026-12-30T14:59:59Z") == date(2026, 12, 30)
    assert business_date("2026-12-30T15:00:00Z") == date(2026, 12, 31)
    with pytest.raises(ValueError):
        business_date("2026-12-30T15:00:00")


def test_same_input_gives_same_version_regardless_of_order(harness, tmp_path):
    first = harness.refresh().dictionary_version
    harness.backend.stocks.reverse()
    harness.aliases.reverse()
    assert harness.refresh().dictionary_version == first
    document = json.loads((harness.store.root / "versions" / f"{first}.json").read_text(encoding="utf-8"))
    assert document["observed_at"] == "2026-12-30T00:00:00Z"


def test_symbol_lookup_follows_the_dates_the_stock_was_seen(harness):
    harness.refresh()
    dictionary = harness.store.open()
    (found,) = dictionary.lookup_symbol("0001A0", on=ON).candidates
    assert (found.stock_id, found.canonical_name) == (101, "가상에너지솔루션")
    assert dictionary.lookup_symbol("999999", on=ON).outcome == "EMPTY"
    for day in (date(2026, 12, 29), date(2020, 1, 1)):
        assert dictionary.lookup_symbol("0001A0", on=day).outcome == "SINGLE"


def test_symbol_lookup_keeps_the_id_across_a_rename(harness):
    harness.refresh()
    next(s for s in harness.backend.stocks if s["id"] == 101)["name"] = "가상에너지"
    harness.refresh("2026-12-31T00:00:00Z")
    dictionary = harness.store.open()
    before = date(2026, 12, 29)
    assert dictionary.lookup("가상에너지솔루션", on=before).outcome == "SINGLE"
    assert dictionary.lookup("가상에너지", on=before).outcome == "UNVERIFIED"
    assert dictionary.lookup_symbol("0001A0", on=before).outcome == "SINGLE"
    for day in (date(2026, 12, 30), date(2026, 12, 31)):
        assert ids(dictionary.lookup_symbol("0001A0", on=day).candidates) == [101]


def test_later_listing_extends_only_the_symbol(harness):
    harness.refresh()
    harness.backend.stocks.append(stock(104, "000904", "신규전자", "KOSDAQ"))
    harness.refresh("2026-12-31T00:00:00Z")
    dictionary = harness.store.open()
    for day in (date(2026, 12, 29), ON):
        assert dictionary.lookup("신규전자", on=day).outcome == "UNVERIFIED"
        assert dictionary.lookup_symbol("000904", on=day).outcome == "SINGLE"


@pytest.mark.parametrize("until, expected", [("2026-12-29", "SINGLE"), (None, "UNVERIFIED")])
def test_former_name_limits_only_earlier_official_name(harness, until, expected):
    harness.aliases.append(alias("옛전자", 102, kind="FORMER_NAME", valid_until=until))
    harness.refresh()
    dictionary = harness.store.open()
    before = date(2026, 12, 28)
    assert dictionary.lookup("예시전자", on=before).outcome == "UNVERIFIED"
    assert dictionary.lookup_symbol("000205", on=before).outcome == "SINGLE"
    assert dictionary.lookup("예시전자", on=date(2026, 12, 29)).outcome == expected
    assert dictionary.lookup("예시전자", on=ON).outcome == "SINGLE"


def test_same_search_key_does_not_block_earlier_name(harness):
    harness.aliases.append(alias("예시 전자", 102, kind="FORMER_NAME", valid_until=None))
    harness.refresh()
    assert harness.store.open().lookup("예시전자", on=date(2026, 12, 29)).outcome == "SINGLE"
