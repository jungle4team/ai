import re
from collections import Counter
from xml.etree.ElementTree import Element

from .archive import read_document
from .common import NormalizationError, block_text, body_hash, clean
from .markup import VOID, is_inline, joins
from .schemas import Candidate, Cell, DartParagraph, DartRequest, DartResponse, Disclosure, Location, Table

UNIT = re.compile(r"^(.*?)\s*[\[(]?\s*단위\s*[:：]\s*([^()\[\]]+?)\s*[\])]?$")
REFERENCE = re.compile(r"(?:정정\s*대상|원\s*공시|최초\s*공시)\s*(?:의\s*)?접수\s*번호\s*[:：]?\s*")
# An HTML label must bracket its unit, so phrases such as "호가단위: 미만은 절상" are not table units.
LABEL = re.compile(r"^(.*?)\s*[\[(]\s*단위\s*[:：]\s*([^()\[\]\s](?:[^()\[\]]*[^()\[\]\s])?)\s*[\])]$")
HIDDEN = re.compile(r"(?:^|;)\s*display\s*:\s*none", re.I)
UNSEEN = {"head", "script", "style", "title", "template", "noscript", "colgroup"}
NUMBER = re.compile(r"(?<![0-9])[0-9]{14}(?![0-9])")
MAX_GRID = 1_000_000
# DART XML writes a newline before every <SPAN, so a number emphasized in part would read as "4,96 0".
# The same markup also stands between two values on separate lines. The newline is held as NEWLINE,
# which XML text cannot contain, and dropped only where commas show both sides are one number.
NEWLINE = "\x00"
RUN = re.compile(r"[0-9,.\x00]+")
GROUPED = re.compile(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]+)?")
PLAIN = re.compile(r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})*|[1-9][0-9]*)(?:\.[0-9]+)?")
# "(주6," starts a list of footnote numbers, not a number.
FOOTNOTE = re.compile(r"(?:\(\s*주|[*※])[\s\x00]*$")
# What each part of a table may hold. Anything else with text or a table in it has no row or column.
HTML_PARTS = {
    "table": {"thead", "tbody", "tfoot", "tr", "caption"},
    "thead": {"tr"},
    "tbody": {"tr"},
    "tfoot": {"tr"},
    "tr": {"td", "th"},
}
XML_PARTS = {
    "TABLE": {"THEAD", "TBODY", "TFOOT", "TR", "CAPTION", "TITLE", "COL", "COLGROUP"},
    "COLGROUP": {"COL"},
    "COL": set(),
    "THEAD": {"TR"},
    "TBODY": {"TR"},
    "TFOOT": {"TR"},
    "TR": {"TD", "TH", "TE", "TU"},
}


def unit_label(value: str, pattern: re.Pattern[str]):
    """(title, unit) when the text labels the unit of the table after it."""
    match = pattern.fullmatch(value)
    # A longer "unit" is prose that only happens to contain 단위. Leave it in the body.
    if match and len(match[2]) <= 50:
        return match.groups()
    return None


def hidden(node: Element) -> bool:
    """Whether a browser would leave this HTML element off the page."""
    return node.tag in UNSEEN or "hidden" in node.attrib or bool(HIDDEN.search(node.get("style", "")))


def cut(left: str, right: str) -> bool:
    """Whether commas show that one side of a break is only part of a number."""
    if left.endswith(",") or right.startswith(","):
        return True
    return any("," in side and not PLAIN.fullmatch(side) for side in (left.strip("."), right.strip(",.")))


def join_number(match: re.Match[str]) -> str:
    """Drop the newlines inside one number. Join every break or none: part of a number reads as another."""
    run = match[0]
    pieces = [piece for piece in run.split(NEWLINE) if piece]
    number = "".join(pieces)
    if (
        len(pieces) < 2  # also every run without a break
        or not GROUPED.fullmatch(number.rstrip(",."))
        or not all(map(cut, pieces, pieces[1:]))
        or FOOTNOTE.search(match.string, max(0, match.start() - 8), match.start())
    ):
        return run
    head = len(run) - len(run.lstrip(NEWLINE))
    tail = len(run.rstrip(NEWLINE))
    return run[:head] + number + run[tail:]


