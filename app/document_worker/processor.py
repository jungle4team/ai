"""Process one record. Return only when its offset is safe to advance."""

import json
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from threading import Lock
from typing import Literal

import psycopg
from confluent_kafka import Message
from pydantic import Field, NonNegativeInt, PositiveInt

from app.news.common import block_text
from app.news.company_matcher import MATCH_RULE
from app.news.schemas import DTO, Error, Instant, NewsResponse

from .events import Collected, ProcessingError, Result, timestamp
from .publisher import Send
from .source import normalize, published_on, read_input
from .stocks import StockLookup
from .store import Store

log = logging.getLogger(__name__)


class Failure(DTO):
    schema_version: int = Field(ge=1, le=1)
    stage: Literal["normalize"]
    original_topic: Literal["documents.collected.realtime", "documents.collected.backfill"]
    partition: NonNegativeInt
    offset: str = Field(pattern=r"^(0|[1-9][0-9]*)$")
    attempts: PositiveInt
    failed_at: Instant
    error: Error
    original_event: Collected


class Evidence:
    """Reuse text checks, never the other publisher's locators or stock search results."""

    def __init__(self):
        self.checked = OrderedDict()
        self.lock = Lock()

    def verify(self, result: Result):
        refs = [(c.block_index, c.name) for c in result.company_candidates]
        disclosure = result.disclosure
        if disclosure and disclosure.original_filing_id:
            refs.append((disclosure.evidence_block, disclosure.original_filing_id))
        if not refs:
            return
        key = (result.normalizer_version, result.body_hash, tuple(refs))
        with self.lock:
            if key in self.checked:
                self.checked.move_to_end(key)
                return
        for i, text in refs:
            if i is None or i >= len(result.blocks) or text not in block_text(result.blocks[i]):
                raise ProcessingError("INVALID_INPUT", "정제 본문에서 기업 또는 정정 근거 확인 실패")
        with self.lock:
            self.checked[key] = None
            if len(self.checked) > 512:
                self.checked.popitem(last=False)


def attempt[T](operation: Callable[[], T], sleep: Callable[[float], None]) -> T:
    """Retry just this operation, without rerunning successful upstream steps."""
    for number in range(1, 5):
        try:
            return operation()
        except (psycopg.OperationalError, OSError):
            error = ProcessingError("TEMPORARY_UNAVAILABLE", "원문 또는 DB 접근 지연", retryable=True)
        except ProcessingError as exc:
            error = exc
        if not error.retryable or number == 4:
            error.attempts = number
            raise error
        delay = max(2 ** (number - 1), error.retry_after)
        log.warning("retry=1 code=%s attempt=%d delay=%s", error.code, number, delay)
        sleep(delay)


class Processor:
    def __init__(
        self,
        crawler_dsn: str,
        store: Store,
        stocks: StockLookup,
        send: Send,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.crawler_dsn = crawler_dsn
        self.store = store
        self.stocks = stocks
        self.send = send
        self.sleep = sleep
        self.evidence = Evidence()

    def process(self, event: Collected) -> bool:
        if attempt(lambda: self.store.completed(event), self.sleep):
            return False
        raw = attempt(lambda: read_input(self.crawler_dsn, event), self.sleep)
        result = attempt(lambda: normalize(event, raw), self.sleep)
        on = published_on(raw)
        dictionary = matched_by = None
        if isinstance(result, NewsResponse):
            matcher = attempt(self.stocks.matcher, self.sleep)
            dictionary = matcher.dictionary
            found = matcher.match(result.blocks, published_at=raw["published_at"])
            result.company_candidates = list(found.candidates)
            matched_by = (dictionary.version, MATCH_RULE)
        self.evidence.verify(result)
        matches = attempt(
            lambda: self.stocks.match(result.company_candidates, on=on, dictionary=dictionary),
            self.sleep,
        )
        return attempt(
            lambda: self.store.save(event, raw, result, matches, matched_by=matched_by), self.sleep
        )

    def handle(self, record: Message, replay: bool = False) -> None:
        topic = record.topic()
        try:
            data = json.loads(record.value())
            if replay:
                failure = Failure.model_validate(data)
                event = failure.original_event
                if (
                    "schema_version" not in failure.error.model_fields_set
                    or failure.error.request_id != event.event_id
                ):
                    raise ValueError
            else:
                event = Collected.model_validate(data)
        except (TypeError, ValueError):
            # A malformed envelope cannot itself be embedded in a schema-valid v1 DLT.
            log.error(
                "invalid_envelope=1 topic=%s partition=%d offset=%d",
                topic,
                record.partition(),
                record.offset(),
            )
            raise ValueError("invalid Kafka v1 envelope") from None

        mode = event.processing_mode.lower()
        try:
            expected = f"dlt.normalize.{mode}" if replay else f"documents.collected.{mode}"
            if topic != expected or record.key() != event.key.encode():
                raise ProcessingError("INVALID_INPUT", "이벤트 토픽 또는 키 불일치")
            saved = self.process(event)
        except ProcessingError as exc:
            log.warning("topic=%s failed=1 code=%s", topic, exc.code)
            if replay:
                raise  # Leave the replay offset unchanged, never feed a DLT back into itself.
            dlt = Failure(
                schema_version=1,
                stage="normalize",
                original_topic=topic,
                partition=record.partition(),
                offset=str(record.offset()),
                attempts=exc.attempts,
                failed_at=timestamp(),
                error=Error(
                    request_id=event.event_id, code=exc.code, message=str(exc), retryable=exc.retryable
                ),
                original_event=event,
            )
            self.send(f"dlt.normalize.{mode}", event.key, dlt.model_dump())
            log.warning("mode=%s dlt=1 code=%s", mode, exc.code)
        else:
            log.info("mode=%s success=%d duplicate=%d", mode, saved, not saved)
