import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import psycopg
import pytest
from confluent_kafka import KafkaException

from app.document_worker import processor
from app.document_worker.events import Collected, ProcessingError
from app.document_worker.processor import Processor
from app.document_worker.stocks import StockLookup
from app.document_worker.store import Store
from app.news.company_matcher import MATCH_RULE
from app.stock_dictionary import DictionaryStore
from app.stock_dictionary.build import Policy, ReviewedAlias, build
from app.stock_dictionary.source import Listing

DOCS = Path("docs/document-pipeline-v1")
CASES = json.loads((DOCS / "examples.json").read_text())
FAILURE = CASES["failure"]["dlt"]
INITIAL = CASES["news_initial"]
LIVE = CASES["news_live"]
LOOKUPS = json.loads((DOCS / "stock-lookup.examples.json").read_text())
LISTING = LOOKUPS["code_exact"]["listings"][0]
# 사전이 이 종목을 처음 확인한 날.
FIRST_SEEN = date(2026, 12, 30)


def record(case=INITIAL, *, replay=None):
    msg = Mock()
    mode = case["collected"]["processing_mode"].lower()
    msg.topic.return_value = f"dlt.normalize.{mode}" if replay else f"documents.collected.{mode}"
    msg.key.return_value = case["key"].encode()
    msg.partition.return_value = 1
    msg.offset.return_value = 42
    msg.value.return_value = json.dumps(replay or case["collected"]).encode()
    return msg


@pytest.fixture
def inputs(monkeypatch):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(DOCS / "dart"))
    raw = {v["key"]: v["request"]["input"] for k, v in CASES.items() if k != "failure"}
    monkeypatch.setattr(processor, "read_input", lambda dsn, event: raw[event.key])
    return raw


@pytest.fixture
def dictionary(tmp_path):
    return DictionaryStore(tmp_path / "dictionary")


def publish(dictionary, listings=(LISTING,), aliases=(), *, observed_on=FIRST_SEEN):
    content, report = build(
        [Listing(**listing) for listing in listings],
        list(aliases),
        observed_on=observed_on,
        baseline=None,
        baseline_checked_on=None,
        policy=Policy(min_per_market=0),
    )
    with dictionary.writer_lock():
        dictionary.publish(content, observed_at=f"{observed_on}T00:00:00Z", report=report)


@pytest.mark.parametrize("corrupted", [False, True], ids=["not_ready", "corrupted"])
@pytest.mark.parametrize(
    "observed_on, expected", [(FIRST_SEEN, "MATCHED"), (date(2027, 12, 28), "AMBIGUOUS")]
)
def test_dictionary_outage_to_dlt_and_replay(
    inputs, dictionary, monkeypatch, corrupted, observed_on, expected
):
    if corrupted:
        publish(dictionary, observed_on=observed_on)
        for path in (dictionary.root / "versions").glob("*.json"):
            path.write_text("{")
    waits = []
    store = Mock()
    store.completed.return_value = False
    store.save.return_value = True
    send = Mock()
    monkeypatch.setattr(processor, "timestamp", lambda: FAILURE["failed_at"])
    job = Processor("", store, StockLookup(dictionary), send, waits.append)
    job.handle(record())
    assert waits == [1, 2, 4]
    store.save.assert_not_called()
    dlt = send.call_args.args[-1]
    send.assert_called_once_with("dlt.normalize.backfill", INITIAL["key"], dlt)
    expected_error = FAILURE["error"] | {"message": "종목 사전을 열 수 없습니다."}
    assert dlt == FAILURE | {"error": expected_error}
    with pytest.raises(ProcessingError):
        job.handle(record(replay=dlt), replay=True)
    assert send.call_count == 1
    publish(dictionary, observed_on=observed_on)
    job.handle(record(replay=dlt), replay=True)
    saved, raw, result, matches = store.save.call_args.args
    assert saved.model_dump() == INITIAL["collected"]
    assert raw == INITIAL["request"]["input"]
    assert result.model_dump() == INITIAL["response"]
    assert matches[0].status == expected
    assert store.save.call_args.kwargs == {"matched_by": (dictionary.open().version, MATCH_RULE)}


@pytest.mark.parametrize(
    ("published_at", "receipt_date", "day"),
    [
        ("2026-12-29T14:59:59Z", None, date(2026, 12, 29)),
        ("2026-12-29T15:00:00Z", None, date(2026, 12, 30)),
        (None, "2026-12-28", date(2026, 12, 28)),
    ],
)
def test_published_on_is_the_korean_date(published_at, receipt_date, day):
    assert processor.published_on({"published_at": published_at, "receipt_date": receipt_date}) == day


