"""분석할 문서 고르기, 선점, 결과 저장."""

from dataclasses import dataclass, field
from datetime import date
from uuid import UUID

import psycopg
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

# 실패했거나 분석 도중 멈춘 행은 다시 가져간다. 처음을 포함해 4번까지다.
RETRYABLE = """a.attempts < 4 AND (a.status = 'FAILED'
    OR (a.status = 'RUNNING' AND a.started_at < now() - interval '5 minutes'))"""


@dataclass(frozen=True)
class Document:
    """분석 함수가 받는 정제본. blocks는 정제 결과의 문단·표 그대로다."""

    normalized_id: UUID
    source: str
    document_id: str
    document_version: int
    body_hash: str
    document_type: str
    publisher: str | None
    title: str
    published_date: date
    symbols: list[str]
    blocks: list[dict]
    # 목록을 만들 때의 시도 횟수. 그 뒤에 다른 실행이 시도했으면 선점하지 않는다.
    attempts: int


@dataclass
class Result:
    """분석 함수가 돌려주는 값. 원문 대조를 통과한 것만 events와 summary에 담는다."""

    events: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    summary: str | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


def _key(document: Document, version: str) -> tuple:
    return (document.source, document.document_id, document.document_version, document.body_hash, version)


class Store:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def _connect(self):
        # 문장마다 바로 커밋한다. 분석하는 동안 트랜잭션을 열어 두지 않는다.
        return psycopg.connect(self.dsn, autocommit=True, connect_timeout=5)

    def pending(self, version: str, document_type: str, since: date, limit: int) -> list[Document]:
        """최신 문서 중 이 분석 버전의 결과가 없거나 다시 시도할 것. 발행일이 새로운 순서."""
        with self._connect() as conn, conn.cursor(row_factory=class_row(Document)) as cur:
            return cur.execute(
                f"""SELECT d.normalized_id, d.source, d.document_id, d.document_version, d.body_hash,
                           d.document_type, v.publisher, v.title, v.published_date, v.symbols,
                           d.result -> 'blocks' AS blocks, coalesce(a.attempts, 0) AS attempts
                    FROM ai.briefing_documents_v1 v
                    JOIN ai.normalized_documents d USING (normalized_id)
                    LEFT JOIN ai.document_analysis a
                      ON a.source = d.source AND a.document_id = d.document_id
                     AND a.document_version = d.document_version AND a.body_hash = d.body_hash
                     AND a.analyzer_version = %(version)s
                    WHERE v.document_type = %(type)s AND v.published_date >= %(since)s
                      AND (a.source IS NULL OR ({RETRYABLE}))
                    ORDER BY v.published_date DESC, v.published_at DESC NULLS LAST, v.source, v.document_id
                    LIMIT %(limit)s""",
                {"type": document_type, "since": since, "version": version, "limit": limit},
            ).fetchall()

    def claim(self, document: Document, version: str) -> int | None:
        """RUNNING 행을 커밋하고 몇 번째 시도인지 돌려준다.

        다른 실행이 가졌거나, 목록을 만든 뒤에 시도했으면 None.
        """
        with self._connect() as conn:
            row = conn.execute(
                f"""INSERT INTO ai.document_analysis AS a
                        (source, document_id, document_version, body_hash, analyzer_version,
                         normalized_id, status)
                    VALUES (%s, %s, %s, %s, %s, %s, 'RUNNING')
                    ON CONFLICT (source, document_id, document_version, body_hash, analyzer_version)
                    DO UPDATE SET status = 'RUNNING', normalized_id = excluded.normalized_id,
                        attempts = a.attempts + 1, error_code = NULL, started_at = now(), finished_at = NULL
                    WHERE a.attempts = %s AND {RETRYABLE}
                    RETURNING attempts""",
                (*_key(document, version), document.normalized_id, document.attempts),
            ).fetchone()
            return row and row[0]

    def finish(self, document: Document, version: str, attempt: int, result: Result) -> bool:
        return self._close(
            document,
            version,
            attempt,
            {
                "status": "DONE",
                "events": Jsonb(result.events),
                "rejected": Jsonb(result.rejected),
                "summary": result.summary,
                "model": result.model,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
            },
        )

    def fail(self, document: Document, version: str, attempt: int, error_code: str) -> bool:
        return self._close(document, version, attempt, {"status": "FAILED", "error_code": error_code})

    def _close(self, document: Document, version: str, attempt: int, values: dict) -> bool:
        """내 시도가 아직 유효할 때만 쓴다. 멈춘 줄 알고 다른 실행이 가져갔으면 버린다."""
        columns = ", ".join(f"{name} = %s" for name in values)
        with self._connect() as conn:
            cursor = conn.execute(
                f"""UPDATE ai.document_analysis SET {columns}, finished_at = now()
                    WHERE source = %s AND document_id = %s AND document_version = %s AND body_hash = %s
                      AND analyzer_version = %s AND attempts = %s AND status = 'RUNNING'""",
                (*values.values(), *_key(document, version), attempt),
            )
            return cursor.rowcount == 1
