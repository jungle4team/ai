"""Collection from PostgreSQL with the ai schema and the crawler view. Isolated cluster only."""

from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb
from review_samples import STOCKS, answer, article, doc_id, save

from app.stock_review import __main__ as cli
from app.stock_review import dataset, metrics, sampling, source
from app.stock_review.store import Store

# This branch predates the worker migration. Use it whenever the worker is present.
MIGRATION = Path(__file__).resolve().parents[2] / "app/document_worker/001_documents.sql"
WORKER_STUB = """
CREATE SCHEMA ai;
CREATE TABLE ai.normalized_documents (
    normalized_id uuid PRIMARY KEY,
    source text NOT NULL,
    document_id text NOT NULL,
    document_version integer NOT NULL,
    document_type text NOT NULL,
    processing_mode text NOT NULL,
    normalizer_version text NOT NULL,
    body_hash char(64) NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, document_id, document_version, normalizer_version)
);
CREATE TABLE ai.document_company_matches (
    normalized_id uuid NOT NULL REFERENCES ai.normalized_documents,
    candidate_index integer NOT NULL,
    status text NOT NULL,
    stock_id bigint,
    symbol text,
    market text,
    PRIMARY KEY (normalized_id, candidate_index)
);
"""
CRAWLER_SCHEMA = """
CREATE SCHEMA pipeline;
CREATE TABLE pipeline.document_versions (
    source text, document_id text, document_version integer, document_type text, input jsonb,
    PRIMARY KEY (source, document_id, document_version)
);
"""


@pytest.fixture
def upstream(document_db):
    with psycopg.connect(document_db, autocommit=True) as conn:
        conn.execute(MIGRATION.read_text(encoding="utf-8") if MIGRATION.exists() else WORKER_STUB)
        conn.execute("RESET search_path")
        conn.execute(CRAWLER_SCHEMA)
        yield conn


def publish(conn, n: int, created_at: str = "2026-01-05T00:00:00Z", *, raw: bool = True):
    item = article(n, f"예시전자 소식 {n}.")
    result, ref = item["result"], item["result"]["raw_ref"]
    key = (ref["source"], ref["document_id"], ref["document_version"])
    conn.execute(
        """INSERT INTO ai.normalized_documents
           (normalized_id, source, document_id, document_version, document_type, processing_mode,
            normalizer_version, body_hash, result, created_at)
           VALUES (%s, %s, %s, %s, 'NEWS', 'REALTIME', %s, %s, %s, %s)""",
        (doc_id(n), *key, result["normalizer_version"], result["body_hash"], Jsonb(result), created_at),
    )
    conn.execute(
        """INSERT INTO ai.document_company_matches
           (normalized_id, candidate_index, status, stock_id, symbol, market)
           VALUES (%s, 0, 'MATCHED', 102, '000205', 'KOSPI')""",
        (doc_id(n),),
    )
    if raw:
        publish_raw(conn, n)


def publish_raw(conn, n: int):
    item = article(n, f"예시전자 소식 {n}.")
    ref = item["result"]["raw_ref"]
    conn.execute(
        "INSERT INTO pipeline.document_versions VALUES (%s, %s, %s, 'NEWS', %s)",
        (ref["source"], ref["document_id"], ref["document_version"], Jsonb(item["raw_input"])),
    )


def stored(store) -> list[str]:
    return [d.normalized_id for d in store.load()]


def checkpoint(store) -> datetime:
    return store.one("SELECT created_at FROM checkpoints")["created_at"]


def test_incremental_collection_pages_through_equal_timestamps(upstream, document_db, store):
    for n in (1, 2, 3):
        publish(upstream, n)
    reader = source.PostgresSource(document_db, document_db)
    assert source.collect(store, reader, batch=1) == {"added": 3, "unchanged": 0, "failed": 0}
    assert stored(store) == [doc_id(1), doc_id(2), doc_id(3)]
    candidate = store.load()[0].candidates[0]
    # #38 keeps no official name, dictionary version, permission or event.
    assert candidate.stock == {"stock_id": 102, "symbol": "000205", "market": "KOSPI", "canonical_name": None}
    assert (candidate.start, candidate.end) == (0, 4)
    assert store.load()[0].permitted is None and store.load()[0].event_group is None
    for _ in range(10):
        assert source.collect(store, reader)["added"] == 0
    assert source.collect(store, reader, backfill=True) == {"added": 0, "unchanged": 3, "failed": 0}


def test_late_commits_are_found_by_overlap_then_by_reconciliation(upstream, document_db, store):
    publish(upstream, 1, "2026-01-05T12:00:00Z")
    reader = source.PostgresSource(document_db, document_db)
    source.collect(store, reader)
    # Both were stamped before the checkpoint but became visible after that run.
    publish(upstream, 2, "2026-01-05T11:55:00Z")
    publish(upstream, 3, "2026-01-05T09:00:00Z")
    assert source.collect(store, reader, overlap_seconds=600)["added"] == 1
    assert source.reconcile(store, reader)["missing"] == [doc_id(3)]
    assert source.reconcile(store, reader, fix=True)["fixed"]["added"] == 1
    assert source.reconcile(store, reader)["missing"] == []
    # Reconciliation does not move the checkpoint backwards.
    assert checkpoint(store) == datetime(2026, 1, 5, 12, tzinfo=UTC)
    assert source.collect(store, reader)["added"] == 0


