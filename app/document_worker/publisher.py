"""Delivery-confirmed sends shared by the Outbox relay and normalization DLT."""

import json
import logging
import time
from collections.abc import Callable
from concurrent.futures import Future

import psycopg
from confluent_kafka import KafkaException, Producer

log = logging.getLogger(__name__)
type Send = Callable[[str, str, dict], None]


def kafka_sender(servers: str) -> Send:
    producer = Producer(
        {
            "bootstrap.servers": servers,
            "acks": "all",
            "enable.idempotence": True,
            "message.timeout.ms": 15000,
            "allow.auto.create.topics": False,
        }
    )

    def send(topic: str, key: str, payload: dict) -> None:
        # Concurrent DLT senders can serve each other's callbacks. Wait for this record only.
        confirmation = Future()

        def delivered(error, _message):
            if error is not None:
                confirmation.set_exception(KafkaException(error))
            else:
                confirmation.set_result(None)

        producer.produce(
            topic, json.dumps(payload, ensure_ascii=False).encode(), key=key, on_delivery=delivered
        )
        while not confirmation.done():
            producer.poll(0.1)
        confirmation.result()

    return send


def publish_next(conn: psycopg.Connection, mode: str, send: Send) -> bool:
    row = conn.execute(
        """SELECT event_id, source, document_id, payload FROM document_outbox
           WHERE processing_mode = %s AND published_at IS NULL
           ORDER BY created_at, event_id LIMIT 1""",
        (mode.upper(),),
    ).fetchone()
    if row is None:
        return False
    event_id, source, document_id, payload = row
    send(f"documents.normalized.{mode}", f"{source}:{document_id}", payload)
    conn.execute(
        "UPDATE document_outbox SET published_at = now() WHERE event_id = %s AND published_at IS NULL",
        (event_id,),
    )
    return True


def relay(dsn: str, mode: str, send: Send):
    # One session lock per lane, released on disconnect. No open transaction across Kafka I/O.
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
        leader = conn.execute(
            "SELECT pg_try_advisory_lock(hashtext(%s), hashtext(%s))", ("document_outbox", mode)
        ).fetchone()[0]
        if not leader:
            raise RuntimeError(f"publisher already running for {mode}")
        next_report = 0
        delay = 1
        while True:
            if time.monotonic() >= next_report:
                count = conn.execute(
                    "SELECT count(*) FROM document_outbox"
                    " WHERE processing_mode = %s AND published_at IS NULL",
                    (mode.upper(),),
                ).fetchone()[0]
                log.info("mode=%s outbox_pending=%d", mode, count)
                next_report = time.monotonic() + 30
            try:
                if not publish_next(conn, mode, send):
                    time.sleep(0.5)
                delay = 1
            except (KafkaException, BufferError):
                log.warning("mode=%s publish_failed=1 retry_in=%d", mode, delay)
                time.sleep(delay)
                delay = min(delay * 2, 30)
