"""문서 분석의 저장·선점 규칙(#78). 분석 함수는 가짜를 쓰고 LLM은 부르지 않는다."""

import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from app.analysis import __main__ as command
from app.analysis.runner import Analyzer, run
from app.analysis.store import Result, Store
from app.document_worker.events import Collected
from app.document_worker.source import normalize
from app.document_worker.stocks import Match
from app.document_worker.store import Store as WorkerStore
from tests.test_worker_store import CASES, MATCHES, ROOT, news

PROJECT = Path(__file__).resolve().parents[1]
SINCE = date(2026, 1, 1)
EVENT = {"type": "SUPPLY_CONTRACT", "status": "CONFIRMED", "facts": []}


def analysis_cli(dsn, *args):
    return subprocess.run(
        [sys.executable, "-m", "app.analysis", *args],
        cwd=PROJECT,
        env=os.environ | {"AI_DATABASE_URL": dsn},
        capture_output=True,
        text=True,
    )


@pytest.fixture
def dsn(worker_dsn):
    """뉴스 1건이 정제돼 있고 분석 표가 있는 DB."""
    assert WorkerStore(worker_dsn).save(*news(), MATCHES)
    assert analysis_cli(worker_dsn, "migrate").returncode == 0
    return worker_dsn


class Fake:
    """부른 문서를 남기는 가짜 분석 함수."""

    def __init__(self, error=None, version="test-1"):
        self.documents = []
        self.error = error
        self.version = version

    def __call__(self, document):
        self.documents.append(document)
        if self.error:
            raise self.error
        return Result(events=[EVENT], summary="한 줄")

    @property
    def analyzer(self):
        return Analyzer(self.version, self)


def analyze(dsn, fake, document_type="NEWS", since=SINCE, limit=100):
    return run(Store(dsn), fake.analyzer, document_type, since, limit)


def rows(dsn, columns="status, attempts"):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            f"SELECT {columns} FROM ai.document_analysis ORDER BY document_version, analyzer_version"
        ).fetchall()


def view(dsn):
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT * FROM ai.briefing_documents_v1 ORDER BY source, document_id").fetchall()


def age(dsn, minutes):
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE ai.document_analysis SET started_at = now() - %s * interval '1 minute'", (minutes,)
        )


def test_migrate_needs_the_worker_tables_and_can_run_twice(document_db):
    failed = analysis_cli(document_db, "migrate")
    assert failed.returncode != 0
    assert "app.document_worker migrate" in failed.stderr

    with psycopg.connect(document_db) as conn:
        conn.execute((PROJECT / "app/document_worker/001_documents.sql").read_text(encoding="utf-8"))
    assert analysis_cli(document_db, "migrate").returncode == 0
    assert analysis_cli(document_db, "migrate").returncode == 0
    assert rows(document_db) == []


def test_analyzer_reads_the_normalized_document_and_result_is_saved(dsn):
    fake = Fake()
    assert analyze(dsn, fake) == {"DONE": 1}

    [document] = fake.documents
    case = CASES["news_live"]
    assert (document.source, document.document_id, document.document_version) == ("PUBLISHER", "101", 1)
    assert document.document_type == "NEWS"
    assert document.title == case["request"]["input"]["title"]
    assert document.publisher == case["request"]["input"]["publisher"]
    assert document.symbols == ["000001"]
    assert document.blocks == case["response"]["blocks"]
    assert rows(dsn, "status, attempts, events, summary, body_hash, analyzer_version") == [
        ("DONE", 1, [EVENT], "한 줄", case["response"]["body_hash"], "test-1")
    ]
    assert rows(dsn, "finished_at IS NOT NULL, error_code") == [(True, None)]


def test_second_run_does_not_analyze_again(dsn):
    fake = Fake()
    analyze(dsn, fake)
    assert analyze(dsn, fake) == {}
    assert len(fake.documents) == 1
    assert rows(dsn) == [("DONE", 1)]


