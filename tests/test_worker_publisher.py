import json
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from confluent_kafka import KafkaError, KafkaException

from app.document_worker import publisher
from app.document_worker.events import Collected
from app.document_worker.source import normalize
from app.document_worker.stocks import Match
from app.document_worker.store import Store


def test_sender_checks_actual_delivery_report(monkeypatch):
    class Producer:
        def __init__(self, config):
            assert config["acks"] == "all" and config["enable.idempotence"]
            # 없는 토픽이 전송 시간 초과보다 먼저 판정돼야 원인이 구분된다.
            assert config["topic.metadata.propagation.max.ms"] < config["message.timeout.ms"]

        def produce(self, topic, value, *, key, on_delivery):
            assert (topic, key, json.loads(value)) == ("topic", "key", {"data": "한글"})
            self.on_delivery = on_delivery

        def poll(self, timeout):
            self.on_delivery(KafkaError(KafkaError._MSG_TIMED_OUT), None)

    monkeypatch.setattr(publisher, "Producer", Producer)
    with pytest.raises(KafkaException):
        publisher.kafka_sender("broker")("topic", "key", {"data": "한글"})


def test_relay_logs_why_publish_failed(monkeypatch, caplog):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, *_):
            return SimpleNamespace(fetchone=lambda: (True,))

    class Stop(Exception):
        pass

    def fail(*_):
        raise KafkaException(KafkaError(KafkaError.UNKNOWN_TOPIC_OR_PART))

    def stop(_):
        raise Stop

    monkeypatch.setattr(publisher.psycopg, "connect", lambda *args, **kwargs: Connection())
    monkeypatch.setattr(publisher, "publish_next", fail)
    monkeypatch.setattr(publisher.time, "sleep", stop)
    with pytest.raises(Stop):
        publisher.relay("dsn", "backfill", None)
    assert "publish_failed=1 retry_in=1 error=" in caplog.text
    assert "UNKNOWN_TOPIC_OR_PART" in caplog.text


def test_ack_loss_then_recovery(worker_dsn, monkeypatch):
    docs = Path("docs/document-pipeline-v1")
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(docs / "dart"))
    case = json.loads((docs / "examples.json").read_text())["dart_correction"]
    event = Collected.model_validate(case["collected"])
    raw = case["request"]["input"]
    result = normalize(event, raw)
    Store(worker_dsn).save(event, raw, result, [Match(0, "AMBIGUOUS")])
    deliveries = []

    def send(topic, key, value):
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        assert (topic, key) == ("documents.normalized.backfill", case["key"])
        deliveries.append(value)
        if len(deliveries) == 1:
            raise KafkaException()

    with psycopg.connect(worker_dsn, autocommit=True) as conn:
        assert not publisher.publish_next(conn, "realtime", send)
        with pytest.raises(KafkaException):
            publisher.publish_next(conn, "backfill", send)
        assert conn.execute("SELECT published_at FROM ai.document_outbox").fetchone() == (None,)
    with psycopg.connect(worker_dsn, autocommit=True) as conn:
        assert publisher.publish_next(conn, "backfill", send)
        assert not publisher.publish_next(conn, "backfill", send)
    assert len(deliveries) == 2 and deliveries[0] == deliveries[1]
    assert deliveries[0]["collection_mode"] is None
    assert deliveries[0]["causation_id"] == event.event_id
