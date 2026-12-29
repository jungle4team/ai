import re
from collections import Counter
from xml.etree.ElementTree import Element

from .archive import read_document
from .common import NormalizationError, block_text, body_hash, clean
from .schemas import Candidate, Cell, DartParagraph, DartRequest, DartResponse, Disclosure, Location, Table

UNIT = re.compile(r"^(.*?)\s*[\[(]?\s*단위\s*[:：]\s*([^()\[\]]+?)\s*[\])]?$")
REFERENCE = re.compile(r"(?:정정\s*대상|원\s*공시|최초\s*공시)\s*(?:의\s*)?접수\s*번호\s*[:：]?\s*")
NUMBER = re.compile(r"(?<![0-9])[0-9]{14}(?![0-9])")
MAX_GRID = 1_000_000


def text(node: Element) -> str:
    return clean("".join(node.itertext()))


def span(node: Element, key: str) -> int:
    value = node.get(key, "1")
    if not re.fullmatch(r"[0-9]{1,7}", value) or int(value) < 1:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    return int(value)


def parse_table(node: Element, section: list[str], locator: Location, title: str, unit: str | None):
    rows = []
    for child in node:
        if child.tag == "TR":
            rows.append((child, False))
        elif child.tag in {"THEAD", "TBODY", "TFOOT"}:
            rows.extend((tr, child.tag == "THEAD") for tr in child.findall("TR"))
        elif child.tag in {"CAPTION", "TITLE"}:
            label = text(child)
            if match := UNIT.fullmatch(label):
                title, unit = match.groups()
            else:
                title = label
    cells = []
    # Each column tracks the first row free after any vertical merge.
    free_at: dict[int, int] = {}
    width = 0
    for row, (tr, header) in enumerate(rows):
        column = 0
        for td in tr:
            if td.tag not in {"TH", "TD", "TE", "TU"}:
                continue
            while free_at.get(column, 0) > row:
                column += 1
            height, length = span(td, "ROWSPAN"), span(td, "COLSPAN")
            end = column + length
            if row + height > len(rows) or end * len(rows) > MAX_GRID:
                raise NormalizationError("UNSUPPORTED_FORMAT")
            for c in range(column, end):
                if free_at.get(c, 0) > row:
                    raise NormalizationError("UNSUPPORTED_FORMAT")
                free_at[c] = row + height
            if header or (td.tag == "TH" and row == 0 and td.get("SCOPE") != "row"):
                role = "COLUMN_HEADER"
            elif column == 0 or td.tag == "TH":
                role = "ROW_HEADER"
            else:
                role = "VALUE"
            cells.append(
                Cell(row=row, column=column, row_span=height, column_span=length, role=role, text=text(td))
            )
            column = end
            width = max(width, end)
    if not cells:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    return Table(
        section_path=section,
        locator=locator,
        title=title,
        unit=unit,
        rows=len(rows),
        columns=width,
        cells=cells,
    )


def walk(parent: Element, entry: str, path: str, section: list[str], depth: int = 0):
    if depth > 100:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    counts = Counter()
    title, unit = "", None
    for index, node in enumerate(parent):
        counts[node.tag] += 1
        xpath = f"{path}/{node.tag}[{counts[node.tag]}]"
        locator = Location(entry=entry, xpath=xpath)
        before_table = index + 1 < len(parent) and parent[index + 1].tag == "TABLE"
        if node.tag == "TITLE":
            if index > 0 and before_table:
                title = text(node)
            continue
        if node.tag in {"P", "CAPTION"}:
            value = text(node)
            if not value:
                continue
            if before_table and (match := UNIT.fullmatch(value)):
                title, unit = match.groups()
                continue
            if node.tag == "CAPTION" and before_table:
                title = value
                continue
            yield DartParagraph(section_path=section, text=value, locator=locator)
        elif node.tag == "TABLE":
            yield parse_table(node, section, locator, title, unit)
        elif len(node):
            label = node.find("TITLE")
            nested = section
            if label is not None and text(label):
                nested = [*section, text(label)]
            yield from walk(node, entry, xpath, nested, depth + 1)
        title, unit = "", None


def correction(request: DartRequest, texts: list[str]) -> Disclosure:
    report = request.input.report_name
    references = {}
    marked = "정정" in report
    ambiguous = False
    for index, value in enumerate(texts):
        if match := REFERENCE.search(value):
            marked |= "정정" in match.group()
            numbers = NUMBER.findall(value[match.end() :])
            if len(set(numbers)) != 1 or not NUMBER.match(value, match.end()):
                ambiguous = True
            elif numbers:
                references.setdefault(numbers[0], index)
    original = evidence = None
    if marked and not ambiguous and len(references) == 1 and request.raw_ref.document_id not in references:
        original, evidence = next(iter(references.items()))
    return Disclosure(
        report_name=report,
        is_correction=marked,
        original_filing_id=original,
        evidence_block=evidence,
    )


def normalize_dart(request: DartRequest) -> DartResponse:
    entry, body = read_document(request)
    blocks = list(walk(body, entry, "/DOCUMENT/BODY", []))
    digest = body_hash(blocks)
    texts = [block_text(block) for block in blocks]
    company = request.input
    candidates = []
    name = clean(company.corp_name)
    for index, value in enumerate(texts):
        if name and name in value:
            candidates.append(
                Candidate(
                    name=name,
                    corp_code=company.corp_code,
                    stock_code=company.stock_code,
                    block_index=index,
                )
            )
            break
    return DartResponse(
        **request.model_dump(exclude={"input"}),
        body_hash=digest,
        blocks=blocks,
        company_candidates=candidates,
        disclosure=correction(request, texts),
    )
