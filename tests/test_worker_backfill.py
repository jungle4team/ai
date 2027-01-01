"""Opt-in compatibility test against the crawler checkout on a disposable cluster."""

import json
import os
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from app.document_worker.events import Collected
from app.document_worker.source import normalize, read_input
from app.document_worker.stocks import Match
from app.document_worker.store import Store, export_keys


@pytest.mark.skipif(not os.getenv("TEST_CRAWLER_ROOT"), reason="needs crawler initial-backfill checkout")
def test_initial_backfill(worker_dsn, document_db, tmp_path, monkeypatch):
    root = Path(os.environ["TEST_CRAWLER_ROOT"]).resolve()
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.setattr("sys.dont_write_bytecode", True)
    from pipeline.backfill import completed_keys, reconcile

    with psycopg.connect(worker_dsn, autocommit=True) as admin:
        admin.execute("CREATE DATABASE crawler_test")
    # 수집기 접속은 AI의 search_path를 물려받지 않는다.
    dsn = make_conninfo(document_db, dbname="crawler_test")
    cases = json.loads(Path("docs/document-pipeline-v1/examples.json").read_text(encoding="utf-8"))
    with psycopg.connect(dsn, autocommit=True) as reader, psycopg.connect(dsn, autocommit=True) as writer:
        for file in ("schema.sql", "history.sql", "disclosure/schema.sql", "disclosure/documents.sql"):
            writer.execute((root / file).read_text(encoding="utf-8"))
        for name in ("news_live", "news_initial"):
            case = cases[name]
            event = Collected.model_validate(case["collected"])
            writer.execute(
                "SELECT pipeline.capture('PUBLISHER', %s, 'REALTIME', %s, NULL)",
                (event.raw_ref.document_id, Jsonb(case["request"]["input"])),
            )
        done = Collected.model_validate(cases["news_live"]["collected"])
        result = normalize(done, read_input(dsn, done))
        Store(worker_dsn).save(done, result, [Match(0, "NOT_FOUND")])
        csv = tmp_path / "complete.csv"
        assert export_keys(worker_dsn, csv)[1] == 1
        for expected in (1, 0):
            with csv.open(encoding="utf-8", newline="") as stream:
                assert reconcile(reader, writer, completed_keys(stream), tmp_path) == (expected, 0)
        [row] = reader.execute("SELECT payload FROM pipeline.outbox").fetchall()
        queued = Collected.model_validate(row[0])
        assert queued.key == cases["news_initial"]["key"]
        assert (queued.collection_mode, queued.processing_mode) == ("REALTIME", "BACKFILL")
        assert read_input(dsn, queued) == cases["news_initial"]["request"]["input"]
