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


def write_raw(tmp_path, dart, data):
    """Store the member exactly as given, so that it need not be DART XML."""
    metadata = dart["input"]["archive"]
    path = tmp_path / metadata["relative_path"]
    path.parent.mkdir(exist_ok=True)
    with ZipFile(path, "w") as out:
        out.writestr(dart["raw_ref"]["document_id"] + ".xml", data)
    metadata.update(size_bytes=path.stat().st_size, sha256=sha256(path.read_bytes()).hexdigest())
    return path


def normalized(tmp_path, dart, data):
    """The function and the HTTP route must agree on every recovered document."""
    write_raw(tmp_path, dart, data.encode() if isinstance(data, str) else data)
    result = normalize_dart(DartRequest.model_validate(dart)).model_dump(mode="json")
    assert send(dart) == result
    return result


def filing(body):
    return f'<html><head><meta charset="utf-8"><title>머리 제목</title></head><body>{body}</body></html>'


def grid(table):
    rows = [[None] * table["columns"] for _ in range(table["rows"])]
    for cell in table["cells"]:
        rows[cell["row"]][cell["column"]] = cell["text"]
    return rows


@pytest.mark.parametrize(
    ("data", "text", "xpath"),
    [
        (filing("<p>계약금액은 260만원이다.</p>"), "계약금액은 260만원이다.", "/html[1]/body[1]/p[1]"),
        (
            "<DOCUMENT><BODY><P>A & B의 계약금액은 260만원이다.</P></BODY></DOCUMENT>",
            "A & B의 계약금액은 260만원이다.",
            "/DOCUMENT/BODY/P[1]",
        ),
    ],
)
def test_reported_examples(tmp_path, dart, data, text, xpath):
    result = normalized(tmp_path, dart, data)
    (block,) = result["blocks"]
    assert (block["text"], block["locator"]["xpath"]) == (text, xpath)
    assert result["body_hash"] == sha256(text.encode()).hexdigest()


def test_literal_characters(tmp_path, dart):
    data = (
        "<?xml version='1.0' encoding='utf-8'?><DOCUMENT><!-- a & <b --><BODY>"
        "<P><당분기말> <신설> < 표1 > <ABC 제9회> 1<2</P>"
        "<P>M&A; R&D &reg; &lt;끝&gt; &#65; <![CDATA[<x> & y]]></P>"
        '<TABLE><TR><TD ENG="the "quoted" label">-1,250</TD>'
        '<TE ENG=""<조정>" VALIGN="M">A&B</TE></TR></TABLE>'
        "</BODY></DOCUMENT>"
    )
    first, second, table = normalized(tmp_path, dart, data)["blocks"]
    assert first["text"] == "<당분기말> <신설> < 표1 > <ABC 제9회> 1<2"
    assert second["text"] == "M&A; R&D ® <끝> A <x> & y"
    assert grid(table) == [["-1,250", "A&B"]]


