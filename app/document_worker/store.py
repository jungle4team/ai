import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import psycopg
from psycopg.types.json import Jsonb

from app.news.common import body_text

from .events import NORMALIZER_VERSIONS, Collected, Result, normalized_event
from .source import display_fields
from .stocks import Match


class Store:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def completed(self, event: Collected) -> bool:
        ref = event.raw_ref
        with psycopg.connect(self.dsn, autocommit=True, connect_timeout=5) as conn:
            row = conn.execute(
                """SELECT 1 FROM ai.document_work
                   WHERE source = %s AND document_id = %s AND document_version = %s
                     AND stage = 'normalize' AND processor_version = %s""",
                (
                    ref.source,
                    ref.document_id,
                    ref.document_version,
                    NORMALIZER_VERSIONS[ref.document_type],
                ),
            ).fetchone()
            return row is not None

    def save(
        self,
        event: Collected,
        raw: dict,
        result: Result,
        matches: list[Match],
        *,
        matched_by: tuple[str, str] | None = None,
    ) -> bool:
        """matched_by는 뉴스 후보를 찾은 (사전 버전, 탐색 규칙). 재처리 대상을 고를 때 쓴다."""
        if [m.candidate_index for m in matches] != list(range(len(result.company_candidates))):
            raise ValueError("종목 대조 결과가 정제본의 후보 순서와 일치하지 않습니다.")

        payload = normalized_event(event, result)
        normalized_id = payload["normalized_id"]
        ref = event.raw_ref
        key = (ref.source, ref.document_id, ref.document_version, ref.document_type)
        modes = (event.collection_mode, event.processing_mode)
        document = Jsonb(result.model_dump(mode="json"))
        columns = (*display_fields(event, raw), body_text(result.blocks))

        with psycopg.connect(self.dsn, connect_timeout=5) as conn, conn.cursor() as cur:
            # The claim only becomes a visible completion record at the commit below.
            cur.execute(
                """INSERT INTO ai.document_work
                   (source, document_id, document_version, document_type, stage, processor_version)
                   VALUES (%s, %s, %s, %s, 'normalize', %s) ON CONFLICT DO NOTHING""",
                (*key, result.normalizer_version),
            )
            if not cur.rowcount:
                return False

            cur.execute(
                """INSERT INTO ai.normalized_documents
                   (source, document_id, document_version, document_type, collection_mode,
                    processing_mode, normalized_id, normalizer_version, body_hash, result,
                    title, publisher, original_url, published_date, published_at, body_text,
                    dictionary_version, match_rule)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    *key,
                    *modes,
                    normalized_id,
                    result.normalizer_version,
                    result.body_hash,
                    document,
                    *columns,
                    *(matched_by or (None, None)),
                ),
            )
            if matches:
                cur.executemany(
                    """INSERT INTO ai.document_company_matches
                       (normalized_id, candidate_index, status, stock_id, symbol, market)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    [
                        (normalized_id, m.candidate_index, m.status, m.stock_id, m.symbol, m.market)
                        for m in matches
                    ],
                )
            cur.execute(
                """INSERT INTO ai.document_outbox
                   (source, document_id, document_version, document_type, collection_mode,
                    processing_mode, normalized_id, event_id, event_type, payload)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (*key, *modes, normalized_id, payload["event_id"], payload["event_type"], Jsonb(payload)),
            )
        return True


def export_keys(dsn: str, output: Path) -> tuple[datetime, int]:
    """Stream all distinct raw versions in a single snapshot, then publish without clobbering."""
    with NamedTemporaryFile(dir=output.parent) as temp:
        with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            as_of = cur.execute("SELECT statement_timestamp()").fetchone()[0]
            with cur.copy(
                """COPY (SELECT DISTINCT source, document_id, document_version
                         FROM ai.normalized_documents ORDER BY source, document_id, document_version)
                   TO STDOUT WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')"""
            ) as copy:
                for block in copy:
                    temp.write(block)
            count = cur.rowcount
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, output)
    return as_of.astimezone(UTC), count
