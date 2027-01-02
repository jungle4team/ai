"""Opt in only on a disposable broker with the infra topics and a disposable PostgreSQL."""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from confluent_kafka import Consumer, Producer, TopicPartition
from psycopg.types.json import Jsonb

from app.stock_dictionary import DictionaryStore
from app.stock_dictionary.build import Policy, build
from app.stock_dictionary.source import Listing

BROKER = os.getenv("TEST_DOCUMENT_KAFKA")
pytestmark = pytest.mark.skipif(
    BROKER not in ("localhost:39626", "127.0.0.1:39626"),
    reason="requires an isolated TEST_DOCUMENT_KAFKA=localhost:39626",
)
ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "docs/document-pipeline-v1"
INPUT = "documents.collected.realtime"
OUTPUT = "documents.normalized.realtime"


def publish_dictionary(path, observed_on):
    lookups = json.loads((CONTRACT / "stock-lookup.examples.json").read_text(encoding="utf-8"))
    content, report = build(
        [Listing(**lookups["code_exact"]["listings"][0])],
        [],
        observed_on=observed_on,
        baseline=None,
        baseline_checked_on=None,
        policy=Policy(min_per_market=0),
    )
    store = DictionaryStore(path)
    with store.writer_lock():
        store.publish(content, observed_at=f"{observed_on}T00:00:00Z", report=report)


@contextmanager
def worker(command, dsn, dictionary, mode="realtime"):
    env = dict(
        os.environ,
        CRAWLER_DATABASE_URL=dsn,
        AI_DATABASE_URL=dsn,
        STOCK_DICTIONARY_DIR=str(dictionary),
        KAFKA_BOOTSTRAP_SERVERS=BROKER,
        DART_ARCHIVE_ROOT=str(CONTRACT / "dart"),
    )
    with subprocess.Popen(
        [sys.executable, "-m", "app.document_worker", command, mode], cwd=ROOT, env=env
    ) as proc:
        try:
            yield
            assert proc.poll() is None, f"{command} exited with {proc.returncode}"
        finally:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def consumer(stage, mode="realtime"):
    return Consumer(
        {
            "bootstrap.servers": BROKER,
            "group.id": f"{stage}.{mode}",
            "enable.auto.commit": False,
            "auto.offset.reset": "earliest",
        }
    )


def wait_committed(stage, msg):
    # A downstream delivery can race the upstream commit. Do not stop the CLI in that window.
    with closing(consumer(stage, msg.topic().split(".")[-1])) as probe:
        partition = TopicPartition(msg.topic(), msg.partition())
        deadline = time.monotonic() + 12
        while probe.committed([partition], timeout=5)[0].offset != msg.offset() + 1:
            assert time.monotonic() < deadline, f"{stage} did not commit through the last input"
            time.sleep(0.1)


def receive(stage, key, cause, topic=OUTPUT):
    with closing(consumer(stage, topic.split(".")[-1])) as client:
        client.subscribe([topic])
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            record = client.poll(0.5)
            if record is None:
                continue
            assert record.error() is None
            payload = json.loads(record.value())
            if payload.get("causation_id", payload.get("error", {}).get("request_id")) == cause:
                assert record.key() == key.encode()
                client.commit(message=record, asynchronous=False)
                return payload, record
    pytest.fail(f"{stage} did not receive event for {cause}")


def send(producer, key, event, copies, topic=INPUT):
    deliveries = []

    def delivered(error, msg):
        deliveries.append((error, msg))

    for _ in range(copies):
        producer.produce(topic, json.dumps(event), key=key, on_delivery=delivered)
    assert producer.flush(12) == 0
    assert len(deliveries) == copies and all(error is None for error, _ in deliveries)
    return deliveries[-1][1]


@pytest.fixture
def producer():
    producer = Producer({"bootstrap.servers": BROKER, "acks": "all", "message.timeout.ms": 10000})
    # Refuse a broker advertising a non-test listener, even behind a local port forward.
    brokers = producer.list_topics(timeout=5).brokers.values()
    assert len(brokers) == 1 and all(
        b.host in ("localhost", "127.0.0.1") and b.port == 39626 for b in brokers
    )
    return producer