def test_only_one_claim_wins(dsn):
    store = Store(dsn)
    [document] = store.pending("test-1", "NEWS", SINCE, 100)
    ready = Barrier(6, timeout=10)

    def claim(_):
        ready.wait()
        return store.claim(document, "test-1")

    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(claim, range(6)))
    assert sorted(claims, key=str) == [1, None, None, None, None, None]


def test_document_claimed_by_another_run_is_left_alone(dsn):
    store = Store(dsn)
    [document] = store.pending("test-1", "NEWS", SINCE, 100)
    assert store.claim(document, "test-1") == 1

    fake = Fake()
    assert analyze(dsn, fake) == {}
    assert fake.documents == []


def test_list_taken_before_another_run_finished_does_not_call_twice(dsn, monkeypatch):
    store = Store(dsn)
    stale = store.pending("test-1", "NEWS", SINCE, 100)
    analyze(dsn, Fake())

    monkeypatch.setattr(store, "pending", lambda *args: stale)
    fake = Fake()
    assert run(store, fake.analyzer, "NEWS", SINCE, 100) == {"SKIPPED": 1}
    assert fake.documents == []
    assert rows(dsn) == [("DONE", 1)]


def test_list_taken_before_another_run_failed_does_not_retry_at_once(dsn, monkeypatch):
    store = Store(dsn)
    listed = store.pending("test-1", "NEWS", SINCE, 100)
    analyze(dsn, Fake(error=RuntimeError()))

    monkeypatch.setattr(store, "pending", lambda *args: listed)
    fake = Fake()
    assert run(store, fake.analyzer, "NEWS", SINCE, 100) == {"SKIPPED": 1}
    assert fake.documents == []
    assert rows(dsn) == [("FAILED", 1)]


def test_failure_keeps_the_feed_and_is_retried_up_to_four_times(dsn):
    before = view(dsn)
    broken = Fake(error=RuntimeError("응답 본문"))
    for attempt in range(1, 5):
        assert analyze(dsn, broken) == {"FAILED": 1}
        assert rows(dsn, "status, attempts, error_code, events") == [("FAILED", attempt, "RuntimeError", [])]
    assert analyze(dsn, broken) == {}
    assert len(broken.documents) == 4
    assert view(dsn) == before


def test_success_after_failure_clears_the_error(dsn):
    analyze(dsn, Fake(error=ValueError()))
    assert analyze(dsn, Fake()) == {"DONE": 1}
    assert rows(dsn, "status, attempts, error_code") == [("DONE", 2, None)]


def test_one_failure_does_not_stop_the_rest(dsn):
    WorkerStore(dsn).save(*other_news(), MATCHES)

    def fail_first(document):
        if document.document_id == "101":
            raise RuntimeError
        return Result()

    counts = run(Store(dsn), Analyzer("test-1", fail_first), "NEWS", SINCE, 100)
    assert counts == {"FAILED": 1, "DONE": 1}


def test_stuck_run_is_taken_over_and_its_late_result_is_dropped(dsn):
    store = Store(dsn)
    [document] = store.pending("test-1", "NEWS", SINCE, 100)
    first = store.claim(document, "test-1")

    age(dsn, 4)
    assert store.pending("test-1", "NEWS", SINCE, 100) == []
    assert store.claim(document, "test-1") is None

    age(dsn, 6)
    assert analyze(dsn, Fake()) == {"DONE": 1}
    assert not store.fail(document, "test-1", first, "RuntimeError")
    assert not store.finish(document, "test-1", first, Result(summary="늦게 온 결과"))
    assert rows(dsn, "status, attempts, summary") == [("DONE", 2, "한 줄")]


