import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import httpx
import psycopg
import pytest
from confluent_kafka import KafkaException

from app.document_worker import processor
from app.document_worker.events import Collected, ProcessingError
from app.document_worker.processor import Processor
from app.document_worker.stocks import StockLookup
from app.document_worker.store import Store

DOCS = Path("docs/document-pipeline-v1")
CASES = json.loads((DOCS / "examples.json").read_text())
FAILURE = CASES["failure"]["dlt"]
INITIAL = CASES["news_initial"]
LIVE = CASES["news_live"]
STOCK = json.loads((DOCS / "stock-lookup.examples.json").read_text())["code_exact"]["body"]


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


def test_stock_outage_to_dlt_and_replay(inputs, monkeypatch):
    waits = []
    store = Mock()
    store.completed.return_value = False
    store.save.return_value = True
    send = Mock()
    response = Mock(return_value=httpx.Response(503))
    monkeypatch.setattr(processor, "timestamp", lambda: FAILURE["failed_at"])
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(response)) as client:
        job = Processor("", store, StockLookup(client, 1), send, waits.append)
        job.handle(record())
        assert response.call_count == 4 and waits == [1, 2, 4]
        store.save.assert_not_called()
        dlt = send.call_args.args[-1]
        send.assert_called_once_with("dlt.normalize.backfill", INITIAL["key"], dlt)
        expected_error = FAILURE["error"] | {"message": "종목 검색 일시 장애 (HTTP 503)"}
        assert dlt == FAILURE | {"error": expected_error}
        with pytest.raises(ProcessingError):
            job.handle(record(replay=dlt), replay=True)
        assert send.call_count == 1
        response.return_value = httpx.Response(200, json=STOCK)
        job.handle(record(replay=dlt), replay=True)
        saved, result, matches = store.save.call_args.args
        assert saved.model_dump() == INITIAL["collected"]
        assert result.model_dump() == INITIAL["response"]
        assert matches[0].status == "AMBIGUOUS"


def test_retry_after_and_temporary_file_error(inputs, monkeypatch):
    waits = []
    normalize = Mock(
        side_effect=[
            OSError(),
            processor.normalize(Collected.model_validate(LIVE["collected"]), inputs[LIVE["key"]]),
        ]
    )
    monkeypatch.setattr(processor, "normalize", normalize)
    store = Mock()
    store.completed.return_value = False
    store.save.return_value = True
    responses = iter([httpx.Response(429, headers={"Retry-After": "8"}), httpx.Response(200, json=STOCK)])
    with httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(lambda _: next(responses))
    ) as api:
        Processor("", store, StockLookup(api, 1), Mock(), waits.append).handle(record(LIVE))
    assert normalize.call_count == 2 and waits == [1, 8]
    assert store.save.call_args.args[-1][0].symbol == "000001"


def test_propagate_dlt_failure_without_retrying_invalid_input(inputs):
    inputs[INITIAL["key"]] = inputs[INITIAL["key"]] | {"content": "<p>&#" + "1" * 5000 + ";다.</p>"}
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


def test_backlog_cannot_take_realtime_capacity(inputs):
    slow, release = Event(), Event()

    def blocked(request):
        slow.set()
        assert release.wait(timeout=5)
        return httpx.Response(200, json=STOCK)

    with (
        httpx.Client(base_url="http://test", transport=httpx.MockTransport(blocked)) as backfill,
        httpx.Client(
            base_url="http://test", transport=httpx.MockTransport(lambda _: httpx.Response(200, json=STOCK))
        ) as live,
        ThreadPoolExecutor(1) as history,
        ThreadPoolExecutor(1) as realtime,
    ):
        store = Mock()
        store.completed.return_value = False
        store.save.return_value = True
        old = Processor("", store, StockLookup(backfill, 1), Mock())
        new = Processor("", store, StockLookup(live, 1), Mock())
        waiting = [history.submit(old.handle, record()) for _ in range(4)]
        try:
            assert slow.wait(timeout=3)
            realtime.submit(new.handle, record(LIVE)).result(timeout=2)
            assert not any(f.done() for f in waiting)
        finally:
            release.set()
        for f in waiting:
            f.result()


def test_synthetic_corpus_and_correction(worker_dsn, inputs, monkeypatch):
    evidence = Mock(wraps=processor.block_text)
    monkeypatch.setattr(processor, "block_text", evidence)
    api = Mock(return_value=httpx.Response(200, json=STOCK))
    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(api)) as client:
        job = Processor("", Store(worker_dsn), StockLookup(client, 2), pytest.fail)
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
        assert api.call_count == 102
    with psycopg.connect(worker_dsn) as db:
        rows = db.execute("SELECT source, document_id, result FROM normalized_documents").fetchall()
        assert len(rows) == 102
        for src, doc_id, result in rows:
            if src == "DART":
                case = CASES["dart_correction" if doc_id.endswith("2") else "dart_original"]
                assert result == case["response"]
            else:
                for block, expected in zip(result["blocks"], LIVE["response"]["blocks"], strict=True):
                    assert block["text"] == expected["text"]
                    start, end = block["locator"]["start"], block["locator"]["end"]
                    assert inputs[f"{src}:{doc_id}"]["content"][start:end] == block["text"]
        assert db.execute("SELECT count(*) FROM document_company_matches").fetchone() == (102,)
        assert db.execute("SELECT count(*) FROM document_outbox").fetchone() == (102,)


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
    api, send = Mock(), Mock()
    Processor("", store, api, send).handle(record(replay=FAILURE), replay=True)
    store.completed.assert_called_once_with(Collected.model_validate(INITIAL["collected"]))
    api.match.assert_not_called()
    store.save.assert_not_called()
    send.assert_not_called()