@pytest.mark.parametrize(
    "data",
    [
        "<DOCUMENT><BODY><P>A & B</SPAN></BODY></DOCUMENT>",
        "<DOCUMENT><BODY><P>A & B",
        "<DOCUMENT><BODY><FOO>x</FOO><P>A & B</P></BODY></DOCUMENT>",
        '<DOCUMENT><BODY><P>A & B</P><FOO X="1"></BODY></DOCUMENT>',
        "<DOCUMENT><BODY><P>A & B</P><!-- 잘림</BODY></DOCUMENT>",
        '<!DOCTYPE DOCUMENT SYSTEM "file:///fake"><DOCUMENT><BODY><P>A & B</P></BODY></DOCUMENT>',
        # The quote before ">" would end the tag early and spill attributes into the cell.
        '<DOCUMENT><BODY><TABLE><TR><TD ENG="a "b"> c" W="1">100</TD></TR></TABLE></BODY></DOCUMENT>',
        "<DOCUMENT><BODY><P>A & B</P></BODY></DOCUMENT>".encode("cp949") + b"\xff",
        filing("<div><table><tr><td>1</td></tr></div></table>"),
        filing("<table><tr><td>1</td></tr></table>")[:-14],
        filing("<table><tr><td>1</td></tr>"),
        filing("<table>표 밖의 금액 10<tr><td>1</td></tr></table>"),
        filing("<table><tr><td>1</td></tr><div><table><tr><td>10</td></tr></table></div></table>"),
        filing("<table><tr><td>1</td><span>10</span></tr></table>"),
        filing('<table><tr><td colspan="x">1</td></tr></table>'),
        filing("<p>1</p><ELS 제1회>"),
        filing("<p>1</p>") + "뒤에 붙은 본문",
        '<!DOCTYPE html SYSTEM "file:///fake">' + filing("<p>1</p>"),
        '<!DOCTYPE html [<!ENTITY a "b">]>' + filing("<p>1</p>"),
        filing("<div>" * 200 + "1" + "</div>" * 200),
        # A cell or row left open behind another element would swallow the next one.
        filing("<table><tr><td><div>매출<td>100</div></td></tr></table>"),
        filing("<table><tr><td><center>매출<td>100</center></td></tr></table>"),
        filing("<table><tr><td><div>가<tr><td>나</div></td></tr></table>"),
        filing("<table><tr><td>가<div><caption>나</caption></div></td></tr></table>"),
        # A browser shows these, but the parsed tree would hide them.
        filing("<table><colgroup><td>100</td></table>"),
        filing("<table><colgroup>100</colgroup><tr><td>1</td></tr></table>"),
        "<html><head><div>100억원</div></head><body><p>x</p></body></html>",
        filing("<p>1\x00000원</p>"),
        # Escaping these leaves text where no paragraph or cell would take it.
        "<DOCUMENT><BODY><TABLE><TR><TD>매출</TD><TD<P>100억원</P></TR></TABLE></BODY></DOCUMENT>",
        "<DOCUMENT><BODY><TABLE><TR><TD>a</TD><주1> 합계 100억<TD>b</TD></TR></TABLE></BODY></DOCUMENT>",
        "<DOCUMENT><BODY><SECTION-1><TITLE>제목</TITLE><당기> 손실 100억원 & 기타"
        "<P>x</P></SECTION-1></BODY></DOCUMENT>",
        "<DOCUMENT><BODY><P>A & B <해당없음/></P></BODY></DOCUMENT>",
        '<?xml version="1.0" encoding="iso-8859-1"?><DOCUMENT><BODY><P>A & é</P></BODY></DOCUMENT>',
        # A nested table used to be part of the cell's text, so none of it may disappear.
        "<DOCUMENT><BODY><TABLE><TR><TD><TABLE><TR><P>100</P><TD>1</TD></TR></TABLE></TD></TR></TABLE></BODY></DOCUMENT>",
        "<DOCUMENT><BODY><TABLE><TR><TD><TABLE>100<TR><TD>1</TD></TR></TABLE></TD></TR></TABLE></BODY></DOCUMENT>",
        # The same for a table in a paragraph, and for anything only one of which would be kept.
        "<DOCUMENT><BODY><P>A<TABLE><TR><TD>1</TD></TR>합계 100억원</TABLE></P></BODY></DOCUMENT>",
        "<DOCUMENT><BODY><P>A<TABLE><P>100억원</P><TR><TD>1</TD></TR></TABLE></P></BODY></DOCUMENT>",
        "<DOCUMENT><BODY><TABLE><TR><TD><TABLE><COL>100억원</COL><TR><TD>1</TD></TR>"
        "</TABLE></TD></TR></TABLE></BODY></DOCUMENT>",
        "<DOCUMENT><BODY><TABLE><TR><TD><TABLE><TITLE>손익</TITLE>"
        "<CAPTION>(단위: 원)</CAPTION><TR><TD>1</TD></TR>"
        "</TABLE></TD></TR></TABLE></BODY></DOCUMENT>",
        filing("<table><caption>손익</caption><caption>(단위: 원)</caption><tr><td>1</td></tr></table>"),
        # Cells cut loose from their table would read as the one number 100200.
        "<DOCUMENT><BODY><P><TABLE<TR><TD>100</TD><TD>200</TD></TR></P></BODY></DOCUMENT>",
    ],
)
def test_unrecoverable(tmp_path, dart, data):
    write_raw(tmp_path, dart, data.encode() if isinstance(data, str) else data)
    assert send(dart, 422)["code"] == "UNSUPPORTED_FORMAT"


