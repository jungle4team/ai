"""Collect from the PostgreSQL store of #38 and the crawler view. Read-only, no Kafka.

created_at is the start time of the writing transaction, so rows can appear out of order.
Each incremental run therefore reads again from a little before the checkpoint, and
reconcile() compares IDs to find anything older than that.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta

import psycopg
from psycopg.rows import dict_row
from pydantic import ValidationError

from .schemas import Document
from .store import ReviewError, Store, now

CHECKPOINT = "normalized_documents"
FIRST_ID = "00000000-0000-0000-0000-000000000000"
COLUMNS = """normalized_id::text AS normalized_id, source, document_id, document_version,
             normalizer_version, result, created_at"""


class SourceUnavailable(Exception):
    """An upstream database could not be read. The message is only the error type,
    because connection messages can carry host names and users."""


@contextmanager
def _upstream():
    """Keep failures of the upstream databases apart from failures of the review store."""
    try:
        yield
    except psycopg.Error as exc:
        raise SourceUnavailable(type(exc).__name__) from None


class PostgresSource:
    """Disclosures are identified by corp_code and filing ID, so only news is collected."""

    def __init__(self, source_dsn: str, crawler_dsn: str | None = None):
        self.source_dsn = source_dsn
        self.crawler_dsn = crawler_dsn

    @staticmethod
    @_upstream()
    def _connect(dsn: str) -> psycopg.Connection:
        conn = psycopg.connect(
            dsn, connect_timeout=5, options="-c statement_timeout=30000", row_factory=dict_row
        )
        conn.read_only = True
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        return conn

    @contextmanager
    def open(self):
        with self._connect(self.source_dsn) as documents:
            if self.crawler_dsn is None:
                yield Session(documents, None)
            else:
                with self._connect(self.crawler_dsn) as crawler:
                    yield Session(documents, crawler)


class Session:
    def __init__(self, documents: psycopg.Connection, crawler: psycopg.Connection | None):
        self.documents = documents
        self.crawler = crawler

    @_upstream()
    def _rows(self, where: str, args: tuple) -> list[dict]:
        with self.documents.transaction():
            rows = self.documents.execute(
                f"SELECT {COLUMNS} FROM ai.normalized_documents WHERE document_type = 'NEWS' AND {where}",
                args,
            ).fetchall()
            matches = self.documents.execute(
                """SELECT normalized_id::text AS normalized_id, candidate_index, status, stock_id,
                          symbol, market
                   FROM ai.document_company_matches WHERE normalized_id = ANY(%s::uuid[])
                   ORDER BY normalized_id, candidate_index""",
                ([row["normalized_id"] for row in rows],),
            ).fetchall()
        for row in rows:
            row["matches"] = [
                {key: value for key, value in match.items() if key != "normalized_id"}
                for match in matches
                if match["normalized_id"] == row["normalized_id"]
            ]
        return rows

    def page(self, created_at: datetime | str, normalized_id: str, limit: int) -> list[dict]:
        return self._rows(
            "(created_at, normalized_id) > (%s::timestamptz, %s::uuid) "
            "ORDER BY created_at, normalized_id LIMIT %s",
            (created_at, normalized_id, limit),
        )

    def by_ids(self, ids: list[str]) -> list[dict]:
        return self._rows("normalized_id = ANY(%s::uuid[]) ORDER BY created_at, normalized_id", (ids,))

    @_upstream()
    def ids(self) -> set[str]:
        with self.documents.transaction():
            rows = self.documents.execute(
                "SELECT normalized_id::text AS normalized_id FROM ai.normalized_documents "
                "WHERE document_type = 'NEWS'"
            )
            return {row["normalized_id"] for row in rows}

    @_upstream()
    def raw_input(self, row: dict) -> dict | None:
        """Exactly the version that was normalized. Never the latest one instead."""
        with self.crawler.transaction():
            found = self.crawler.execute(
                """SELECT input FROM pipeline.document_versions
                   WHERE source = %s AND document_id = %s AND document_version = %s
                     AND document_type = 'NEWS'""",
                (row["source"], row["document_id"], row["document_version"]),
            ).fetchone()
        return found["input"] if found else None


def _document(row: dict, raw: dict) -> Document:
    document = Document.model_validate(
        {
            "normalized_id": row["normalized_id"],
            "raw_input": raw,
            "result": row["result"],
            "candidate_details": row["matches"],
        }
    )
    ref = document.result.raw_ref
    if (ref.source, ref.document_id, ref.document_version, document.result.normalizer_version) != (
        row["source"],
        row["document_id"],
        row["document_version"],
        row["normalizer_version"],
    ):
        raise ValueError("raw reference mismatch")
    return document


def _save(store: Store, session: Session, rows: list[dict], report: dict, *, advance: bool) -> None:
    """One batch and its checkpoint are committed together, or not at all."""
    inputs = [session.raw_input(row) for row in rows]
    with store.transaction():
        for row, raw in zip(rows, inputs, strict=True):
            identifier, added, problem = row["normalized_id"], False, "raw_input_missing"
            if raw is not None:
                try:
                    added, problem = store.add_document(_document(row, raw))
                except (ValidationError, ValueError):
                    problem = "invalid_source_row"
            if problem:
                report["failed"] += 1
                store.db.execute(
                    "INSERT INTO retries VALUES (%s, %s, %s) ON CONFLICT (normalized_id) "
                    "DO UPDATE SET reason = excluded.reason, recorded_at = excluded.recorded_at",
                    (identifier, problem, now()),
                )
            else:
                report["added" if added else "unchanged"] += 1
                store.db.execute("DELETE FROM retries WHERE normalized_id = %s", (identifier,))
        if advance and rows:
            last = rows[-1]["created_at"]
            old = _checkpoint(store)
            if old is None or last > old:
                store.db.execute(
                    "INSERT INTO checkpoints VALUES (%s, %s) "
                    "ON CONFLICT (source_name) DO UPDATE SET created_at = excluded.created_at",
                    (CHECKPOINT, last),
                )


def _checkpoint(store: Store) -> datetime | None:
    row = store.one("SELECT created_at FROM checkpoints WHERE source_name = %s", CHECKPOINT)
    return row["created_at"] if row else None


def collect(
    store: Store,
    source: PostgresSource,
    *,
    backfill: bool = False,
    batch: int = 200,
    overlap_seconds: int = 600,
) -> dict:
    """Incremental collection and backfill are the same path with a different starting point."""
    if batch < 1 or overlap_seconds < 0:
        raise ReviewError("batch는 1 이상, overlap은 0 이상이어야 합니다")
    report = {"added": 0, "unchanged": 0, "failed": 0}
    with source.open() as session:
        waiting = [row["normalized_id"] for row in store.db.execute("SELECT normalized_id FROM retries")]
        if waiting:
            _save(store, session, session.by_ids(waiting), report, advance=False)
        since = None if backfill else _checkpoint(store)
        created_at = since - timedelta(seconds=overlap_seconds) if since else "-infinity"
        normalized_id = FIRST_ID
        while rows := session.page(created_at, normalized_id, batch):
            _save(store, session, rows, report, advance=True)
            created_at, normalized_id = rows[-1]["created_at"], rows[-1]["normalized_id"]
    return report


def reconcile(store: Store, source: PostgresSource, *, fix: bool = False) -> dict:
    """Documents present in the source but not here. With fix, collect exactly those."""
    with source.open() as session:
        upstream = session.ids()
        stored = {row["normalized_id"] for row in store.db.execute("SELECT normalized_id FROM documents")}
        missing = sorted(upstream - stored)
        report = {"source_documents": len(upstream), "missing": missing}
        if fix and missing:
            report["fixed"] = {"added": 0, "unchanged": 0, "failed": 0}
            _save(store, session, session.by_ids(missing), report["fixed"], advance=False)
    return report