def test_normalize_publish_independent_groups(worker_dsn, producer, tmp_path):
    # 뉴스는 기업 후보를 찾기 전에 사전을 열므로, 후보가 없는 입력이어도 사전이 있어야 한다.
    dictionary = tmp_path / "dictionary"
    publish_dictionary(dictionary, date.today())
    sample = json.loads((CONTRACT / "examples.json").read_text())["news_live"]
    document_id = str(uuid4().int % 10**15 + 1)
    key = f"PUBLISHER:{document_id}"

    with psycopg.connect(worker_dsn, autocommit=True) as db:
        db.execute("CREATE TABLE test_inputs (document_id text, document_version integer, input jsonb)")
        for version in (1, 2):
            raw = sample["request"]["input"] | {"content": f"<p>지수는 −{version}.2% 변동했다.</p>"}
            db.execute("INSERT INTO test_inputs VALUES (%s,%s,%s)", (document_id, version, Jsonb(raw)))
        db.execute("CREATE SCHEMA pipeline")
        db.execute("""CREATE VIEW pipeline.document_versions AS
                   SELECT 'PUBLISHER' AS source, 'NEWS' AS document_type, 'REALTIME' AS collection_mode,
                          document_id, document_version, input FROM test_inputs""")
        with worker("consume", worker_dsn, dictionary), worker("publish", worker_dsn, dictionary):
            for version, copies in ((1, 10), (2, 1)):
                ref = sample["collected"]["raw_ref"] | {
                    "document_id": document_id,
                    "document_version": version,
                }
                cause = str(uuid4())
                event = sample["collected"] | {"event_id": cause, "raw_ref": ref}
                last = send(producer, key, event, copies)
                # The analysis group is offline during the next send and chunk consumption.
                chunk, _ = receive("chunk", key, cause)
                assert chunk["raw_ref"] == ref and chunk["event_type"] == "documents.normalized"
                assert receive("analyze", key, cause)[0] == chunk
            wait_committed("normalize", last)
            counts = db.execute(
                """SELECT (SELECT count(*) FROM ai.normalized_documents),
                          (SELECT count(*) FROM ai.document_work),
                          count(*), count(published_at) FROM ai.document_outbox"""
            ).fetchone()
            assert counts == (2, 2, 2, 2)


def test_backfill_stock_dlt_then_replay(worker_dsn, producer, tmp_path):
    sample = json.loads((CONTRACT / "examples.json").read_text())["dart_correction"]
    key, cause = sample["key"], str(uuid4())
    event = sample["collected"] | {"event_id": cause}
    with psycopg.connect(worker_dsn) as db:
        db.execute("CREATE SCHEMA pipeline")
        db.execute("CREATE TABLE raw (input jsonb)")
        db.execute("INSERT INTO raw VALUES (%s)", (Jsonb(sample["request"]["input"]),))
        db.execute("""CREATE VIEW pipeline.document_versions AS SELECT 'DART' AS source,
                   'DISCLOSURE' AS document_type, NULL::text AS collection_mode,
                   '20261229000002' AS document_id, 1 AS document_version, input FROM raw""")

    dictionary = tmp_path / "dictionary"  # 처음에는 사전이 없다.
    args = (worker_dsn, dictionary, "backfill")
    with worker("consume", *args):
        msg = send(producer, key, event, 1, "documents.collected.backfill")
        failed, dlt = receive("test-dlt", key, cause, "dlt.normalize.backfill")
        wait_committed("normalize", msg)
        assert failed["original_event"] == event
        assert failed["attempts"] == 4 and failed["offset"] == str(msg.offset())
        assert failed["error"]["code"] == "TEMPORARY_UNAVAILABLE"
        with psycopg.connect(worker_dsn) as db:
            assert db.execute("SELECT count(*) FROM ai.document_work").fetchone() == (0,)
    # 접수일에 확인한 사전이므로, 처리한 날이 아니라 접수일로 대조해야 확정된다.
    publish_dictionary(dictionary, date.fromisoformat(sample["request"]["input"]["receipt_date"]))
    with worker("replay", *args), worker("publish", *args):
        result, _ = receive("chunk", key, cause, "documents.normalized.backfill")
        wait_committed("replay.normalize", dlt)
        assert result["collection_mode"] is None and result["processing_mode"] == "BACKFILL"
        assert result["body_hash"] == sample["response"]["body_hash"]
        assert receive("analyze", key, cause, "documents.normalized.backfill")[0] == result
        with psycopg.connect(worker_dsn) as db:
            matches = db.execute("SELECT status, symbol FROM ai.document_company_matches").fetchall()
        assert matches == [("MATCHED", "000001")]
