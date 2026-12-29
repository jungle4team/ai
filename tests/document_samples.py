"""정규화 계약의 합성 샘플과 실제 FastAPI 요청 도우미."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app

ROOT = Path(__file__).resolve().parents[1] / "docs/document-pipeline-v1"
CASES = json.loads((ROOT / "examples.json").read_text(encoding="utf8"))
URL = "/internal/v1/documents/normalize"
client = TestClient(app)


def send(payload, status=200):
    response = client.post(URL, json=payload)
    assert response.status_code == status
    result = response.json()
    assert result["request_id"] == payload["request_id"]
    if status != 200:
        assert set(result) == {"request_id", "schema_version", "code", "message", "retryable"}
        assert result["retryable"] == (status == 503)
        assert "/" not in result["message"]
    return result
