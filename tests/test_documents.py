import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from app.main import app

ROOT = Path(__file__).resolve().parents[1] / "docs/document-pipeline-v1"
CASES = json.loads((ROOT / "examples.json").read_text(encoding="utf8"))
URL = "/internal/v1/documents/normalize"
client = TestClient(app)


@pytest.fixture(autouse=True)
def samples(monkeypatch):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(ROOT / "dart"))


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


@pytest.mark.parametrize("key", ["news_live", "news_initial", "dart_original", "dart_correction"])
def test_contract(key):
    case = CASES[key]
    result = send(case["request"])
    assert result == case["response"]
    if key.startswith("dart"):
        table = result["blocks"][1]
        assert table["unit"] == "백만원"
        assert table["cells"][-1]["text"] == ("-1,200" if key == "dart_original" else "-1,250")


def news(content):
    payload = deepcopy(CASES["news_live"]["request"])
    payload["input"]["content"] = content
    return payload


def test_offsets_and_republication():
    raw = "가상전자\t 12월 30일 <b>−3.2%</b> &amp; 1,250억 원"
    content = (
        f'<div class="ad">😀</div>\r\n<p>  {raw}  </p><p>김민수 기자는 “계약을 체결하지 않았다”고 했다.</p>'
    )
    payload = news(content)
    first = send(payload)
    assert send(payload) == first
    one, two = first["blocks"]
    assert one["text"] == "가상전자 12월 30일 −3.2% & 1,250억 원"
    assert two["text"].startswith("김민수 기자는")
    loc = one["locator"]
    assert content[loc["start"] : loc["end"]] == raw
    payload["raw_ref"].update(source="NAVER", document_id="888")
    payload["input"].update(
        content="<p>광고</p>" + content, publisher="다른신문", url="https://example.org/b"
    )
    second = send(payload)
    assert first["body_hash"] == second["body_hash"]
    assert first["raw_ref"] != second["raw_ref"]
    assert second["blocks"][0]["locator"]["start"] == loc["start"] + len("<p>광고</p>")


@pytest.mark.parametrize(("before", "after"), [("−", "+"), ("체결하지 않았다", "체결했다")])
def test_material_change(before, after):
    sample = CASES["news_live"]
    assert (
        send(news(sample["request"]["input"]["content"].replace(before, after)))["body_hash"]
        != sample["response"]["body_hash"]
    )


def test_empty():
    content = "<script>무시</script><p>광고</p>\n홍길동 기자 abc@example.org\nⓒ 신문\n  "
    assert send(news(content), 422)["code"] == "EMPTY_BODY"


@pytest.mark.parametrize(
    "bad", [{"schema_version": True}, {"extra": 1}, {"input": {}}, {"normalizer_version": ""}]
)
def test_invalid(bad):
    assert send(news("기사") | bad, 422)["code"] == "INVALID_INPUT"


def test_invalid_json_and_isolation():
    result = client.post(URL, content="{", headers={"content-type": "application/json"})
    assert result.status_code == 422
    assert UUID(result.json()["request_id"])
    assert "detail" in client.post("/agent/requests", json={}).json()
    assert "422" in app.openapi()["paths"][URL]["post"]["responses"]


@pytest.fixture
def dart(tmp_path, monkeypatch):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(tmp_path))
    return deepcopy(CASES["dart_correction"]["request"])


def write_zip(tmp_path, dart, body, *, name=None, prefix="", corrupt=False):
    archive = dart["input"]["archive"]
    path = tmp_path / archive["relative_path"]
    path.parent.mkdir(exist_ok=True)
    with ZipFile(path, "w") as out:
        out.writestr(
            name or dart["raw_ref"]["document_id"] + ".XML",
            f"{prefix}<DOCUMENT><BODY>{body}</BODY></DOCUMENT>".encode(),
        )
    if corrupt:
        path.write_bytes(path.read_bytes().replace(b"123", b"124"))
    archive.update(size_bytes=path.stat().st_size, sha256=sha256(path.read_bytes()).hexdigest())
    return path


def test_merges(tmp_path, dart):
    write_zip(
        tmp_path,
        dart,
        """<SECTION-1><TITLE>계약</TITLE><SECTION-2><TITLE>세부</TITLE>
    <P>가상전자</P><P>금액 (단위: 백만원)</P><TABLE>
    <THEAD><TR><TH ROWSPAN="2">항목</TH><TH COLSPAN="2">비교</TH></TR>
    <TR><TH>전</TH><TH>후</TH></TR></THEAD>
    <TBODY><TR><TD>증감</TD><TD/><TD>-1,250</TD></TR></TBODY></TABLE>
    <P>끝</P></SECTION-2></SECTION-1>""",
    )
    dart["input"]["stock_code"] = None
    result = send(dart)
    assert result["company_candidates"][0]["stock_code"] is None
    _, table, last = result["blocks"]
    assert last["locator"]["xpath"].endswith("/SECTION-2[1]/P[3]")
    assert table["section_path"] == ["계약", "세부"]
    assert table["cells"][0]["row_span"] == table["cells"][1]["column_span"] == 2
    assert table["cells"][2]["column"] == 1
    assert table["cells"][-2]["text"] == ""
    assert table["cells"][-1]["column"] == 2
    expected = "가상전자\n\n금액\n백만원\n항목\t비교\t\n\t전\t후\n증감\t\t-1,250\n\n끝"
    assert result["body_hash"] == sha256(expected.encode()).hexdigest()


