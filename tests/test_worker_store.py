import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from hashlib import sha256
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
from app.news.schemas import Candidate

ROOT = Path(__file__).resolve().parents[1] / "docs/document-pipeline-v1"
CASES = json.loads((ROOT / "examples.json").read_text(encoding="utf-8"))
MATCHES = [Match(0, "MATCHED", 101, "000001", "KOSPI")]


def news(version=1):
    case = CASES["news_live"]
    event = Collected.model_validate(case["collected"])
    event.raw_ref.document_version = version
    if version != 1:
        event.event_id = str(uuid4())
    raw = case["request"]["input"]
    result = normalize(event, raw)
    result.company_candidates = [Candidate(**c) for c in case["response"]["company_candidates"]]
    return event, raw, result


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
    event, raw, result = news()
    assert not store.completed(event)
    assert sum(store.save(event, raw, result, MATCHES) for _ in range(10)) == 1
    event.processing_mode = "BACKFILL"
    event.collection_mode = None
    assert store.completed(event)
    assert not store.save(event, raw, result, MATCHES)
    assert counts(worker_dsn) == (1, 1, 1, 1)

    with psycopg.connect(worker_dsn) as conn:
        stored, stock, symbol, payload = conn.execute(
            """SELECT d.result, m.stock_id, m.symbol, o.payload
               FROM ai.normalized_documents d JOIN ai.document_company_matches m USING (normalized_id)
               JOIN ai.document_outbox o USING (normalized_id) WHERE o.published_at IS NULL"""
        ).fetchone()
    assert stored == CASES["news_live"]["response"]
    assert (stock, symbol) == (101, "000001")
    assert payload["processing_mode"] == payload["collection_mode"] == "REALTIME"
    assert payload["causation_id"] == event.event_id

    event2, raw2, result2 = news(2)
    assert not store.completed(event2)
    assert store.save(event2, raw2, result2, MATCHES)
    assert counts(worker_dsn) == (2, 2, 2, 2)


def test_empty_and_multiple_candidates(worker_dsn):
    store = Store(worker_dsn)
    first, _, _ = news()
    second, _, _ = news(2)
    raw = CASES["news_live"]["request"]["input"]
    assert store.save(first, raw, normalize(first, raw | {"content": "투자 계약이 없다."}), [])
    result = normalize(second, raw | {"content": "가상전자와 가상화학은 계약하지 않았다."})
    result.company_candidates = [
        Candidate(name=name, corp_code=None, stock_code=None, block_index=0)
        for name in ("가상전자", "가상화학")
    ]
    matches = [*MATCHES, Match(1, "NOT_FOUND")]
    assert store.save(second, raw, result, matches)
    assert not store.save(second, raw, result, matches)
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
    event, raw, result = news()
    ready = Barrier(6, timeout=10)

    def save(_):
        ready.wait()
        return store.save(event, raw, result, MATCHES)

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
    event, raw, result = news()
    assert store.completed(event) is after
    assert store.save(event, raw, result, MATCHES) is not after
    assert counts(worker_dsn) == (1, 1, 1, 1)


def test_missing_and_invalid_matches_rollback(worker_dsn):
    store = Store(worker_dsn)
    event, raw, result = news()
    with pytest.raises(ValueError):
        store.save(event, raw, result, [])
    invalid = Match(0, "AMBIGUOUS", 101, "000001", "KOSPI")
    with pytest.raises(psycopg.errors.CheckViolation):
        store.save(event, raw, result, [invalid])
    assert counts(worker_dsn) == (0, 0, 0, 0)
    assert store.save(event, raw, result, [Match(0, "AMBIGUOUS")])


def test_snapshot_csv(worker_dsn, tmp_path, monkeypatch):
    header = "source,document_id,document_version\n"
    empty, output = tmp_path / "empty.csv", tmp_path / "keys.csv"
    assert export_keys(worker_dsn, empty)[1] == 0
    assert empty.read_text(encoding="utf-8") == header

    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(ROOT / "dart"))
    case = CASES["dart_correction"]
    event = Collected.model_validate(case["collected"])
    raw = case["request"]["input"]
    result = normalize(event, raw)
    event.raw_ref.document_id = "00000000000001"
    result.raw_ref.document_id = event.raw_ref.document_id
    store = Store(worker_dsn)
    for version in ("norm-1", "norm-2"):
        result.normalizer_version = version
        assert store.save(event, raw, result, [Match(0, "NOT_FOUND")])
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


def documents(dsn):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            """SELECT title, publisher, original_url, published_date, published_at, body_text, body_hash
               FROM ai.normalized_documents ORDER BY source, document_id"""
        ).fetchall()


def test_stores_what_the_list_and_detail_show(worker_dsn, monkeypatch):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(ROOT / "dart"))
    store = Store(worker_dsn)
    assert store.save(*news(), MATCHES)
    case = CASES["dart_correction"]
    event = Collected.model_validate(case["collected"])
    raw = case["request"]["input"]
    assert raw["published_at"] is None
    assert store.save(event, raw, normalize(event, raw), [Match(0, "NOT_FOUND")])

    dart, article = documents(worker_dsn)
    assert dart[:5] == (
        "가상전자 [기재정정]단일판매·공급계약",
        "OpenDART",
        f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={event.raw_ref.document_id}",
        date(2026, 12, 29),
        None,
    )
    assert article[:5] == (
        "가상전자 실적 발표",
        "예시일보",
        "https://example.org/news/101",
        date(2026, 12, 30),
        datetime(2026, 12, 30, tzinfo=UTC),
    )
    for *_, body_text, body_hash in (dart, article):
        assert sha256(body_text.encode()).hexdigest() == body_hash


def test_titles_are_readable_and_dates_are_korean(worker_dsn, monkeypatch):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(ROOT / "dart"))
    store = Store(worker_dsn)
    event, raw, result = news()
    # 수집 자료의 모양: 특수문자 표기와 겹친 공백. 꺾쇠 글자는 제목의 일부다.
    raw = raw | {"title": "&#91;속보&#93;  가상전자 매각설<NYT>\n", "published_at": "2026-12-31T15:30:00Z"}
    assert store.save(event, raw, result, MATCHES)
    case = CASES["dart_correction"]
    event = Collected.model_validate(case["collected"])
    raw = case["request"]["input"]
    result = normalize(event, raw)
    padded = raw | {"report_name": "주식소각결정              "}
    assert store.save(event, padded, result, [Match(0, "NOT_FOUND")])

    dart, article = documents(worker_dsn)
    assert dart[0] == "가상전자 주식소각결정"
    assert (article[0], article[3]) == ("[속보] 가상전자 매각설<NYT>", date(2027, 1, 1))


def test_news_replay_adds_one_new_normalization(worker_dsn):
    store = Store(worker_dsn)
    event, raw, result = news()
    old = result.model_copy(update={"normalizer_version": "norm-2"})
    assert store.save(event, raw, old, MATCHES)
    assert not store.completed(event)
    assert result.normalizer_version == "norm-3"
    assert store.save(event, raw, result, MATCHES)
    assert store.completed(event)
    assert not store.save(event, raw, result, MATCHES)
    assert counts(worker_dsn) == (2, 2, 2, 2)
