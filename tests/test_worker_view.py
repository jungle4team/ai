"""백엔드는 AI 내부 표 대신 ai.briefing_documents_v1만 읽는다. 컬럼과 값의 약속은 그 View가 지킨다."""

from datetime import date
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from app.document_worker.events import Collected
from app.document_worker.source import normalize
from app.document_worker.stocks import Match
from app.document_worker.store import Store
from tests.test_worker_schema import SQL, TABLES
from tests.test_worker_store import CASES, MATCHES, ROOT, news

COLUMNS = [
    ("normalized_id", "uuid"),
    ("source", "text"),
    ("document_id", "text"),
    ("document_version", "int4"),
    ("document_type", "text"),
    ("publisher", "text"),
    ("title", "text"),
    ("original_url", "text"),
    ("published_date", "date"),
    ("published_at", "timestamptz"),
    ("body_text", "text"),
    ("original_filing_id", "text"),
    ("symbols", "_text"),
]
METADATA = ("title", "publisher", "original_url", "published_date", "published_at", "body_text")


def view(dsn):
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute("SELECT * FROM ai.briefing_documents_v1 ORDER BY source, document_id").fetchall()


def save_dart(store, monkeypatch, name, matches):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(ROOT / "dart"))
    case = CASES[name]
    event = Collected.model_validate(case["collected"])
    raw = case["request"]["input"]
    assert store.save(event, raw, normalize(event, raw), matches)


def test_columns_are_what_the_backend_reads(worker_dsn, monkeypatch):
    with psycopg.connect(worker_dsn) as conn:
        columns = conn.execute(
            """SELECT column_name, udt_name FROM information_schema.columns
               WHERE table_schema = 'ai' AND table_name = 'briefing_documents_v1'
               ORDER BY ordinal_position"""
        ).fetchall()
    assert columns == COLUMNS

    store = Store(worker_dsn)
    save_dart(store, monkeypatch, "dart_correction", [Match(0, "NOT_FOUND")])
    assert store.save(*news(), MATCHES)
    filing, article = view(worker_dsn)
    assert (filing["source"], filing["document_type"]) == ("DART", "DISCLOSURE")
    assert filing["publisher"] == "OpenDART"
    assert filing["original_filing_id"] == "20261228000001"
    assert (filing["published_date"], filing["published_at"]) == (date(2026, 12, 29), None)
    assert filing["symbols"] == []
    assert (article["document_type"], article["title"]) == ("NEWS", "가상전자 실적 발표")
    assert article["original_filing_id"] is None
    assert article["symbols"] == ["000001"]
    assert article["body_text"]


def test_one_row_for_the_latest_version_and_its_latest_normalization(worker_dsn):
    store = Store(worker_dsn)
    # 새 버전이 먼저 저장되고 예전 버전이 백필로 나중에 들어온다.
    assert store.save(*news(2), MATCHES)
    assert store.save(*news(1), MATCHES)
    assert [row["document_version"] for row in view(worker_dsn)] == [2]

    with psycopg.connect(worker_dsn) as conn:
        # 같은 버전을 새 정제기로 다시 정제한 행.
        conn.execute(
            """CREATE TEMP TABLE again ON COMMIT DROP AS
               SELECT * FROM ai.normalized_documents WHERE document_version = 2"""
        )
        conn.execute(
            """UPDATE again SET normalized_id = gen_random_uuid(), normalizer_version = 'next',
                   created_at = created_at + interval '1 minute', title = '다시 정제한 제목'"""
        )
        conn.execute("INSERT INTO ai.normalized_documents SELECT * FROM again")
    [row] = view(worker_dsn)
    assert (row["document_version"], row["title"]) == (2, "다시 정제한 제목")


def test_same_id_from_another_source_is_another_document(worker_dsn):
    store = Store(worker_dsn)
    assert store.save(*news(2), MATCHES)
    event, raw, _ = news()
    event.raw_ref.source = "NAVER"
    event.event_id = str(uuid4())
    assert store.save(event, raw, normalize(event, raw), MATCHES)
    rows = [(row["source"], row["document_id"], row["document_version"]) for row in view(worker_dsn)]
    assert rows == [("NAVER", "101", 1), ("PUBLISHER", "101", 2)]


def test_other_documents_and_old_versions_stay_apart(worker_dsn):
    store = Store(worker_dsn)
    assert store.save(*news(1), MATCHES)
    assert store.save(*news(2), [Match(0, "NOT_FOUND")])  # 새 버전에서는 종목이 빠졌다.
    event, raw, _ = news()
    event.raw_ref.document_id = "102"
    event.event_id = str(uuid4())
    samsung = [Match(0, "MATCHED", 102, "005930", "KOSPI")]
    assert store.save(event, raw, normalize(event, raw), samsung)
    rows = [(row["document_id"], row["document_version"], row["symbols"]) for row in view(worker_dsn)]
    assert rows == [("101", 2, []), ("102", 1, ["005930"])]


def test_disclosures_keep_their_symbols_too(worker_dsn, monkeypatch):
    save_dart(Store(worker_dsn), monkeypatch, "dart_original", MATCHES)
    [row] = view(worker_dsn)
    assert (row["document_type"], row["symbols"]) == ("DISCLOSURE", ["000001"])


def test_symbols_are_matched_codes_without_repeats(worker_dsn):
    assert Store(worker_dsn).save(*news(), MATCHES)
    with psycopg.connect(worker_dsn) as conn:
        # 한 기사에서 같은 종목이 두 번 잡히고, 다른 종목과 보류 후보가 함께 있다.
        conn.execute(
            """INSERT INTO ai.document_company_matches
                   (normalized_id, candidate_index, status, stock_id, symbol, market)
               SELECT normalized_id, extra.i, 'MATCHED', extra.i, extra.symbol, 'KOSPI'
               FROM ai.normalized_documents, (VALUES (1, '000001'), (2, '000000')) AS extra(i, symbol)"""
        )
        conn.execute(
            """INSERT INTO ai.document_company_matches (normalized_id, candidate_index, status)
               SELECT normalized_id, 3, 'AMBIGUOUS' FROM ai.normalized_documents"""
        )
    [row] = view(worker_dsn)
    assert row["symbols"] == ["000000", "000001"]


def test_documents_saved_without_metadata_are_hidden(worker_dsn):
    store = Store(worker_dsn)
    assert store.save(*news(1), MATCHES)
    assert store.save(*news(2), MATCHES)
    with psycopg.connect(worker_dsn) as conn:
        # 최신 버전이 제목 컬럼이 생기기 전에 저장됐다. 예전 버전을 최신처럼 보이면 안 된다.
        conn.execute(
            f"UPDATE ai.normalized_documents SET {', '.join(f'{c} = NULL' for c in METADATA)}"
            " WHERE document_version = 2"
        )
    assert view(worker_dsn) == []


def test_backend_account_reads_the_view_and_nothing_else(worker_dsn):
    assert Store(worker_dsn).save(*news(), MATCHES)
    role = "backend_" + uuid4().hex
    with psycopg.connect(worker_dsn) as conn:
        conn.execute(f"CREATE ROLE {role}")
        conn.execute(f"GRANT USAGE ON SCHEMA ai TO {role}")
        conn.execute(f"GRANT SELECT ON ai.briefing_documents_v1 TO {role}")
        conn.execute(SQL)  # 다시 migrate해도 준 권한이 남는다.
        conn.execute(f"SET ROLE {role}")
        assert conn.execute("SELECT count(*) FROM ai.briefing_documents_v1").fetchone() == (1,)
        for table in TABLES:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(f"SELECT 1 FROM ai.{table}")