def test_retry_after_and_temporary_file_error(inputs, dictionary, monkeypatch):
    publish(dictionary)
    waits = []
    normalize = Mock(
        side_effect=[
            OSError(),
            ProcessingError("TEMPORARY_UNAVAILABLE", "지연", retryable=True, retry_after=8),
            processor.normalize(Collected.model_validate(LIVE["collected"]), inputs[LIVE["key"]]),
        ]
    )
    monkeypatch.setattr(processor, "normalize", normalize)
    store = Mock()
    store.completed.return_value = False
    store.save.return_value = True
    Processor("", store, StockLookup(dictionary), Mock(), waits.append).handle(record(LIVE))
    assert normalize.call_count == 3 and waits == [1, 8]
    assert store.save.call_args.args[-1][0].symbol == "000001"


@pytest.mark.parametrize(
    "broken",
    [{"content": "<p>&#" + "1" * 5000 + ";다.</p>"}, {"published_at": "9999-12-31T23:00:00Z"}],
    ids=["content", "published_at"],
)
def test_propagate_dlt_failure_without_retrying_invalid_input(inputs, broken):
    inputs[INITIAL["key"]] = inputs[INITIAL["key"]] | broken
    store = Mock()
    store.completed.return_value = False
    send = Mock(side_effect=KafkaException())
    job = Processor("", store, Mock(), send, pytest.fail)
    with pytest.raises(KafkaException):
        job.handle(record())
    dlt = send.call_args.args[-1]
    assert dlt["attempts"] == 1 and dlt["error"]["code"] == "INVALID_INPUT"
    store.save.assert_not_called()


def test_bad_envelope_stays_uncommitted_and_private(caplog):
    msg = record()
    msg.value.return_value = b'{"private":"do-not-log"}'
    with pytest.raises(ValueError, match="invalid Kafka"):
        Processor("", Mock(), Mock(), Mock()).handle(msg)
    assert "do-not-log" not in caplog.text and "partition=1 offset=42" in caplog.text


def test_backlog_cannot_take_realtime_capacity(inputs, dictionary):
    publish(dictionary)
    slow, release = Event(), Event()

    def blocked(candidates, *, on, dictionary):
        slow.set()
        assert release.wait(timeout=5)
        return []

    with ThreadPoolExecutor(1) as history, ThreadPoolExecutor(1) as realtime:
        store = Mock()
        store.completed.return_value = False
        store.save.return_value = True
        old = Processor("", store, Mock(match=blocked, matcher=StockLookup(dictionary).matcher), Mock())
        new = Processor("", store, StockLookup(dictionary), Mock())
        waiting = [history.submit(old.handle, record()) for _ in range(4)]
        try:
            assert slow.wait(timeout=3)
            realtime.submit(new.handle, record(LIVE)).result(timeout=2)
            assert not any(f.done() for f in waiting)
        finally:
            release.set()
        for f in waiting:
            f.result()


def test_synthetic_corpus_and_correction(worker_dsn, inputs, dictionary, monkeypatch):
    publish(dictionary)
    evidence = Mock(wraps=processor.block_text)
    monkeypatch.setattr(processor, "block_text", evidence)
    opened = Mock(wraps=dictionary.open)
    monkeypatch.setattr(dictionary, "open", opened)
    job = Processor("", Store(worker_dsn), StockLookup(dictionary), pytest.fail)
    for i in range(100):
        event = Collected.model_validate(LIVE["collected"])
        event.event_id = str(uuid4())
        event.raw_ref.document_id = str(1000 + i)
        event.raw_ref.source = "PUBLISHER" if i % 2 == 0 else "NAVER"
        raw = LIVE["request"]["input"]
        inputs[event.key] = raw | {"content": " " * i + raw["content"], "publisher": f"매체{i}"}
        assert job.process(event)
    assert evidence.call_count == 1
    for name in ("dart_original", "dart_correction"):
        for _ in range(10):
            job.handle(record(CASES[name]))
    assert opened.call_count == 102  # 같은 문서를 다시 받으면 대조하지 않는다.
    with psycopg.connect(worker_dsn) as db:
        rows = db.execute(
            "SELECT source, document_id, result, publisher FROM ai.normalized_documents"
        ).fetchall()
        assert len(rows) == 102
        for src, doc_id, result, publisher in rows:
            if src == "DART":
                assert publisher == "OpenDART"
                case = CASES["dart_correction" if doc_id.endswith("2") else "dart_original"]
                assert result == case["response"]
            else:
                assert publisher == inputs[f"{src}:{doc_id}"]["publisher"]
                for block, expected in zip(result["blocks"], LIVE["response"]["blocks"], strict=True):
                    assert block["text"] == expected["text"]
                    start, end = block["locator"]["start"], block["locator"]["end"]
                    assert inputs[f"{src}:{doc_id}"]["content"][start:end] == block["text"]
        # 12/30 뉴스와 12/28·29 종목 코드가 있는 공시 모두 확정한다.
        statuses = db.execute("SELECT status, count(*) FROM ai.document_company_matches GROUP BY status")
        assert sorted(statuses.fetchall()) == [("MATCHED", 102)]
        assert db.execute("SELECT count(*) FROM ai.document_outbox").fetchone() == (102,)
        # 뉴스만 새 규칙 버전과 후보를 찾은 사전·규칙을 남긴다.
        versions = db.execute(
            """SELECT document_type, normalizer_version, dictionary_version, match_rule, count(*)
               FROM ai.normalized_documents GROUP BY 1, 2, 3, 4 ORDER BY 1"""
        ).fetchall()
        assert versions == [
            ("DISCLOSURE", "norm-1", None, None, 2),
            ("NEWS", "norm-3", dictionary.open().version, MATCH_RULE, 100),
        ]


