"""정제 DB의 표는 ai 스키마에만 있어야 한다. 백엔드와 같은 DB를 쓰기 때문이다."""

import os
import subprocess
import sys
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.document_worker.store import Store, ai_dsn
from tests.test_worker_store import MATCHES, counts, news

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "app/document_worker/001_documents.sql").read_text(encoding="utf-8")
TABLES = ("document_company_matches", "document_outbox", "document_work", "normalized_documents")


def migrate(dsn):
    return subprocess.run(
        [sys.executable, "-m", "app.document_worker", "migrate"],
        cwd=ROOT,
        env=os.environ | {"AI_DATABASE_URL": dsn},
        capture_output=True,
    )


def tables(dsn):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            """SELECT schemaname, tablename FROM pg_tables
               WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1, 2"""
        ).fetchall()


def create_without_schema(dsn):
    """스키마를 지정하지 않던 때처럼 public에 표를 만든다."""
    with psycopg.connect(dsn) as conn:
        conn.execute(SQL.split("SET search_path TO ai;")[1])


def test_ai_dsn_keeps_other_options():
    dsn = ai_dsn("postgresql://worker@localhost/stock?options=-c%20statement_timeout%3D5000")
    assert conninfo_to_dict(dsn)["options"] == "-c statement_timeout=5000 -c search_path=ai"


def test_migrate_creates_tables_only_in_ai(document_db):
    for _ in range(2):
        assert migrate(document_db).returncode == 0
    assert tables(document_db) == [("ai", name) for name in TABLES]


def test_migrate_moves_public_tables_with_rows(document_db):
    create_without_schema(document_db)
    Store(document_db).save(*news(), MATCHES)
    for _ in range(2):
        assert migrate(document_db).returncode == 0
    assert tables(document_db) == [("ai", name) for name in TABLES]
    assert counts(ai_dsn(document_db)) == (1, 1, 1, 1)


def test_migrate_stops_when_both_schemas_have_the_table(document_db):
    assert migrate(document_db).returncode == 0
    create_without_schema(document_db)
    assert migrate(document_db).returncode != 0
    assert tables(document_db) == [(schema, name) for schema in ("ai", "public") for name in TABLES]
