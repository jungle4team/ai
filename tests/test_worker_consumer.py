from concurrent.futures import Future
from unittest.mock import Mock

import pytest
from confluent_kafka import KafkaException, TopicPartition

from app.document_worker.consumer import Partitions


def record():
    msg = Mock()
    msg.topic.return_value = "documents.collected.backfill"
    msg.partition.return_value = 1
    msg.offset.return_value = 42
    return msg


def test_no_offset_until_dlt_ack():
    client = Mock()
    parts = Partitions(client)
    task = Future()
    parts.start(record(), lambda _: task)
    parts.finish()
    client.commit.assert_not_called()
    task.set_exception(KafkaException())
    with pytest.raises(KafkaException):
        parts.finish()
    client.commit.assert_not_called()
    client.resume.assert_not_called()


def test_only_completed_offsets_move_and_revoked_results_are_discarded():
    client = Mock()
    client.commit.return_value = []
    parts = Partitions(client)
    pending, done = Future(), Future()
    pending.set_running_or_notify_cancel()
    parts.start(record(), lambda _: pending)
    other = record()
    other.partition.return_value = 2
    parts.start(other, lambda _: done)
    done.set_result(None)
    parts.finish()
    committed = client.commit.call_args.kwargs["offsets"][0]
    assert (committed.partition, committed.offset) == (2, 43)
    parts.revoke(client, [TopicPartition(record().topic(), 1)])
    pending.set_result(None)
    parts.finish()
    assert client.commit.call_count == 1 and not parts.pending