@pytest.mark.parametrize("data", [filing(""), filing("<script>x</script><table><tr><td></td></tr></table>")])
def test_empty_html(tmp_path, dart, data):
    write_raw(tmp_path, dart, data.encode())
    assert send(dart, 422)["code"] == "EMPTY_BODY"


def test_html_tables(tmp_path, dart):
    data = '<?xml version="1.0"?>\n<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" ' + (
        '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">'
        + filing(
            """<div><span>[요약 재무]</span> <span>(단위 : 백만원)</span></div>
<table><tbody>
  <tr><td rowspan="2">항목</td><td colspan="2">비교</td></tr>
  <tr><td>전</td><td>후</td></tr>
  <tr><td>증감<br>(원)</td><td></td><td><span>-1,</span><span>250</span></td></tr>
</tbody></table>
<div style="display: none">숨김</div><table><tr><td> </td></tr></table>
<p>호가단위: 미만은 절상<p>끝</br></col></meta>"""
        )
    )
    result = normalized(tmp_path, dart, data)
    table, note, end = result["blocks"]
    assert (table["title"], table["unit"]) == ("[요약 재무]", "백만원")
    assert table["locator"]["xpath"] == "/html[1]/body[1]/table[1]"
    assert grid(table) == [["항목", "비교", None], [None, "전", "후"], ["증감 (원)", "", "-1,250"]]
    assert table["cells"][-1]["role"] == "VALUE"
    assert (note["text"], note["locator"]["xpath"]) == ("호가단위: 미만은 절상", "/html[1]/body[1]/p[1]")
    assert end["text"] == "끝"


def test_html_browser_layout(tmp_path, dart):
    data = filing(
        """<table>
<thead><tr><th rowspan="3"></th><th colspan="0" rowspan="3">횟수</th><th rowspan="">비율</th></tr></thead>
<tbody><tr><th>정기</th><td>4</td><td>88</td></tr>
<tr style="display:none"><th>숨은 행</th></tr>
<tr><th>임시</th><td style="display:none">9</td><td hidden>9</td>
<td>6</td><td>100</td></tr></tbody></table>"""
    )
    (table,) = normalized(tmp_path, dart, data)["blocks"]
    assert grid(table) == [["", "횟수", "비율"], ["정기", "4", "88"], ["임시", "6", "100"]]
    assert {cell["row_span"] for cell in table["cells"]} == {1}


@pytest.mark.parametrize("html", [True, False])
def test_nested_table(tmp_path, dart, html):
    header, row = "<td>구분</td><td>전</td><td>후</td>", "<td>금액</td><td></td><td>-5</td>"
    inner = f"<div><p>지역별 (단위 : 원)</p></div><table><tr>{header}</tr><tr>{row}</tr></table>"
    if not html:
        inner = inner.replace("<div>", "").replace("</div>", "")
    outer = f"<table><tr><td>항목</td><td>앞{inner}뒤</td></tr></table>"
    data = filing(outer) if html else f"<DOCUMENT><BODY>{outer.upper()}</BODY></DOCUMENT>"
    first, second = normalized(tmp_path, dart, data)["blocks"]
    # The outer cell keeps its own text only, and the inner table keeps its rows, columns and unit.
    assert grid(first) == [["항목", "앞 지역별 (단위 : 원) 뒤"]]
    assert grid(second) == [["구분", "전", "후"], ["금액", "", "-5"]]
    # The words stay in the outer cell only; the inner table takes their unit, not a copy as its title.
    assert (first["unit"], second["unit"], second["title"]) == (None, "원", "")
    path = (
        "/html[1]/body[1]/table[1]/tr[1]/td[2]/table[1]"
        if html
        else "/DOCUMENT/BODY/TABLE[1]/TR[1]/TD[2]/TABLE[1]"
    )
    assert second["locator"]["xpath"] == path