def flatten(node: Element, html: bool, depth: int = 0) -> str:
    if depth > 100:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    parts = [node.text or ""]
    for child in node:
        if not html and child.tag == "SPAN" and parts[-1].endswith("\n"):
            parts[-1] = parts[-1][:-1] + NEWLINE
        if not (html and hidden(child)):
            if child.tag == ("table" if html else "TABLE"):
                parts.append(" ")  # a nested table becomes a block of its own
            else:
                value = flatten(child, html, depth + 1)
                # Paragraphs, and in HTML any block or br, separate words without source whitespace.
                separate = not joins(child) if html else child.tag == "P"
                parts.append(f" {value} " if separate else value)
        parts.append(child.tail or "")
    return "".join(parts)


def text(node: Element, html: bool = False) -> str:
    return clean(RUN.sub(join_number, flatten(node, html)).replace(NEWLINE, "\n"))


def span(node: Element, key: str, html: bool) -> int:
    value = node.get(key, "1")
    # Browsers render an empty span and colspan="0" as 1. DART XML defines neither.
    if html and (value == "" or (key == "colspan" and value == "0")):
        return 1
    if not re.fullmatch(r"[0-9]{1,7}", value) or int(value) < 1:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    return int(value)


def check_table(node: Element, html: bool):
    """Text outside cells has no row or column. Refuse it instead of dropping it."""
    allowed = HTML_PARTS if html else XML_PARTS
    if clean(node.text or ""):
        raise NormalizationError("UNSUPPORTED_FORMAT")
    for child in node:
        if clean(child.tail or ""):
            raise NormalizationError("UNSUPPORTED_FORMAT")
        if html and hidden(child):
            continue
        if child.tag in allowed[node.tag]:
            if child.tag in allowed:
                check_table(child, html)
        elif text(child, html) or next(child.iter("table" if html else "TABLE"), None) is not None:
            raise NormalizationError("UNSUPPORTED_FORMAT")


def table_rows(node: Element, html: bool):
    """Visible rows in display order as (row, heads the table, end of its row group), and the captions."""
    key = str.lower if html else str
    groups: list[tuple[str, list[Element]]] = []
    captions = []
    loose: list[Element] | None = None  # consecutive rows directly under the table form one group
    for child in node:
        if html and hidden(child):
            continue
        if child.tag == key("TR"):
            if loose is None:
                loose = []
                groups.append((child.tag, loose))
            loose.append(child)
        elif child.tag in {key("THEAD"), key("TBODY"), key("TFOOT")}:
            loose = None
            trs = [tr for tr in child.findall(key("TR")) if not (html and hidden(tr))]
            groups.append((child.tag, trs))
        elif child.tag in {key("CAPTION"), key("TITLE")}:
            captions.append(child)
    if html:
        # Browsers draw the first <thead> on top and the first <tfoot> at the bottom, wherever written.
        for tag, position in (("thead", 0), ("tfoot", len(groups))):
            if group := next((g for g in groups if g[0] == tag), None):
                groups.remove(group)
                groups.insert(position, group)
    rows = []
    for tag, trs in groups:
        end = len(rows) + len(trs)
        rows.extend((tr, tag == key("THEAD"), end) for tr in trs)
    return rows, captions


