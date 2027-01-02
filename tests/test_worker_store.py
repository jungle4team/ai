import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from multiprocessing import get_context
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

from app.document_worker.events import Collected
from app.document_worker.source import normalize
from app.document_worker.stocks import Match
from app.document_worker.store import Store, export_keys

ROOT = Path(__file__).resolve().parents[1] / "docs/document-pipeline-v1"
CASES = json.loads((ROOT / "examples.json").read_text(encoding="utf-8"))
MATCHES = [Match(0, "MATCHED", 101, "000001", "KOSPI")]


def news(version=1):
    case = CASES["news_live"]
    event = Collected.model_validate(case["collected"])
    event.raw_ref.document_version = version
    if version != 1:
        event.event_id = str(uuid4())
    return event, normalize(event, case["request"]["input"])


def counts(dsn, schema="ai"):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            f"""SELECT (SELECT count(*) FROM {schema}.normalized_documents),
                       (SELECT count(*) FROM {schema}.document_company_matches),
                       (SELECT count(*) FROM {schema}.document_work),
                       (SELECT count(*) FROM {schema}.document_outbox)"""
        ).fetchone()


def test_duplicate_modes_and_new_version(worker_dsn):
    store = Store(worker_dsn)
    event, result = news()
    assert not store.completed(event)
    assert sum(store.save(event, result, MATCHES) for _ in range(10)) == 1
    event.processing_mode = "BACKFILL"
    event.collection_mode = None
    assert store.completed(event)
    assert not store.save(event, result, MATCHES)
    assert counts(worker_dsn) == (1, 1, 1, 1)

    with psycopg.connect(worker_dsn) as conn:
        stored, stock, symbol, payload = conn.execute(
            """SELECT d.result, m.stock_id, m.symbol, o.payload
               FROM ai.normalized_documents d JOIN ai.document_company_matches m USING (normalized_id)
               JOIN ai.document_outbox o USING (normalized_id) WHERE published_at IS NULL"""
        ).fetchone()
    assert stored == CASES["news_live"]["response"]
    assert (stock, symbol) == (101, "000001")
    assert payload["processing_mode"] == payload["collection_mode"] == "REALTIME"
    assert payload["causation_id"] == event.event_id

    event2, result2 = news(2)
    assert not store.completed(event2)
    assert store.save(event2, result2, MATCHES)
    assert counts(worker_dsn) == (2, 2, 2, 2)


def test_empty_and_multiple_candidates(worker_dsn):
    store = Store(worker_dsn)
    first, _ = news()
    second, _ = news(2)
    raw = CASES["news_live"]["request"]["input"]
    assert store.save(first, normalize(first, raw | {"content": "투자 계약이 없다."}), [])
    result = normalize(second, raw | {"content": "가상전자와 가상화학은 계약하지 않았다."})
    matches = [*MATCHES, Match(1, "NOT_FOUND")]
    assert store.save(second, result, matches)
    assert not store.save(second, result, matches)
    assert counts(worker_dsn) == (2, 2, 2, 2)
    with psycopg.connect(worker_dsn) as conn:
        rows = conn.execute(
            """SELECT d.document_version, m.candidate_index, m.status, m.stock_id
               FROM ai.normalized_documents d JOIN ai.document_company_matches m USING (normalized_id)
               ORDER BY m.candidate_index"""
        ).fetchall()
    assert rows == [(2, 0, "MATCHED", 101), (2, 1, "NOT_FOUND", None)]


def test_concurrent_claim(worker_dsn):
    store = Store(worker_dsn)
    event, result = news()
    ready = Barrier(6, timeout=10)

    def save(_):
        ready.wait()
        return store.save(event, result, MATCHES)

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(save, range(6))) == 1
    assert counts(worker_dsn) == (1, 1, 1, 1)


def _crash_at_commit(dsn, after):
    commit = psycopg.Connection.commit

    def crash(conn):
        if after:
            commit(conn)
        os._exit(77)

    psycopg.Connection.commit = crash
    Store(dsn).save(*news(), MATCHES)


@pytest.mark.parametrize("after", [False, True], ids=["before_commit", "before_offset"])
def test_crash_and_redelivery(worker_dsn, after):
    worker = get_context("spawn").Process(target=_crash_at_commit, args=(worker_dsn, after))
    worker.start()
    worker.join(timeout=20)
    if worker.is_alive():
        worker.kill()
        worker.join()
    assert worker.exitcode == 77
    assert counts(worker_dsn) == (int(after),) * 4
    store = Store(worker_dsn)
    event, result = news()
    assert store.completed(event) is after
    assert store.save(event, result, MATCHES) is not after
    assert counts(worker_dsn) == (1, 1, 1, 1)


def test_missing_and_invalid_matches_rollback(worker_dsn):
    store = Store(worker_dsn)
    event, result = news()
    with pytest.raises(ValueError):
        store.save(event, result, [])
    invalid = Match(0, "AMBIGUOUS", 101, "000001", "KOSPI")
    with pytest.raises(psycopg.errors.CheckViolation):
        store.save(event, result, [invalid])
    assert counts(worker_dsn) == (0, 0, 0, 0)
    assert store.save(event, result, [Match(0, "AMBIGUOUS")])


def test_snapshot_csv(worker_dsn, tmp_path, monkeypatch):
    header = "source,document_id,document_version\n"
    empty, output = tmp_path / "empty.csv", tmp_path / "keys.csv"
    assert export_keys(worker_dsn, empty)[1] == 0
    assert empty.read_text(encoding="utf-8") == header

    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(ROOT / "dart"))
    case = CASES["dart_correction"]
    event = Collected.model_validate(case["collected"])
    result = normalize(event, case["request"]["input"])
    event.raw_ref.document_id = "00000000000001"
    result.raw_ref.document_id = event.raw_ref.document_id
    store = Store(worker_dsn)
    for version in ("norm-1", "norm-2"):
        result.normalizer_version = version
        assert store.save(event, result, [Match(0, "NOT_FOUND")])
    assert store.save(*news(), MATCHES)
    assert store.save(*news(2), MATCHES)
    with pytest.raises(FileExistsError):
        export_keys(worker_dsn, empty)
    assert empty.read_text(encoding="utf-8") == header

    as_of, count = export_keys(worker_dsn, output)
    assert as_of.tzinfo is UTC
    assert count == 3
    assert output.read_text(encoding="utf-8") == (
        header + "DART,00000000000001,1\nPUBLISHER,101,1\nPUBLISHER,101,2\n"
    )