@pytest.mark.parametrize("html", [True, False])
def test_wrapper_tables(tmp_path, dart, html):
    inner = "<table><tr><td>매출</td><td>100</td></tr></table>"
    wrapped = f"<table><tr><td><table><tr><td>{inner}</td></tr></table></td></tr></table>"
    data = (
        filing(wrapped) if html else f"<DOCUMENT><BODY><P>(단위: 원)</P>{wrapped.upper()}</BODY></DOCUMENT>"
    )
    blocks = normalized(tmp_path, dart, data)["blocks"]
    # A frame with no text is not a table of its own, unless a label was already attached to it.
    assert grid(blocks[-1]) == [["매출", "100"]]
    assert [block["unit"] for block in blocks] == ([None] if html else ["원", None])


def test_paragraphs_in_xml_cells(tmp_path, dart):
    data = (
        "<DOCUMENT><BODY><TABLE><TR><TD><P>100</P><P>200</P></TD>"
        "<TD><SPAN>1,</SPAN><SPAN>000</SPAN></TD></TR></TABLE>"
        "<P>본문<TABLE><TR><TD>안쪽</TD></TR></TABLE></P></BODY></DOCUMENT>"
    )
    first, paragraph, inner = normalized(tmp_path, dart, data)["blocks"]
    assert grid(first) == [["100 200", "1,000"]]
    assert (paragraph["text"], grid(inner)) == ("본문", [["안쪽"]])
    assert inner["locator"]["xpath"] == "/DOCUMENT/BODY/P[1]/TABLE[1]"


@pytest.mark.parametrize("html", [True, False])
@pytest.mark.parametrize(
    ("rows", "original"),
    [
        # The value cell is empty, so the number below belongs to something else.
        ("<tr><td>정정대상 접수번호</td><td></td></tr><tr><td>20261228000003</td><td>x</td></tr>", None),
        ("<tr><td>항목</td><td>정정대상 접수번호</td></tr><tr><td>20261228000003</td><td></td></tr>", None),
        # A second number in a later row may be a second target, however the label spans it.
        (
            "<tr><td>정정대상 접수번호</td><td>20261228000001</td></tr>"
            "<tr><td>관련</td><td>20261228000003</td></tr>",
            None,
        ),
        (
            '<tr><td rowspan="2">정정대상 접수번호</td><td>20261228000001</td></tr>'
            "<tr><td>20261228000003</td></tr>",
            None,
        ),
        (
            "<tr><td>정정대상 접수번호</td><td>20261228000001</td></tr>"
            "<tr><td></td><td>20261228000003</td></tr>",
            None,
        ),
        (
            "<tr><td>정정대상 접수번호</td><td>20261228000001</td></tr><tr><td>비고</td><td>없음</td></tr>",
            "20261228000001",
        ),
    ],
)
def test_correction_stays_in_its_row(tmp_path, dart, html, rows, original):
    table = f"<table>{rows}</table>"
    data = filing(table) if html else f"<DOCUMENT><BODY>{table.upper()}</BODY></DOCUMENT>"
    assert normalized(tmp_path, dart, data)["disclosure"]["original_filing_id"] == original


