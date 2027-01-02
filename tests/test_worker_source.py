import json
from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from app.document_worker import source
from app.document_worker.events import Collected, ProcessingError, normalized_event
from app.document_worker.source import normalize, read_input

DOCS = Path("docs/document-pipeline-v1")
CASES = json.loads((DOCS / "examples.json").read_text(encoding="utf-8"))
NEWS = CASES["news_live"]


@pytest.mark.parametrize("name", ["news_live", "news_initial", "dart_original", "dart_correction"])
def test_crawler_to_normalized(monkeypatch, name):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(DOCS / "dart"))
    case = CASES[name]
    event = Collected.model_validate(case["collected"])
    assert event.key == case["key"]
    result = normalize(event, case["request"]["input"])
    expected = case["response"]
    if event.raw_ref.document_type == "NEWS":
        expected = expected | {"company_candidates": []}  # processor가 종목 사전으로 채운다
    assert result.model_dump() == expected
    payload = normalized_event(event, result)
    assert UUID(payload["event_id"]) != UUID(event.event_id)
    assert UUID(payload["normalized_id"]) != UUID(payload["event_id"])
    expected = case["normalized"] | {k: payload[k] for k in ("event_id", "occurred_at", "normalized_id")}
    assert payload == expected


def test_v1_requires_explicit_modes_and_rejects_unknown_fields():
    for change in ({"processing_mode": None}, {"content": "본문"}, {"schema_version": True}):
        with pytest.raises(ValidationError):
            Collected.model_validate(NEWS["collected"] | change)


def test_validated_input_and_response(monkeypatch):
    event = Collected.model_validate(NEWS["collected"])
    raw = NEWS["request"]["input"]
    with pytest.raises(ProcessingError) as error:
        normalize(event, raw | {"content": None})
    assert not error.value.retryable
    response = normalize(event, raw)
    response.normalizer_version = "unknown"
    monkeypatch.setattr(source, "normalize_news", lambda request: response)
    with pytest.raises(ProcessingError, match="버전 불일치"):
        normalize(event, raw)


def test_archive_missing_then_corrupt(monkeypatch, tmp_path):
    case = CASES["dart_correction"]
    event = Collected.model_validate(case["collected"])
    raw = case["request"]["input"]
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(tmp_path))
    with pytest.raises(ProcessingError) as error:
        normalize(event, raw)
    assert error.value.retryable
    archive = tmp_path / raw["archive"]["relative_path"]
    archive.parent.mkdir()
    archive.write_bytes(bytes(raw["archive"]["size_bytes"]))
    with pytest.raises(ProcessingError) as error:
        normalize(event, raw)
    assert not error.value.retryable and error.value.code == "INVALID_ARCHIVE"


def test_exact_read_only_version(document_db):
    event = Collected.model_validate(NEWS["collected"])
    raw = NEWS["request"]["input"]
    with psycopg.connect(document_db) as conn:
        conn.execute("CREATE SCHEMA pipeline")
        conn.execute("""CREATE TABLE pipeline.versions (
            source text, document_id text, document_version int,
            document_type text, collection_mode text, input jsonb)""")
        conn.execute("CREATE VIEW pipeline.document_versions AS SELECT * FROM pipeline.versions")
        conn.execute(
            """INSERT INTO pipeline.versions VALUES
               ('PUBLISHER','101',2,'NEWS','REALTIME','{}'),
               ('PUBLISHER','101',1,'NEWS','REALTIME',%s)""",
            (Jsonb(raw),),
        )
    assert read_input(document_db, event) == raw
    with pytest.raises(ProcessingError) as error:
        read_input(document_db, event.model_copy(update={"collection_mode": None}))
    assert not error.value.retryable
    event.raw_ref.document_version = 3
    with pytest.raises(ProcessingError) as error:
        read_input(document_db, event)
    assert error.value.retryable