def layout(rows, html: bool) -> tuple[list[Cell], int, list[Element]]:
    """Cells with their grid positions, the width, and the cells that hold another table."""
    key = str.lower if html else str
    cell_tags = {key(tag) for tag in ("TH", "TD", "TE", "TU")}
    cells, holders = [], []
    # Each column tracks the first row free after any vertical merge.
    free_at: dict[int, int] = {}
    width = 0
    for row, (tr, header, group_end) in enumerate(rows):
        column = 0
        for td in tr:
            if td.tag not in cell_tags or (html and hidden(td)):
                continue
            while free_at.get(column, 0) > row:
                column += 1
            height, length = span(td, key("ROWSPAN"), html), span(td, key("COLSPAN"), html)
            if html:
                # Browsers end a row span with its row group, such as a <thead> shorter than the span.
                height = min(height, group_end - row)
            end = column + length
            if row + height > len(rows) or end * len(rows) > MAX_GRID:
                raise NormalizationError("UNSUPPORTED_FORMAT")
            for c in range(column, end):
                if free_at.get(c, 0) > row:
                    raise NormalizationError("UNSUPPORTED_FORMAT")
                free_at[c] = row + height
            if header or (td.tag == key("TH") and row == 0 and td.get(key("SCOPE")) != "row"):
                role = "COLUMN_HEADER"
            elif column == 0 or td.tag == key("TH"):
                role = "ROW_HEADER"
            else:
                role = "VALUE"
            cells.append(
                Cell(
                    row=row,
                    column=column,
                    row_span=height,
                    column_span=length,
                    role=role,
                    text=text(td, html),
                )
            )
            if td.find(f".//{key('TABLE')}") is not None:
                holders.append(td)
            column = end
            width = max(width, end)
    return cells, width, holders


def xpaths(node: Element, path: str, levels: int = 3):
    """XPaths down to a table's cells: at most thead or tbody, then tr, then td."""
    counts = Counter()
    for child in node:
        counts[child.tag] += 1
        xpath = f"{path}/{child.tag}[{counts[child.tag]}]"
        yield child, xpath
        if levels > 1:
            yield from xpaths(child, xpath, levels - 1)


def table_blocks(
    node: Element,
    section: list[str],
    locator: Location,
    title: str,
    unit: str | None,
    html: bool = False,
    depth: int = 0,
    nested: bool = False,
):
    """The table, then each table nested in its cells as a block of its own."""
    # A nested XML table used to be part of the text around it, so none of its words may be lost.
    if html or nested:
        check_table(node, html)
    rows, captions = table_rows(node, html)
    values = [text(caption, html) for caption in captions]
    if html or nested:
        values = [value for value in values if value]
        if len(values) > 1:  # only one would be kept as the title
            raise NormalizationError("UNSUPPORTED_FORMAT")
    for value in values:
        if label := unit_label(value, LABEL if html else UNIT):
            title, unit = label
        else:
            title = value
    cells, width, holders = layout(rows, html)
    holders = [c for c in captions if c.find(".//table" if html else ".//TABLE") is not None] + holders
    inner = []
    if holders:
        paths = dict(xpaths(node, locator.xpath))
        for td in holders:
            # Walking the cell labels each inner table by the same rules as an outer one.
            # The outer cell keeps the words around it, so an inner table takes only their unit.
            if html:
                found = label_tables(walk_html(td, locator.entry, paths[td]), enclosed=True)
            else:
                found = walk(td, locator.entry, paths[td], section, depth + 1, enclosed=True)
            inner += [block for block in found if isinstance(block, Table)]
    # A table with nothing of its own is spacing in HTML, or only a frame around other tables.
    if (html or inner or (nested and not cells)) and not (title or unit or any(c.text for c in cells)):
        yield from inner
        return
    if not cells:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    yield Table(
        section_path=section,
        locator=locator,
        title=title,
        unit=unit,
        rows=len(rows),
        columns=width,
        cells=cells,
    )
    yield from inner


