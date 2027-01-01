"""Opt-in PostgreSQL cluster for document tests. Never use an application DSN."""

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from app.document_worker.store import ai_dsn


@pytest.fixture(scope="session")
def document_cluster():
    if os.getenv("TEST_DOCUMENT_POSTGRES") != "1":
        pytest.skip("set TEST_DOCUMENT_POSTGRES=1 with initdb and pg_ctl on PATH")
    with TemporaryDirectory(dir="/tmp") as root:
        data = str(Path(root) / "pg")
        subprocess.run(
            ["initdb", "-D", data, "-U", "worker", "-A", "trust", "--no-locale", "-E", "UTF8"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        pg_ctl = ["pg_ctl", "-D", data, "-w"]
        subprocess.run(
            [*pg_ctl, "-l", f"{root}/server.log", "-o", f"-k {root} -c listen_addresses=''", "start"],
            check=True,
        )
        try:
            yield make_conninfo(host=root, dbname="postgres", user="worker", port=5432)
        finally:
            subprocess.run([*pg_ctl, "-m", "fast", "stop"], check=True)


@pytest.fixture
def document_db(document_cluster):
    name = "test_" + uuid4().hex
    with psycopg.connect(document_cluster, autocommit=True) as admin:
        admin.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(name)))
    return make_conninfo(document_cluster, dbname=name)


@pytest.fixture
def worker_dsn(document_db):
    migration = Path("app/document_worker/001_documents.sql").read_text(encoding="utf-8")
    with psycopg.connect(document_db) as conn:
        conn.execute(migration)
    return ai_dsn(document_db)
