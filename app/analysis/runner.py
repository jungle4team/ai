"""대상을 하나씩 선점해 분석 함수를 부른다."""

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from .store import Document, Result, Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Analyzer:
    version: str
    analyze: Callable[[Document], Result]


def run(store: Store, analyzer: Analyzer, document_type: str, since: date, limit: int) -> Counter:
    """DONE, FAILED, SKIPPED(다른 실행이 맡음) 건수를 돌려준다. 한 건의 실패는 다음 건을 막지 않는다."""
    counts = Counter()
    for document in store.pending(analyzer.version, document_type, since, limit):
        attempt = store.claim(document, analyzer.version)
        if attempt is None:
            counts["SKIPPED"] += 1
            continue
        try:
            saved = store.finish(document, analyzer.version, attempt, analyzer.analyze(document))
        except Exception as exc:
            # 예외 메시지에는 본문이나 모델 응답이 섞일 수 있어 종류만 남긴다.
            error = type(exc).__name__
            # 멈춘 줄 알고 다른 실행이 가져갔으면 남기지 않는다. 그 문서의 결과는 그 실행의 것이다.
            recorded = store.fail(document, analyzer.version, attempt, error)
            log.warning(
                "analysis failed source=%s document_id=%s version=%s attempt=%s error=%s recorded=%s",
                document.source,
                document.document_id,
                document.document_version,
                attempt,
                error,
                recorded,
            )
            counts["FAILED" if recorded else "SKIPPED"] += 1
            continue
        counts["DONE" if saved else "SKIPPED"] += 1
    return counts