def test_correction_counts_nested_numbers(tmp_path, dart):
    data = (
        "<DOCUMENT><BODY><TABLE><TR><TD>정정대상 접수번호</TD><TD>20261228000001"
        "<TABLE><TR><TD>20261228000003</TD></TR></TABLE></TD></TR></TABLE></BODY></DOCUMENT>"
    )
    assert normalized(tmp_path, dart, data)["disclosure"]["original_filing_id"] is None


def test_units(tmp_path, dart):
    prose = (
        "산출단위 : 가상 품목마다 예시 합계를 예시 수량으로 나누어 계산합니다. "
        "자세한 방법은 이 시험 문서의 아래 설명을 참고"
    )
    table = "<TABLE><TR><TD>가격(원)</TD><TD>1</TD></TR></TABLE>"
    mixed = "<P>(단위: 백만원/주당순이익 : 원)</P>"
    data = f"<DOCUMENT><BODY><P>{prose}</P>{table}{mixed}{table}</BODY></DOCUMENT>"
    first, second, third = normalized(tmp_path, dart, data)["blocks"]
    assert (first["text"], second["unit"]) == (prose, None)
    assert third["unit"] == "백만원/주당순이익 : 원"
    data = filing(
        f"<p>{prose}</p><table><tr><td>(단위: 원)</td></tr></table><p>(단위 : )</p>" + table.lower()
    )
    first, second, third, fourth = normalized(tmp_path, dart, data)["blocks"]
    assert second["unit"] is fourth["unit"] is None
    assert third["text"] == "(단위 : )"


@pytest.mark.parametrize(
    ("rows", "original"),
    [
        ("<tr><td>정정대상 접수번호</td><td>20261228000001</td></tr>", "20261228000001"),
        ("<tr><td>정정대상 접수번호</td><td>20261228000001, 20261228000003</td></tr>", None),
        (
            "<tr><td>정정대상 접수번호</td><td>20261228000001</td></tr>"
            "<tr><td>원공시 접수번호</td><td>20261228000003</td></tr>",
            None,
        ),
        ("<tr><td>정정대상 공시서류의 최초제출일</td><td>2026-05-18</td></tr>", None),
        (
            "<tr><td><table><tr><td>정정대상 접수번호</td><td>20261228000001</td></tr></table></td></tr>",
            "20261228000001",
        ),
    ],
)
def test_html_correction(tmp_path, dart, rows, original):
    result = normalized(tmp_path, dart, filing(f"<p>가상전자</p><table>{rows}</table>"))
    disclosure = result["disclosure"]
    assert disclosure["is_correction"] is True
    assert disclosure["original_filing_id"] == original
    assert disclosure["evidence_block"] == (1 if original else None)
    assert result["company_candidates"][0]["block_index"] == 0


def test_korean_charset(tmp_path, dart):
    data = '<html><head><meta charset="euc-kr"></head><body><p>계약금액 260만원</p></body></html>'
    for encoded in (data.encode("cp949"), data.encode()):
        assert normalized(tmp_path, dart, encoded)["blocks"][0]["text"] == "계약금액 260만원"


def test_html_word_breaks(tmp_path, dart):
    data = filing("<p>100</br>200</p><div>300</p>400</div><p>500<br/>600</p><div/>700")
    texts = [block["text"] for block in normalized(tmp_path, dart, data)["blocks"]]
    assert texts == ["100 200", "300 400", "500 600", "700"]


@pytest.mark.parametrize(
    "cell",
    [
        '<TD ENG="a "b" W=\'1\'>값 100 "x"></TD>',
        '<TD ENG="a "b" ROWSPAN = "2">100</TD>',
    ],
)
def test_unsafe_quote_repair(tmp_path, dart, cell):
    # Escaping up to the last quote would swallow the next attribute, or the cell's own text.
    write_raw(tmp_path, dart, f"<DOCUMENT><BODY><TABLE><TR>{cell}</TR></TABLE></BODY></DOCUMENT>".encode())
    assert send(dart, 422)["code"] == "UNSUPPORTED_FORMAT"


