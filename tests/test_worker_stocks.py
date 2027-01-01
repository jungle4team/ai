import json
from dataclasses import asdict
from datetime import date
from pathlib import Path

import pytest

from app.document_worker.events import ProcessingError
from app.document_worker.stocks import Match, StockLookup
from app.news.schemas import Candidate
from app.stock_dictionary import DictionaryStore
from app.stock_dictionary.build import Policy, ReviewedAlias, build
from app.stock_dictionary.source import Listing

ROOT = Path(__file__).resolve().parents[1] / "docs/document-pipeline-v1"
CASES = json.loads((ROOT / "stock-lookup.examples.json").read_text(encoding="utf8"))
FIRST_SEEN = date(2026, 12, 30)
NEXT_DAY = date(2026, 12, 31)
ROW = CASES["code_exact"]["listings"][0]


def publish(store, rows, aliases=(), *, observed_on=FIRST_SEEN, baseline=None):
    """목록을 observed_on에 확인한 사전 버전을 만든다. baseline은 직전 버전의 내용과 확인일이다."""
    content, report = build(
        [Listing(**row) for row in rows],
        [ReviewedAlias.model_validate_json(json.dumps(entry)) for entry in aliases],
        observed_on=observed_on,
        baseline=baseline[0] if baseline else None,
        baseline_checked_on=baseline[1] if baseline else None,
        policy=Policy(min_per_market=0),
    )
    with store.writer_lock():
        store.publish(content, observed_at=f"{observed_on}T00:00:00Z", report=report)
    return content


@pytest.fixture
def store(tmp_path):
    return DictionaryStore(tmp_path / "dictionary")


def candidate(name, code=None):
    return Candidate(name=name, corp_code=None, stock_code=code, block_index=0)


@pytest.mark.parametrize("key", CASES)
def test_stock_contract(key, store):
    case = CASES[key]
    if case["listings"] is not None:
        publish(store, case["listings"], case["reviewed_aliases"])
    candidates = [Candidate(**c) for c in case["company_candidates"]]
    lookup, on = StockLookup(store), date.fromisoformat(case["on"])
    if case["expected"]["retry"]:
        with pytest.raises(ProcessingError) as failure:
            lookup.match(candidates, on=on)
        assert failure.value.retryable and failure.value.code == "TEMPORARY_UNAVAILABLE"
    else:
        assert [asdict(m) for m in lookup.match(candidates, on=on)] == case["expected"]["matches"]


def test_candidate_order_is_preserved(store):
    publish(store, [ROW])
    matches = StockLookup(store).match([candidate("가상통신"), candidate("가상전자")], on=FIRST_SEEN)
    assert matches == [Match(0, "NOT_FOUND"), Match(1, "MATCHED", 101, "000001", "KOSPI")]


def test_listed_code_wins_over_unmatched_name_but_unknown_code_does_not(store):
    publish(store, [ROW | {"symbol": "0001A0"}])
    matches = StockLookup(store).match(
        [candidate("가상전자주식회사", "0001A0"), candidate("가상전자", "999999")], on=FIRST_SEEN
    )
    assert matches == [Match(0, "MATCHED", 101, "0001A0", "KOSPI"), Match(1, "NOT_FOUND")]


@pytest.mark.parametrize("code", ["000001", None])
def test_delisted_stock_stays_matched_only_while_it_was_seen(store, code):
    kept = ROW | {"id": 102, "symbol": "000009", "name": "가상통신"}
    before = publish(store, [ROW, kept])
    publish(store, [kept], observed_on=NEXT_DAY, baseline=(before, FIRST_SEEN))
    lookup = StockLookup(store)
    found = [candidate("가상전자", code)]
    assert lookup.match(found, on=FIRST_SEEN) == [Match(0, "MATCHED", 101, "000001", "KOSPI")]
    assert lookup.match(found, on=NEXT_DAY) == [Match(0, "NOT_FOUND")]


@pytest.mark.parametrize("owner, status", [(101, "MATCHED"), (104, "AMBIGUOUS")])
def test_unverified_name_is_compared_when_no_name_is_verified(store, owner, status):
    alias = {"alias": "가상테크", "stock_id": owner, "kind": "FORMER_NAME", "reviewed": True}
    alias |= {"valid_from": None, "valid_until": None, "source": "synthetic-review"}
    publish(store, [ROW, ROW | {"id": 104, "symbol": "000003", "name": "가상통신"}], [alias])
    (match,) = StockLookup(store).match([candidate("가상테크", "000001")], on=FIRST_SEEN)
    assert match.status == status


def test_one_document_reads_one_dictionary_version(store, monkeypatch):
    publish(store, [ROW])
    opened = []
    original = store.open
    monkeypatch.setattr(store, "open", lambda: opened.append(1) or original())
    StockLookup(store).match([candidate("가상전자"), candidate("가상통신")], on=FIRST_SEEN)
    assert len(opened) == 1


def test_damaged_dictionary_is_retried_instead_of_saved_as_not_found(store):
    publish(store, [ROW])
    (version,) = (store.root / "versions").glob("dict-*.json")
    version.write_text("{", encoding="utf-8")
    with pytest.raises(ProcessingError) as failure:
        StockLookup(store).match([candidate("가상전자")], on=FIRST_SEEN)
    assert failure.value.retryable and failure.value.code == "TEMPORARY_UNAVAILABLE"
