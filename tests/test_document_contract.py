import json
from copy import deepcopy
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import app
from app.news import router
from app.news.common import NormalizationError, body_hash, clean
from app.news.schemas import DartRequest, DartResponse, NewsRequest, NewsResponse
from tests.document_samples import CASES, URL, client, send


@pytest.mark.parametrize(
    ("key", "request_type", "response_type"),
    [
        ("news_live", NewsRequest, NewsResponse),
        ("news_initial", NewsRequest, NewsResponse),
        ("dart_original", DartRequest, DartResponse),
        ("dart_correction", DartRequest, DartResponse),
    ],
)
def test_contract_round_trip(key, request_type, response_type):
    case = CASES[key]
    document = request_type.model_validate(case["request"])
    result = response_type.model_validate(case["response"])
    assert document.model_dump(mode="json") == case["request"]
    assert result.model_dump(mode="json") == case["response"]
    assert body_hash(result.blocks) == result.body_hash


def test_preserve_content_until_parsed():
    raw = "  가상전자\r\n\t−3.2%  "
    case = CASES["news_live"]["request"]
    document = NewsRequest.model_validate(case | {"input": case["input"] | {"content": raw}})
    assert document.input.content == raw
    assert clean(document.input.content) == "가상전자 −3.2%"


@pytest.mark.parametrize(
    "bad", [{"schema_version": True}, {"extra": 1}, {"input": {}}, {"normalizer_version": ""}]
)
def test_invalid(bad):
    assert send(CASES["news_live"]["request"] | bad, 422)["code"] == "INVALID_INPUT"


def test_invalid_json_and_isolation():
    result = client.post(URL, content="{", headers={"content-type": "application/json"})
    assert result.status_code == 422
    assert UUID(result.json()["request_id"])
    assert "detail" in client.post("/agent/requests", json={}).json()
    assert "422" in app.openapi()["paths"][URL]["post"]["responses"]


@pytest.mark.parametrize(
    "body",
    [
        b'{"a":"\xff"}',
        json.dumps(CASES["news_live"]["request"])
        .replace('"schema_version": 1', '"schema_version": ' + "1" * 5000)
        .encode(),
        ("[" * 100000 + "]" * 100000).encode(),
    ],
)
def test_unparseable_body_is_local_invalid_input(body):
    result = client.post(URL, content=body, headers={"content-type": "application/json"})
    assert result.status_code == 422
    error = result.json()
    assert set(error) == {"schema_version", "request_id", "code", "message", "retryable"}
    assert error["schema_version"] == 1
    assert error["code"] == "INVALID_INPUT"
    assert error["retryable"] is False
    assert UUID(error["request_id"]).version == 4
    assert error["message"] == router.MESSAGES["INVALID_INPUT"]


def test_unparseable_body_other_route_unchanged():
    result = client.post(
        "/agent/requests", content=b'{"a":"\xff"}', headers={"content-type": "application/json"}
    )
    assert result.status_code == 400
    assert result.json() == {"detail": "There was an error parsing the body"}


def test_unexpected_parser_error_is_not_invalid_input(monkeypatch):
    def fail(document):
        raise RuntimeError("unexpected parser failure")

    monkeypatch.setattr(router, "normalize_news", fail)
    result = TestClient(app, raise_server_exceptions=False).post(URL, json=CASES["news_live"]["request"])
    assert result.status_code == 500


@pytest.mark.parametrize("change", [{"is_correction": False}, {"evidence_block": None}])
def test_disclosure_with_original_requires_correction_evidence(change):
    response = deepcopy(CASES["dart_correction"]["response"])
    response["disclosure"].update(change)
    with pytest.raises(ValidationError):
        DartResponse.model_validate(response)


def test_disclosure_without_original_has_no_new_constraints():
    response = deepcopy(CASES["dart_correction"]["response"])
    response["disclosure"].update(original_filing_id=None, is_correction=False, evidence_block=None)
    assert DartResponse.model_validate(response).disclosure.is_correction is False
    response["disclosure"].update(is_correction=True, evidence_block=0)
    assert DartResponse.model_validate(response).disclosure.evidence_block == 0


@pytest.mark.parametrize(
    ("key", "handler", "code", "status"),
    [
        ("news_initial", "normalize_news", "TEMPORARY_UNAVAILABLE", 503),
        ("dart_original", "normalize_dart", "INVALID_ARCHIVE", 422),
    ],
)
def test_parser_error_contract(monkeypatch, key, handler, code, status):
    def fail(document):
        raise NormalizationError(code)

    monkeypatch.setattr(router, handler, fail)
    result = send(CASES[key]["request"], status)
    assert result["code"] == code
    if status == 503:
        assert result == CASES["failure"]["error"]