@pytest.mark.parametrize("html", [True, False])
def test_table_in_caption(tmp_path, dart, html):
    inner = "<table><tr><td>각주</td></tr></table>"
    outer = f"<table><caption>제목{inner}</caption><tr><td>값</td></tr></table>"
    data = filing(outer) if html else f"<DOCUMENT><BODY>{outer.upper()}</BODY></DOCUMENT>"
    first, second = normalized(tmp_path, dart, data)["blocks"]
    assert (first["title"], grid(first), grid(second)) == ("제목", [["값"]], [["각주"]])


@pytest.mark.parametrize("levels", [102, 2000])
def test_too_deeply_nested_tables(tmp_path, dart, levels):
    tables = "<TABLE><TR><TD>a" * levels + "</TD></TR></TABLE>" * levels
    write_raw(tmp_path, dart, f"<DOCUMENT><BODY>{tables}</BODY></DOCUMENT>".encode())
    assert send(dart, 422)["code"] == "UNSUPPORTED_FORMAT"


def test_inline_elements_keep_words_whole(tmp_path, dart):
    data = filing(
        "<p>계약금액은 <ins>1,</ins>000원</p><p><span>2,<o:p></o:p>000</span></p>"
        "<table><tr><td>3,000<wbr>,000</td><td><del>100</del><ins>200</ins></td>"
        '<td><span style="display:block">4</span><span style="display: block">5</span></td></tr></table>'
    )
    first, second, table = normalized(tmp_path, dart, data)["blocks"]
    assert (first["text"], second["text"]) == ("계약금액은 1,000원", "2,000")
    assert grid(table) == [["3,000,000", "100 200", "4 5"]]


@pytest.mark.parametrize(
    "struck",
    [
        "<s>100</s>",
        "<strike>100</strike>",
        "<del>100</del>",
        '<span style="text-decoration: line-through">100</span>',
    ],
)
def test_struck_value_stays_apart(tmp_path, dart, struck):
    data = filing(f"<p>금액 {struck}<span>200</span>원</p><table><tr><td>{struck}200</td></tr></table>")
    paragraph, table = normalized(tmp_path, dart, data)["blocks"]
    assert (paragraph["text"], grid(table)) == ("금액 100 200원", [["100 200"]])


def test_html_display_order(tmp_path, dart):
    data = filing(
        "<table><thead><tr><th>항목</th></tr></thead><tfoot><tr><td>합계</td></tr></tfoot>"
        "<tbody><tr><td>매출</td></tr></tbody></table>"
        '<table><tr><td colspan="1" colspan="2">매출</td><td>100</td></tr></table>'
        '<p style="display:none">x<center>100억원</center>'
    )
    first, second, paragraph = normalized(tmp_path, dart, data)["blocks"]
    assert grid(first) == [["항목"], ["매출"], ["합계"]]
    assert grid(second) == [["매출", "100"]]
    assert paragraph["text"] == "100억원"


def test_stray_paragraph_end_keeps_xpaths(tmp_path, dart):
    data = filing("</p><p>a<div>b</div></p><p>c</p>")
    found = [
        (block["text"], block["locator"]["xpath"]) for block in normalized(tmp_path, dart, data)["blocks"]
    ]
    assert found == [
        ("a", "/html[1]/body[1]/p[1]"),
        ("b", "/html[1]/body[1]/div[1]"),
        ("c", "/html[1]/body[1]/p[2]"),
    ]


def test_nested_table_in_title_and_empty_table(tmp_path, dart):
    data = (
        "<DOCUMENT><BODY><TABLE><TR><TD>a<TITLE><TABLE><TR><TD>100억원</TD></TR></TABLE></TITLE></TD>"
        "<TD><TABLE/>b</TD></TR></TABLE></BODY></DOCUMENT>"
    )
    outer, inner = normalized(tmp_path, dart, data)["blocks"]
    assert (grid(outer), grid(inner)) == ([["a", "b"]], [["100억원"]])