def walk(
    parent: Element,
    entry: str,
    path: str,
    section: list[str],
    depth: int = 0,
    enclosed: bool = False,
):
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
            if node.find(".//TABLE") is not None:
                found = walk(node, entry, xpath, section, depth + 1, enclosed=True)
                yield from (block for block in found if isinstance(block, Table))
            continue
        if node.tag in {"P", "CAPTION"}:
            value = text(node)
            holds_table = node.find(".//TABLE") is not None
            if not value and not holds_table:
                continue
            if before_table and not holds_table:
                if label := unit_label(value, UNIT):
                    title, unit = label
                    continue
                if node.tag == "CAPTION":
                    title = value
                    continue
            if value:
                yield DartParagraph(section_path=section, text=value, locator=locator)
            if holds_table:
                found = walk(node, entry, xpath, section, depth + 1, enclosed=True)
                yield from (block for block in found if isinstance(block, Table))
        elif node.tag == "TABLE":
            label = "" if enclosed else title
            yield from table_blocks(node, section, locator, label, unit, depth=depth, nested=enclosed)
        elif len(node):
            label = node.find("TITLE")
            nested = section
            if label is not None and text(label):
                nested = [*section, text(label)]
            yield from walk(node, entry, xpath, nested, depth + 1, enclosed)
        title, unit = "", None


def html_paragraph(run: list[tuple[str | None, str]], entry: str, path: str):
    value = clean("".join(part for _, part in run))
    if not value:
        return
    if not path:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    # Point at the one element holding the text, or else at the container of all of it.
    sources = [source for source, part in run if part.strip()]
    xpath = sources[0] if len(sources) == 1 and sources[0] else path
    yield DartParagraph(section_path=[], text=value, locator=Location(entry=entry, xpath=xpath))


def walk_html(parent: Element, entry: str, path: str):
    """Yield every visible run of text and every table once, in document order."""
    counts = Counter()
    run: list[tuple[str | None, str]] = [(None, parent.text or "")]
    for node in parent:
        counts[node.tag] += 1
        xpath = f"{path}/{node.tag}[{counts[node.tag]}]"
        if not hidden(node):
            if all(is_inline(child) or child.tag in VOID for child in node.iter()):
                value = flatten(node, True) if joins(node) else f" {flatten(node, True)} "
                run.append((xpath, value))
            else:
                yield from html_paragraph(run, entry, path)
                run = []
                if node.tag == "table":
                    yield from table_blocks(node, [], Location(entry=entry, xpath=xpath), "", None, True)
                else:
                    yield from walk_html(node, entry, xpath)
        run.append((None, node.tail or ""))
    yield from html_paragraph(run, entry, path)


def label_tables(blocks, enclosed: bool = False):
    """Move a unit label standing right before an HTML table into that table."""
    label = None
    for block in blocks:
        if label:
            found = unit_label(label.text, LABEL)
            if found and isinstance(block, Table) and not block.title and block.unit is None:
                title, block.unit = found
                block.title = "" if enclosed else title
            else:
                yield label
        label = block if isinstance(block, DartParagraph) else None
        if not label:
            yield block
    if label:
        yield label


def correction(request: DartRequest, blocks: list, texts: list[str], html: bool) -> Disclosure:
    report = request.input.report_name
    references = {}
    marked = "정정" in report
    ambiguous = False
    for index, value in enumerate(texts):
        labels = list(REFERENCE.finditer(value))
        if not labels:
            continue
        marked |= any("정정" in label.group() for label in labels)
        # Every number after the first label counts, so a second target in a later row leaves it unset.
        numbers = set(NUMBER.findall(value, labels[0].end()))
        # Tables nested in this block were part of it, so their numbers are possible targets too.
        if blocks[index].kind == "table" or not html:
            inside = blocks[index].locator.xpath + "/"
            for later in range(index + 1, len(blocks)):
                if not blocks[later].locator.xpath.startswith(inside):
                    break
                numbers.update(NUMBER.findall(texts[later]))
        # Each label needs its number beside it, in the same paragraph or table row.
        beside = all(
            (number := NUMBER.match(value, label.end())) and "\n" not in value[label.start() : number.end()]
            for label in labels
        )
        if len(numbers) != 1 or not beside:
            ambiguous = True
        else:
            references.setdefault(numbers.pop(), index)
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
    entry, body, html = read_document(request)
    if html:
        blocks = list(label_tables(walk_html(body, entry, "")))
    else:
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
        disclosure=correction(request, blocks, texts, html),
    )