def test_old_result_is_dropped_while_the_takeover_is_still_running(dsn):
    store = Store(dsn)
    [document] = store.pending("test-1", "NEWS", SINCE, 100)
    first = store.claim(document, "test-1")
    age(dsn, 6)
    [stuck] = store.pending("test-1", "NEWS", SINCE, 100)
    second = store.claim(stuck, "test-1")

    assert not store.fail(document, "test-1", first, "RuntimeError")
    assert not store.finish(document, "test-1", first, Result(summary="늦게 온 결과"))
    assert store.finish(stuck, "test-1", second, Result(summary="새 결과"))
    assert rows(dsn, "status, attempts, summary, error_code") == [("DONE", 2, "새 결과", None)]


@pytest.mark.parametrize("error", [None, ValueError()], ids=["late_success", "late_failure"])
def test_result_of_a_taken_over_run_is_counted_as_skipped(dsn, error):
    def slow(document):
        age(dsn, 6)
        assert analyze(dsn, Fake()) == {"DONE": 1}
        if error:
            raise error
        return Result(summary="늦게 온 결과")

    assert run(Store(dsn), Analyzer("test-1", slow), "NEWS", SINCE, 100) == {"SKIPPED": 1}
    assert rows(dsn, "status, attempts, summary, error_code") == [("DONE", 2, "한 줄", None)]


def test_stuck_run_that_finishes_before_the_takeover_is_kept(dsn):
    store = Store(dsn)
    [document] = store.pending("test-1", "NEWS", SINCE, 100)
    first = store.claim(document, "test-1")
    age(dsn, 6)
    [stuck] = store.pending("test-1", "NEWS", SINCE, 100)

    assert store.finish(document, "test-1", first, Result(summary="늦었지만 먼저 끝남"))
    assert store.claim(stuck, "test-1") is None
    assert rows(dsn) == [("DONE", 1)]


def test_new_analyzer_version_analyzes_again(dsn):
    analyze(dsn, Fake())
    assert analyze(dsn, Fake(version="test-2")) == {"DONE": 1}
    assert rows(dsn, "analyzer_version, attempts") == [("test-1", 1), ("test-2", 1)]


def test_only_the_latest_document_version_is_analyzed(dsn):
    WorkerStore(dsn).save(*news(2), MATCHES)
    fake = Fake()
    assert analyze(dsn, fake) == {"DONE": 1}
    assert [d.document_version for d in fake.documents] == [2]


def renormalize(dsn, body_hash=None):
    """같은 원문 버전에 새 정제본 행을 더한다. body_hash를 주면 본문이 달라진 것이다."""
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """INSERT INTO ai.normalized_documents
               (normalized_id, source, document_id, document_version, document_type, processing_mode,
                normalizer_version, body_hash, result, title, published_date, created_at)
               SELECT gen_random_uuid(), source, document_id, document_version, document_type,
                      processing_mode, normalizer_version || '-next', coalesce(%s::char(64), body_hash),
                      result, title, published_date, now() + interval '1 second'
               FROM ai.normalized_documents""",
            (body_hash,),
        )


def test_renormalized_body_is_not_analyzed_again(dsn):
    analyze(dsn, Fake())
    renormalize(dsn)
    fake = Fake()
    assert analyze(dsn, fake) == {}
    assert fake.documents == []


def test_changed_body_of_the_same_version_is_analyzed_again(dsn):
    analyze(dsn, Fake())
    renormalize(dsn, body_hash="a" * 64)
    assert analyze(dsn, Fake()) == {"DONE": 1}
    original = CASES["news_live"]["response"]["body_hash"]
    assert sorted(rows(dsn, "body_hash, status, attempts")) == sorted(
        [(original, "DONE", 1), ("a" * 64, "DONE", 1)]
    )