def test_a_missing_raw_version_is_retried_and_never_replaced(upstream, document_db, store):
    publish(upstream, 1, raw=False)
    publish(upstream, 2)
    reader = source.PostgresSource(document_db, document_db)
    assert source.collect(store, reader) == {"added": 1, "unchanged": 0, "failed": 1}
    assert [r["reason"] for r in store.pending()["retries"]] == ["raw_input_missing"]
    publish_raw(upstream, 1)
    assert source.collect(store, reader)["added"] == 1
    assert store.pending()["retries"] == []


def test_a_failed_batch_saves_neither_rows_nor_checkpoint(upstream, document_db, store, monkeypatch):
    for n in (1, 2, 3):
        publish(upstream, n, f"2026-01-0{n}T00:00:00Z")
    reader = source.PostgresSource(document_db, document_db)
    add, calls = store.add_document, []

    def crash_on_the_third(document):
        calls.append(document)
        if len(calls) == 3:
            raise KeyboardInterrupt
        return add(document)

    monkeypatch.setattr(store, "add_document", crash_on_the_third)
    with pytest.raises(KeyboardInterrupt):
        source.collect(store, reader, batch=2)
    assert stored(store) == [doc_id(1), doc_id(2)]
    assert checkpoint(store) == datetime(2026, 1, 2, tzinfo=UTC)
    monkeypatch.setattr(store, "add_document", add)
    assert source.collect(store, reader, overlap_seconds=0)["added"] == 1
    assert stored(store) == [doc_id(1), doc_id(2), doc_id(3)]


def test_a_select_only_role_is_enough_and_the_connection_cannot_write(upstream, document_db, store):
    publish(upstream, 1)
    upstream.execute("DROP ROLE IF EXISTS review_reader")
    upstream.execute("CREATE ROLE review_reader LOGIN")
    upstream.execute("GRANT USAGE ON SCHEMA ai, pipeline TO review_reader")
    upstream.execute("GRANT SELECT ON ALL TABLES IN SCHEMA ai, pipeline TO review_reader")
    dsn = make_conninfo(document_db, user="review_reader")
    reader = source.PostgresSource(dsn, dsn)
    assert source.collect(store, reader)["added"] == 1
    with source.PostgresSource(document_db).open() as session:  # even the owner is read-only here
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            session.documents.execute("DELETE FROM ai.document_company_matches")


def test_an_unreachable_source_marks_nothing_and_hides_the_connection_string(store, monkeypatch, capsys):
    dsn = "host=/nonexistent dbname=x user=secretuser password=secretpassword"
    monkeypatch.setenv("STOCK_REVIEW_SOURCE_DSN", dsn)
    monkeypatch.setenv("STOCK_REVIEW_CRAWLER_DSN", dsn)
    assert cli.main(["collect"]) == 2
    output = capsys.readouterr()
    assert "원본 DB" in output.err and "secret" not in output.err + output.out
    assert store.pending()["retries"] == [] and stored(store) == []


# The grants in docs/stock-review.md.
GRANTS = (
    "GRANT USAGE ON SCHEMA stock_review TO review_app",
    "GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA stock_review TO review_app",
    "GRANT UPDATE ON stock_review.checkpoints, stock_review.retries TO review_app",
    "GRANT DELETE ON stock_review.retries TO review_app",
)


def test_the_documented_grants_are_enough_and_cannot_change_answers(upstream, review_dsn, tmp_path):
    upstream.execute("CREATE ROLE review_app LOGIN")
    for grant in GRANTS:
        upstream.execute(grant)
    store = Store(make_conninfo(review_dsn, user="review_app"))
    try:
        publish(upstream, 1, raw=False)
        publish(upstream, 2)
        reader = source.PostgresSource(review_dsn, review_dsn)
        source.collect(store, reader)
        source.collect(store, reader)  # updates the retry
        publish_raw(upstream, 1)
        publish(upstream, 3, "2026-01-06T00:00:00Z")
        assert source.collect(store, reader)["added"] == 2  # removes the retry, moves the checkpoint
        save(
            store,
            reviews=[answer(1, verified_stock=STOCKS[102])],
            document_reviews=[{"review_id": "d1", "normalized_id": doc_id(1), "complete": True}],
        )
        store.permit("publisher", "가상일보", True, "합성 이용 허락")
        sampling.create(store, "r1", "RANDOM", 10, 0)
        assert metrics.measure(store, "r1")["counts"]["complete_documents"] == 1
        spec = dataset.SplitSpec(allow_unconfirmed_events=True)
        assert dataset.export(store, "v1", tmp_path / "v1", spec)["rows"]["train"] == 1
        for statement in ("UPDATE reviews SET label = 'MENTION'", "DELETE FROM reviews", "TRUNCATE reviews"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                store.db.execute(statement)
    finally:
        store.close()
