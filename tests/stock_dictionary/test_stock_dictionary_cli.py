"""문서에 적은 재현 명령이 그대로 동작하는지 확인한다."""

import json
from pathlib import Path

import pytest

from app.stock_dictionary.__main__ import main

SYNTHETIC = str(Path(__file__).with_name("synthetic.json"))


def run(capsys, store, *arguments):
    code = main(["--store", str(store), *arguments])
    captured = capsys.readouterr()
    return code, json.loads(captured.out or captured.err)


def test_refresh_lookup_failure_and_rollback(capsys, tmp_path):
    store = tmp_path / "store"
    assert run(capsys, store, "status")[0] == 1

    refresh = ["refresh", "--pages", SYNTHETIC, "--aliases", SYNTHETIC]
    refresh += ["--min-per-market", "1"]
    code, first = run(capsys, store, *refresh, "--observed-at", "2026-12-30T00:00:00Z")
    assert (code, first["status"]) == (0, "PUBLISHED")

    code, found = run(capsys, store, "lookup", "별빛", "--on", "2026-12-30")
    assert found["outcome"] == "MULTIPLE"
    assert [c["stock_id"] for c in found["candidates"]] == [102, 103]
    assert "가상엔솔" in run(capsys, store, "terms")[1]["terms"]

    # 기본 최소 건수(500)에 걸려 실패해도 직전 버전으로 조회한다.
    failing = ["refresh", "--pages", SYNTHETIC, "--aliases", SYNTHETIC]
    code, error = run(capsys, store, *failing)
    assert (code, error["error"]) == (1, "TOO_FEW_STOCKS")
    status = run(capsys, store, "status")[1]
    assert status["usable_version"] == first["dictionary_version"]
    assert status["last_refresh"]["code"] == "TOO_FEW_STOCKS"

    assert run(capsys, store, "rollback")[1]["error"] == "NO_PREVIOUS"
    versions = run(capsys, store, "versions")[1]["versions"]
    assert [v["active"] for v in versions] == [True]


def test_store_is_required(monkeypatch):
    monkeypatch.delenv("STOCK_DICTIONARY_DIR", raising=False)
    with pytest.raises(SystemExit):
        main(["status"])


def test_observed_at_is_only_for_synthetic_files(capsys, tmp_path):
    arguments = ["refresh", "--base-url", "http://localhost:1", "--aliases", SYNTHETIC]
    code, error = run(capsys, tmp_path, *arguments, "--observed-at", "2026-12-30T00:00:00Z")
    assert (code, error["error"]) == (1, "INVALID_ARGUMENT")