def test_type_since_and_limit_narrow_the_targets(dsn, monkeypatch):
    save_dart(dsn, monkeypatch)
    WorkerStore(dsn).save(*other_news(), MATCHES)

    fake = Fake()
    assert analyze(dsn, fake, "DISCLOSURE") == {"DONE": 1}
    assert [d.source for d in fake.documents] == ["DART"]

    assert analyze(dsn, Fake(), since=date(2030, 1, 1)) == {}
    assert analyze(dsn, Fake(), limit=1) == {"DONE": 1}
    assert analyze(dsn, Fake(), limit=1) == {"DONE": 1}
    assert analyze(dsn, Fake(), limit=1) == {}


def test_command_runs_the_analyzer_registered_for_the_type(dsn, monkeypatch, capsys):
    in_process(monkeypatch, dsn)
    fake = Fake()
    monkeypatch.setitem(command.ANALYZERS, "NEWS", fake.analyzer)
    arguments = ["run", "--type", "NEWS", "--since", "2026-01-01", "--limit", "10"]
    command.main(arguments)
    command.main(arguments)
    assert capsys.readouterr().out.splitlines() == ["done=1 failed=0 skipped=0", "done=0 failed=0 skipped=0"]
    assert len(fake.documents) == 1
    assert rows(dsn) == [("DONE", 1)]


def test_documented_grants_are_enough_for_the_analysis_account(dsn):
    role = "analysis_" + uuid4().hex
    with psycopg.connect(dsn) as conn:
        conn.execute(f"CREATE ROLE {role} LOGIN")
        conn.execute(f"GRANT USAGE ON SCHEMA ai TO {role}")
        conn.execute(f"GRANT SELECT ON ai.briefing_documents_v1, ai.normalized_documents TO {role}")
        conn.execute(f"GRANT SELECT, INSERT, UPDATE ON ai.document_analysis TO {role}")
    assert analyze(make_conninfo(dsn, user=role), Fake()) == {"DONE": 1}


def test_documented_query_reads_only_the_done_row_of_one_analyzer_version(dsn):
    analyze(dsn, Fake())
    analyze(dsn, Fake(error=RuntimeError(), version="test-2"))
    document = (PROJECT / "docs/document-analysis.md").read_text(encoding="utf-8")
    [query] = [
        block
        for block in re.findall(r"```sql\n(.*?)```", document, re.DOTALL)
        if "FROM ai.briefing_documents_v1" in block
    ]
    with psycopg.connect(dsn) as conn:
        assert len(conn.execute(query.replace("<분석기 버전>", "test-1")).fetchall()) == 1
        assert conn.execute(query.replace("<분석기 버전>", "test-2")).fetchall() == []


def test_command_without_an_analyzer_writes_nothing(dsn, monkeypatch):
    in_process(monkeypatch, dsn)
    monkeypatch.delitem(command.ANALYZERS, "DISCLOSURE", raising=False)
    with pytest.raises(SystemExit, match="DISCLOSURE"):
        command.main(["run", "--type", "DISCLOSURE", "--since", "2026-01-01"])
    assert rows(dsn) == []


def in_process(monkeypatch, dsn):
    """main()을 같은 프로세스에서 부른다. 개발자의 .env가 다른 테스트에 섞이지 않게 읽지 않는다."""
    monkeypatch.setenv("AI_DATABASE_URL", dsn)
    monkeypatch.setattr(command, "load_dotenv", lambda *_: None)


def other_news():
    """같은 샘플에서 문서 ID만 다른 두 번째 뉴스."""
    case = CASES["news_live"]
    event = Collected.model_validate(case["collected"])
    event.raw_ref.document_id = "102"
    event.event_id = "00000000-0000-4000-8000-000000000102"
    raw = case["request"]["input"]
    result = normalize(event, raw)
    result.company_candidates = news()[2].company_candidates
    return event, raw, result


def save_dart(dsn, monkeypatch):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(ROOT / "dart"))
    case = CASES["dart_correction"]
    event = Collected.model_validate(case["collected"])
    raw = case["request"]["input"]
    assert WorkerStore(dsn).save(event, raw, normalize(event, raw), [Match(0, "NOT_FOUND")])