def test_table_in_a_section_title(tmp_path, dart):
    data = (
        "<DOCUMENT><BODY><SECTION-1><TITLE>a<TABLE><TR><TD>100억원</TD></TR></TABLE></TITLE>"
        "<P>b</P></SECTION-1></BODY></DOCUMENT>"
    )
    table, paragraph = normalized(tmp_path, dart, data)["blocks"]
    assert (grid(table), paragraph["text"]) == ([["100억원"]], "b")


def xml_cells(*cells):
    """One DART XML row. "|" marks where the format starts a SPAN, which it writes on a new line."""
    written = []
    for cell in cells:
        head, *rest = cell.split("|")
        written.append(f"<TD>{head}" + "".join(f"\n<SPAN>{part}</SPAN>" for part in rest) + "</TD>")
    return f"<DOCUMENT><BODY><TABLE><TR>{''.join(written)}</TR></TABLE></BODY></DOCUMENT>"


@pytest.mark.parametrize(
    ("cell", "text"),
    [
        ("|4,96|0", "4,960"),  # an unfinished comma group
        ("4,96|0원", "4,960원"),
        ("1|,000억원", "1,000억원"),  # no number starts with a comma
        ("699,|386", "699,386"),  # no number ends with one
        ("|2|0,293,089주", "20,293,089주"),  # nor starts "0,"
        ("|156,|019|,400", "156,019,400"),
        ("(25,52|8)", "(25,528)"),
        ("|1,09|9,272.5", "1,099,272.5"),
    ],
)
def test_number_split_by_emphasis(tmp_path, dart, cell, text):
    (table,) = normalized(tmp_path, dart, xml_cells(cell))["blocks"]
    assert grid(table) == [[text]]


@pytest.mark.parametrize(
    ("cell", "text"),
    [
        # Two values on two lines use the same markup as one number in two spans.
        ("4,331,336|4,331,336", "4,331,336 4,331,336"),
        ("68,500,000,000|93.78", "68,500,000,000 93.78"),
        ("2026.12.31|2026.12.31", "2026.12.31 2026.12.31"),
        ("227|227", "227 227"),
        ("11:00|2. 장소", "11:00 2. 장소"),
        # Likely one value, but either side could stand alone.
        ("202|7년", "202 7년"),
        ("10.0|0", "10.0 0"),
        ("2026.|09.30", "2026. 09.30"),
        ("10,113|.06", "10,113 .06"),
        ("1,000.|01. 개요", "1,000. 01. 개요"),  # a list number after a sentence
        # One certain break does not decide the others, and half a number reads as another number.
        ("|18|6|,691|,483", "18 6 ,691 ,483"),
        # Footnote numbers, not a grouped number.
        ("(주1,|100)", "(주1, 100)"),
        # A space of its own, or a blank line, is not the format's newline.
        ("4,96 |0", "4,96 0"),
        ("4,96\n|0", "4,96 0"),
    ],
)
def test_separate_or_undecided_values_stay_apart(tmp_path, dart, cell, text):
    (table,) = normalized(tmp_path, dart, xml_cells(cell))["blocks"]
    assert grid(table) == [[text]]


def test_number_split_across_nested_spans(tmp_path, dart):
    data = (
        "<DOCUMENT><BODY><P>금액은 4,96\n<SPAN></SPAN>\n<SPAN>\n<SPAN>0</SPAN></SPAN>원</P>"
        "<P>4,96\n0</P></BODY></DOCUMENT>"
    )
    first, second = normalized(tmp_path, dart, data)["blocks"]
    # Only the newline written before a SPAN is the format's own.
    assert (first["text"], second["text"]) == ("금액은 4,960원", "4,96 0")


def test_html_keeps_source_newlines(tmp_path, dart):
    (paragraph,) = normalized(tmp_path, dart, filing("<p>4,96\n<span>0</span></p>"))["blocks"]
    assert paragraph["text"] == "4,96 0"
