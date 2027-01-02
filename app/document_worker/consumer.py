"""The polling thread owns assignments and offsets. Worker threads do I/O and parsing."""

import json
import logging
from concurrent.futures import Future, ThreadPoolExecutor

from confluent_kafka import Consumer, KafkaException, TopicPartition

from .processor import Processor

log = logging.getLogger(__name__)


def report_lag(stats: str):
    snapshot = json.loads(stats)
    for name, topic in snapshot["topics"].items():
        for part, values in topic["partitions"].items():
            lag = values.get("consumer_lag", -1)
            if lag >= 0:
                log.info("group=%s topic=%s partition=%s lag=%d", snapshot["client_id"], name, part, lag)


class Partitions:
    """At most one outstanding record per partition, including during DLT delivery."""

    def __init__(self, consumer: Consumer):
        self.consumer = consumer
        self.pending: dict[TopicPartition, Future] = {}

    def revoke(self, _consumer, partitions):
        # A running task can still commit to PostgreSQL. Its next owner deduplicates on redelivery.
        for tp in partitions:
            task = self.pending.pop(tp, None)
            if task is not None:
                task.cancel()

    def start(self, record, submit):
        tp = TopicPartition(record.topic(), record.partition(), record.offset() + 1)
        if tp in self.pending:
            raise RuntimeError("record received for a paused partition")
        self.consumer.pause([tp])
        self.pending[tp] = submit(record)
        log.info("topic=%s in_flight=%d", tp.topic, len(self.pending))

    def finish(self):
        for tp, task in list(self.pending.items()):
            if not task.done():
                continue
            task.result()  # DB commit or DLT acknowledgment. Errors must not advance the offset.
            committed = self.consumer.commit(offsets=[tp], asynchronous=False)
            for position in committed:
                if position.error:
                    raise KafkaException(position.error)
            del self.pending[tp]
            self.consumer.resume([tp])
            log.info("topic=%s in_flight=%d", tp.topic, len(self.pending))


def consume(servers: str, mode: str, processor: Processor, workers: int, *, replay: bool):
    group = f"replay.normalize.{mode}" if replay else f"normalize.{mode}"
    topic = f"dlt.normalize.{mode}" if replay else f"documents.collected.{mode}"
    client = Consumer(
        {
            "bootstrap.servers": servers,
            "group.id": group,
            "client.id": group,
            "enable.auto.commit": False,
            "enable.auto.offset.store": False,
            "allow.auto.create.topics": False,
            "auto.offset.reset": "earliest",
            "statistics.interval.ms": 15000,
            "stats_cb": report_lag,
        }
    )
    partitions = Partitions(client)
    try:
        client.subscribe([topic], on_revoke=partitions.revoke, on_lost=partitions.revoke)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while True:
                partitions.finish()
                record = client.poll(0.1)
                if record is None:
                    continue
                if record.error():
                    raise KafkaException(record.error())
                partitions.start(record, lambda msg: pool.submit(processor.handle, msg, replay))
    finally:
        client.close()