@pytest.mark.parametrize(
    "value",
    [
        "관련 20261228000001",
        "정정 대상 접수번호 20261228000001, 20261228000003",
        "정정 대상 접수번호 20261229000002",
        "정정 대상 접수번호 미상",
    ],
)
def test_uncertain(tmp_path, dart, value):
    write_zip(tmp_path, dart, f"<P>{value}</P>")
    data = send(dart)["disclosure"]
    assert data["is_correction"]
    assert data["original_filing_id"] is data["evidence_block"] is None


def test_missing_then_corrupt_then_valid(tmp_path, dart):
    assert send(dart, 503)["code"] == "TEMPORARY_UNAVAILABLE"
    write_zip(tmp_path, dart, "<P>123</P>", corrupt=True)
    assert send(dart, 422)["code"] == "INVALID_ARCHIVE"
    write_zip(tmp_path, dart, "<P>123</P>", name="20261228000001.xml")
    assert send(dart, 422)["code"] == "INVALID_ARCHIVE"
    path = write_zip(tmp_path, dart, "<P>123</P>")
    assert send(dart)["blocks"][0]["text"] == "123"
    archive = dart["input"]["archive"]
    archive["relative_path"] = archive["relative_path"].replace(".zip", "." + archive["sha256"] + ".zip")
    path.rename(tmp_path / archive["relative_path"])
    assert send(dart)["blocks"][0]["text"] == "123"


@pytest.mark.parametrize("changes", [{"size_bytes": 1}, {"sha256": "0" * 64}])
def test_metadata(tmp_path, dart, changes):
    write_zip(tmp_path, dart, "<P>123</P>")
    dart["input"]["archive"].update(changes)
    assert send(dart, 422)["code"] == "INVALID_ARCHIVE"


def test_external_resources(tmp_path, dart):
    write_zip(
        tmp_path, dart, "<P>&read;</P>", prefix='<!DOCTYPE DOCUMENT [<!ENTITY read SYSTEM "file:///fake">]>'
    )
    assert send(dart, 422)["code"] == "UNSUPPORTED_FORMAT"


def test_escape(tmp_path, dart):
    archive = dart["input"]["archive"]
    target = tmp_path / archive["relative_path"]
    target.parent.symlink_to(ROOT / "dart" / target.parent.name, target_is_directory=True)
    assert send(dart, 422)["code"] == "INVALID_ARCHIVE"
    for path in ("../a.zip", "/tmp/a.zip"):
        archive["relative_path"] = path
        assert send(dart, 422)["code"] == "INVALID_INPUT"


def test_inline_credit_and_wrapped_html():
    content = "<p>[예시일보 홍길동 기자] 기업은\n  +2% 상승했다. ⓒ 예시일보</p>"
    (block,) = send(news(content))["blocks"]
    assert block["text"] == "기업은 +2% 상승했다."
    loc = block["locator"]
    assert content[loc["start"] : loc["end"]] == "기업은\n  +2% 상승했다."


def test_plain_article_without_companies():
    payload = news("12월 30일 광고 매출은 감소하지 않았다.\n김민수 기자는 상황을 설명했다.")
    payload["normalizer_version"] = "norm-1-test"
    result = send(payload)
    assert result["normalizer_version"] == payload["normalizer_version"]
    assert result["company_candidates"] == []
    assert len(result["blocks"]) == 2


def test_unrelated_reference(tmp_path, dart):
    dart["input"]["report_name"] = "계약 종료"
    write_zip(tmp_path, dart, "<P>최초 공시 접수번호 20261228000001</P>")
    result = send(dart)["disclosure"]
    assert result["is_correction"] is False
    assert result["original_filing_id"] is None


def test_table_evidence_and_no_unit(tmp_path, dart):
    write_zip(
        tmp_path,
        dart,
        """<P>가상전자</P><CAPTION>접수 현황</CAPTION>
        <TABLE><TR><TD>정정 대상 접수번호</TD><TD>20261228000001</TD></TR></TABLE>""",
    )
    result = send(dart)
    assert result["disclosure"]["evidence_block"] == 1
    assert result["blocks"][1]["title"] == "접수 현황"
    assert result["blocks"][1]["unit"] is None


def test_missing_root(monkeypatch, dart):
    monkeypatch.delenv("DART_ARCHIVE_ROOT")
    dart["request_id"] = CASES["failure"]["error"]["request_id"]
    assert send(dart, 503) == CASES["failure"]["error"]


def test_not_a_zip(tmp_path, dart):
    path = write_zip(tmp_path, dart, "<P>123</P>")
    path.write_bytes(b"corrupt")
    dart["input"]["archive"].update(size_bytes=7, sha256=sha256(b"corrupt").hexdigest())
    assert send(dart, 422)["code"] == "INVALID_ARCHIVE"
