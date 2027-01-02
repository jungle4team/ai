"""정제 DB의 표는 ai 스키마에만 있어야 한다. 백엔드와 같은 DB를 쓰기 때문이다."""

import os
import subprocess
import sys
from pathlib import Path

import psycopg

from app.document_worker.store import Store
from tests.test_worker_store import MATCHES, counts, news

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "app/document_worker/001_documents.sql").read_text(encoding="utf-8")
TABLES = ("document_company_matches", "document_outbox", "document_work", "normalized_documents")


def cli(dsn, *args, env=None):
    return subprocess.run(
        [sys.executable, "-m", "app.document_worker", *args],
        cwd=ROOT,
        env=os.environ | (env or {}) | {"AI_DATABASE_URL": dsn},
        capture_output=True,
    )


def migrate(dsn):
    return cli(dsn, "migrate")


def tables(dsn):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            """SELECT schemaname, tablename FROM pg_tables
               WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1, 2"""
        ).fetchall()


def create_public_tables_with_a_row(dsn):
    """스키마를 지정하지 않던 때처럼 public에 자료가 든 표를 만든다."""
    with psycopg.connect(dsn) as conn:
        conn.execute(SQL)
    Store(dsn).save(*news(), MATCHES)
    with psycopg.connect(dsn) as conn:
        conn.execute("DROP VIEW ai.briefing_documents_v1")  # 그때는 View도 없었다.
        for name in TABLES:
            conn.execute(f"ALTER TABLE ai.{name} SET SCHEMA public")
        conn.execute("DROP SCHEMA ai")


def test_migrate_creates_tables_only_in_ai(document_db):
    for _ in range(2):
        assert migrate(document_db).returncode == 0
    assert tables(document_db) == [("ai", name) for name in TABLES]


def test_migrate_moves_public_tables_with_rows(document_db):
    create_public_tables_with_a_row(document_db)
    assert tables(document_db) == [("public", name) for name in TABLES]
    for _ in range(2):
        assert migrate(document_db).returncode == 0
    assert tables(document_db) == [("ai", name) for name in TABLES]
    assert counts(document_db) == (1, 1, 1, 1)


def test_migrate_adds_document_columns_to_existing_rows(document_db):
    assert migrate(document_db).returncode == 0
    Store(document_db).save(*news(), MATCHES)
    columns = (
        "title",
        "publisher",
        "original_url",
        "published_date",
        "published_at",
        "body_text",
        "dictionary_version",
        "match_rule",
    )
    with psycopg.connect(document_db) as conn:
        # 이 컬럼들이 없던 때의 표를 만든다. 그때는 View도 없었다.
        conn.execute("DROP VIEW ai.briefing_documents_v1")
        conn.execute(f"ALTER TABLE ai.normalized_documents DROP COLUMN {', DROP COLUMN '.join(columns)}")
    assert migrate(document_db).returncode == 0
    with psycopg.connect(document_db) as conn:
        rows = conn.execute(f"SELECT {', '.join(columns)} FROM ai.normalized_documents").fetchall()
    assert rows == [(None,) * len(columns)]
    assert counts(document_db) == (1, 1, 1, 1)


def test_migrate_rolls_back_moved_tables_when_the_last_one_conflicts(document_db):
    create_public_tables_with_a_row(document_db)
    with psycopg.connect(document_db) as conn:
        # 마지막에 옮기는 표만 겹친다. 앞의 세 표는 옮겨진 뒤 되돌아와야 한다.
        conn.execute("CREATE SCHEMA ai; CREATE TABLE ai.document_outbox (id int)")
    assert migrate(document_db).returncode != 0
    assert tables(document_db) == [("ai", "document_outbox")] + [("public", name) for name in TABLES]
    assert counts(document_db, schema="public") == (1, 1, 1, 1)


def test_cli_reads_ai_tables_without_connection_options(document_db, tmp_path):
    assert migrate(document_db).returncode == 0
    Store(document_db).save(*news(), MATCHES)
    output = tmp_path / "keys.csv"
    assert cli(document_db, "export", str(output)).returncode == 0
    assert output.read_text(encoding="utf-8").splitlines()[1:] == ["PUBLISHER,101,1"]


def test_commands_keep_connection_settings_from_the_environment(document_db):
    # 밖에서 건 읽기 전용은 명령이 지우면 안 된다.
    env = {"PGOPTIONS": "-c default_transaction_read_only=on"}
    assert cli(document_db, "migrate", env=env).returncode != 0
    assert tables(document_db) == []
