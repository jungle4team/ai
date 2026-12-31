from copy import deepcopy
from hashlib import sha256
from struct import pack_into
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZIP_LZMA, ZIP_STORED, ZipFile
from zlib import crc32

import pytest

from app.news import archive
from app.news.disclosure import normalize_dart
from app.news.schemas import DartRequest
from tests.document_samples import CASES, ROOT, send


@pytest.mark.parametrize("key", ["dart_original", "dart_correction"])
def test_dart_contract(key, monkeypatch):
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(ROOT / "dart"))
    case = CASES[key]
    result = normalize_dart(DartRequest.model_validate(case["request"]))
    assert result.model_dump(mode="json") == case["response"]
    assert send(case["request"]) == case["response"]
    table = result.blocks[1]
    assert table.unit == "백만원"
    assert table.cells[-1].text == ("-1,200" if key == "dart_original" else "-1,250")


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


def write_member(tmp_path, dart, method, payload, mutate):
    metadata = dart["input"]["archive"]
    path = tmp_path / metadata["relative_path"]
    path.parent.mkdir()
    name = dart["raw_ref"]["document_id"] + ".XML"
    with ZipFile(path, "w", compression=method) as out:
        out.writestr(name, payload)
    data = bytearray(path.read_bytes())
    mutate(data, 30 + len(name))
    path.write_bytes(data)
    metadata.update(size_bytes=len(data), sha256=sha256(data).hexdigest())


@pytest.mark.parametrize("method", [ZIP_STORED, ZIP_DEFLATED, ZIP_BZIP2, ZIP_LZMA])
def test_false_member_size(tmp_path, dart, monkeypatch, method):
    monkeypatch.setattr(archive, "MAX_BYTES", 4096)
    xml = b"<DOCUMENT><BODY><P>123</P></BODY></DOCUMENT>"

    def forge(data, offset):
        central = data.rindex(b"PK\x01\x02")
        pack_into("<I", data, central + 16, crc32(xml))
        pack_into("<I", data, central + 24, len(xml))

    padding = 100 if method == ZIP_STORED else 1024 * 1024
    write_member(tmp_path, dart, method, xml + b" " * padding, forge)
    assert send(dart, 422)["code"] in {"INVALID_ARCHIVE", "UNSUPPORTED_FORMAT"}


def test_corrupt_lzma(tmp_path, dart):
    def corrupt(data, offset):
        data[offset + 9] ^= 255

    write_member(tmp_path, dart, ZIP_LZMA, b"<DOCUMENT><BODY><P>123</P></BODY></DOCUMENT>", corrupt)
    assert send(dart, 422)["code"] == "UNSUPPORTED_FORMAT"


def test_root_file(tmp_path, dart, monkeypatch):
    root = tmp_path / "root"
    root.touch()
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(root))
    assert send(dart, 503)["code"] == "TEMPORARY_UNAVAILABLE"
    monkeypatch.setenv("DART_ARCHIVE_ROOT", str(tmp_path))
    (tmp_path / dart["input"]["receipt_date"]).touch()
    assert send(dart, 422)["code"] == "INVALID_ARCHIVE"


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