def test_worker_matches_names_and_aliases_in_the_dictionary(worker_dsn, inputs, dictionary):
    names = [("000660", "SK하이닉스"), ("034730", "SK"), ("373220", "LG에너지솔루션")]
    listings = [
        {"id": number, "symbol": symbol, "name": name, "market": "KOSPI", "stockType": "COMMON"}
        for number, (symbol, name) in enumerate(names, start=1)
    ]
    alias = ReviewedAlias(
        alias="LG엔솔",
        stock_id=3,
        kind="ALIAS",
        valid_from=date(2026, 1, 1),
        valid_until=None,
        source="synthetic-review",
        reviewed=True,
    )
    publish(dictionary, listings, [alias])
    # 접미사 규칙이 놓치던 이름·별칭이고, 반대로 "첨단산업"처럼 사전에 없는 말은 후보가 아니다.
    content = "<p>SK 하이닉스인가를 두고 첨단산업 업계와 LG엔솔이 협의했다.</p>"
    inputs[LIVE["key"]] = LIVE["request"]["input"] | {"content": content}
    Processor("", Store(worker_dsn), StockLookup(dictionary), pytest.fail, pytest.fail).handle(record(LIVE))
    with psycopg.connect(worker_dsn) as db:
        rows = db.execute(
            """SELECT d.result -> 'company_candidates' -> m.candidate_index ->> 'name', m.status, m.symbol
               FROM ai.document_company_matches m JOIN ai.normalized_documents d USING (normalized_id)
               ORDER BY m.candidate_index"""
        ).fetchall()
    assert rows == [("SK 하이닉스", "MATCHED", "000660"), ("LG엔솔", "MATCHED", "373220")]


@pytest.mark.parametrize(
    "change",
    [{"stage": "analyze"}, {"offset": "01"}, {"schema_version": 2}, {"stage": None}],
)
def test_invalid_replay_never_starts_work(change):
    job = Processor("", Mock(), Mock(), Mock())
    with pytest.raises(ValueError):
        job.handle(record(replay=FAILURE | change), replay=True)
    job.store.completed.assert_not_called()
    job.send.assert_not_called()


def test_contract_failure_replay_is_scoped_to_normalize(inputs):
    store = Mock()
    store.completed.return_value = True
    stocks, send = Mock(), Mock()
    Processor("", store, stocks, send).handle(record(replay=FAILURE), replay=True)
    store.completed.assert_called_once_with(Collected.model_validate(INITIAL["collected"]))
    stocks.match.assert_not_called()
    store.save.assert_not_called()
    send.assert_not_called()


def test_unreadable_title_goes_to_dlt(worker_dsn, inputs, dictionary):
    publish(dictionary)
    # 파이썬은 4300자리가 넘는 수를 바꾸지 않아, 제목의 문자 참조를 풀다가 ValueError가 난다.
    inputs[LIVE["key"]] = LIVE["request"]["input"] | {"title": "속보 &#" + "1" * 4301 + ";"}
    send = Mock()
    Processor("", Store(worker_dsn), StockLookup(dictionary), send, pytest.fail).handle(record(LIVE))
    topic, key, dlt = send.call_args.args
    assert (topic, key, dlt["error"]["code"]) == ("dlt.normalize.realtime", LIVE["key"], "INVALID_INPUT")
    with psycopg.connect(worker_dsn) as db:
        assert db.execute("SELECT count(*) FROM ai.document_work").fetchone() == (0,)
