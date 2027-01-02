"""Read crawler documents that strict XML cannot: HTML filings and DART XML with literal characters.

Both paths fail closed. Anything whose structure would have to be guessed is UNSUPPORTED_FORMAT.
"""

import re
from bisect import bisect_left, bisect_right
from html.entities import html5
from html.parser import HTMLParser
from xml.etree.ElementTree import Element

from .common import NormalizationError

VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
INLINE = frozenset(
    "a abbr acronym b bdi bdo big blink cite code data del dfn em font i ins kbd label mark nobr q ruby s "
    "samp small span strike strong sub sup time tt u var wbr".split()
)
# Inline too, but a struck value must not run into its replacement and read as one number.
STRUCK = frozenset({"del", "s", "strike"})
# A style that puts an otherwise inline element in a box of its own.
BOXED = re.compile(r"(?:^|;)\s*display\s*:\s*(?!none|inline)[a-z]", re.I)
# HTML lets a document leave these unclosed. Any other open element must be closed explicitly.
OMITTABLE = INLINE | frozenset("p li tr td th thead tbody tfoot colgroup caption".split())
CLOSES_P = frozenset(
    "address article aside blockquote center dd details dialog dir div dl dt fieldset figcaption figure "
    "footer form h1 h2 h3 h4 h5 h6 header hgroup hr li listing main menu nav ol p plaintext pre search "
    "section summary table ul xmp".split()
)
# A start tag ends these open elements, but never looks past the table or list that holds them.
CELL = INLINE | frozenset({"p", "td", "th"})
ROW = CELL | frozenset({"tr", "colgroup", "caption"})
GROUP = ROW | frozenset({"thead", "tbody", "tfoot"})
IMPLIED = {
    "td": CELL,
    "th": CELL,
    "tr": ROW,
    "thead": GROUP,
    "tbody": GROUP,
    "tfoot": GROUP,
    "li": INLINE | frozenset({"p", "li"}),
}
# A new table part ends the cell or row before it. One still open behind another element would nest them.
NESTS = {tag: frozenset({"td", "th"}) for tag in ("td", "th")} | {
    tag: frozenset({"td", "th", "tr"}) for tag in ("tr", "thead", "tbody", "tfoot", "caption", "colgroup")
}
# Browsers show nothing written inside these, and move anything else out. Such content is refused.
UNSHOWN = {
    "head": frozenset("base basefont bgsound link meta noscript script style template title".split()),
    "colgroup": frozenset({"col"}),
}
MAX_DEPTH = 100

# <?xml ?>, comments and a doctype may precede <html>. Possessive quantifiers keep this linear.
HTML_START = re.compile(
    rb"(?:\xef\xbb\xbf)?+(?:\s|<\?[^>]*+>|<!--.*?-->|<!DOCTYPE[^>\[]*+(?:\[[^\]]*+\])?+[^>]*+>)*+"
    rb"<html[\s/>]",
    re.I | re.S,
)
# The W3C doctypes are format labels that no parser here fetches. Other external or inline DTDs are refused.
DOCTYPE = re.compile(
    r"""DOCTYPE\s+html(?:\s+PUBLIC\s+"-//W3C//DTD[^"<>\[]*"(?:\s+"https?://www\.w3\.org/[^"<>\[]*")?)?\s*""",
    re.I,
)
KOREAN_CHARSETS = {b"euc-kr", b"ks_c_5601-1987", b"cp949", b"ms949", b"windows-949"}

# Element names of the DART XML format. Any other "<word" without a closer or attributes is body text,
# such as <당분기말> or <신설>.
DART_TAGS = frozenset(
    "A BODY CAPTION COL COLGROUP COMPANY-NAME CORRECTION COVER COVER-TITLE DOCUMENT DOCUMENT-NAME "
    "EXTRACTION FORMULA-VERSION IMAGE IMG IMG-CAPTION LIBRARY P PART PGBRK SECTION-1 SECTION-2 SECTION-3 "
    "SECTION-4 SPAN SUMMARY TABLE TABLE-GROUP TBODY TD TE TFOOT TH THEAD TITLE TR TU".split()
)
# Of those, the ones that hold elements only. Text met there belongs to no block.
CONTAINERS = frozenset(
    "BODY COLGROUP CORRECTION COVER DOCUMENT LIBRARY PART SECTION-1 SECTION-2 SECTION-3 SECTION-4 SUMMARY "
    "TABLE TABLE-GROUP TBODY TFOOT THEAD TR".split()
)
# Where rows and cells belong. Anywhere else their values would run together as plain text.
PARENTS = {"TR": {"TABLE", "THEAD", "TBODY", "TFOOT"}} | {tag: {"TR"} for tag in ("TD", "TH", "TE", "TU")}
TOKEN = re.compile(
    r"""<!--|<!\[CDATA\[|<\?|</|<(?P<name>[^\s<>/!?="'&]+)?"""
    r"""|&(?:(?P<entity>[A-Za-z][A-Za-z0-9]*);|#[0-9]+;|#x[0-9a-fA-F]+;)?"""
)
SKIPPED = {"<!--": "-->", "<![CDATA[": "]]>", "<?": "?>"}
CLOSER = re.compile(r"</([^\s<>]+)\s*>")
ATTRIBUTES = re.compile(r"""\s*/>|\s+[A-Za-z_:][\w:.-]*\s*=\s*["']""")
XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
# ENG holds an English label that is never extracted. Its value ends at the quote before the next
# attribute or the end of the tag, so quotes inside it are literal.
ENG_OPEN = re.compile(r'\sENG="')
ENG_END = re.compile(r'"(?=\s*/?>|\s+[A-Za-z_][\w:.-]*=")')
MAX_ENG = 4000
# Quotes in these are already literal.
LITERAL = re.compile(r"<!--.*?-->|<\?.*?\?>|<!\[CDATA\[.*?\]\]>", re.S)
TAG_END = re.compile(r'"\s*/?>')
# A quote followed by "name=" means the value ran into the next attribute, written some other way.
NEXT_ATTRIBUTE = re.compile(r"""["']\s*[A-Za-z_][\w:.-]*\s*=""")


def is_html(data: bytes) -> bool:
    return HTML_START.match(data) is not None


def is_inline(node: Element) -> bool:
    """Whether a browser runs this element into the text around it. Office tags such as <o:p> do."""
    return (node.tag in INLINE or ":" in node.tag) and not BOXED.search(node.get("style", ""))


def joins(node: Element) -> bool:
    """Whether its text runs into the neighbouring words without a space."""
    struck = node.tag in STRUCK or "line-through" in node.get("style", "").lower()
    return is_inline(node) and not struck


def repair_xml(data: bytes) -> bytes | None:
    """Escape characters whose meaning is clear. Return None when the text cannot be read that safely."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    if "<!DOCTYPE" in text.upper():
        return None
    # The result is read back as the bytes of the declared encoding, so only UTF-8 survives it.
    declared = re.match(r"""<\?xml[^>]*?\sencoding\s*=\s*["']([^"'>]*)""", text)
    if declared and declared[1].lower() != "utf-8":
        return None
    parts, done, position = [], 0, 0
    while match := TOKEN.search(text, position):
        token, start, position = match[0], match.start(), match.end()
        if token in SKIPPED:
            end = text.find(SKIPPED[token], position)
            if end < 0:
                return None
            position = end + len(SKIPPED[token])
            continue
        if token == "</":
            # A closer outside the format means real, unknown markup. Do not turn its opener into text.
            closer = CLOSER.match(text, start)
            if closer and closer[1] not in DART_TAGS:
                return None
            continue
        if token.startswith("<"):
            name = match["name"]
            if name in DART_TAGS and text[position : position + 1] in (" ", "\t", "\r", "\n", "/", ">"):
                continue
            if name and ATTRIBUTES.match(text, position):
                return None  # an element this format does not have: neither text nor safe to skip
            fixed = "&lt;" + token[1:]
        elif token == "&":
            fixed = "&amp;"
        else:
            entity = match["entity"]
            if entity is None or entity in XML_ENTITIES:
                continue
            value = html5.get(entity + ";")
            fixed = "".join(f"&#{ord(c)};" for c in value) if value else "&amp;" + token[1:]
        parts += [text[done:start], fixed]
        done = position
    return repair_quotes("".join([*parts, text[done:]]))


def repair_quotes(text: str) -> bytes | None:
    if 'ENG="' not in text:
        return text.encode()
    # Positions are collected once. Looking ahead from every value would take quadratic time.
    ends = [m.start() for m in ENG_END.finditer(text)]
    tag_ends = [m.start() for m in TAG_END.finditer(text)]
    literal = [m.span() for m in LITERAL.finditer(text)]
    parts, done, consumed, following = [], 0, 0, -1
    for opening in ENG_OPEN.finditer(text):
        start, at = opening.end(), bisect_left(ends, opening.end())
        if opening.start() < consumed or at == len(ends):
            continue
        end = ends[at]
        if end - start > MAX_ENG or text.find("<", start, end) >= 0:
            continue
        consumed = end + 1
        value = text[start:end]
        within = bisect_right(literal, (start, len(text))) - 1
        if '"' not in value or (within >= 0 and start < literal[within][1]):
            continue
        if NEXT_ATTRIBUTE.search(value):
            return None
        # A second tag end before the next element means the value was cut short: leave it unread.
        if following <= end:
            following = text.find("<", end + 1)
            following = len(text) if following < 0 else following
        if bisect_left(tag_ends, following) - bisect_left(tag_ends, end) > 1:
            return None
        parts += [text[done:start], value.replace('"', "&quot;")]
        done = end
    return "".join([*parts, text[done:]]).encode()


def check_repaired(root: Element):
    """Refuse a repair that leaves text where no block would take it, or a table in pieces."""
    for node in root.iter():
        if node.tag in CONTAINERS and any((s or "").strip() for s in (node.text, *(c.tail for c in node))):
            raise NormalizationError("UNSUPPORTED_FORMAT")
        if any(c.tag in PARENTS and node.tag not in PARENTS[c.tag] for c in node):
            raise NormalizationError("UNSUPPORTED_FORMAT")


def decode_html(data: bytes) -> str:
    # A NUL is invisible in a browser and cannot be stored, as in XML.
    if b"\x00" in data:
        raise NormalizationError("UNSUPPORTED_FORMAT")
    # DART declares euc-kr on filings that are really UTF-8, so the bytes decide first.
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        declared = re.search(rb"""charset\s*=\s*["']?([\w-]+)""", data[:4096], re.I)
        if declared and declared[1].lower() in KOREAN_CHARSETS:
            try:
                return data.decode("cp949")
            except UnicodeDecodeError:
                pass
    raise NormalizationError("UNSUPPORTED_FORMAT")


class TreeParser(HTMLParser):
    """Build the tree as written: no elements are invented, so XPaths match the source markup."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = [Element("#document")]
        self.pending: list[str] = []

    def flush(self):
        """Attach the collected text. Joining it piece by piece would take quadratic time."""
        if not self.pending:
            return
        parent, data = self.stack[-1], "".join(self.pending)
        self.pending.clear()
        if len(parent):
            parent[-1].tail = (parent[-1].tail or "") + data
        else:
            parent.text = (parent.text or "") + data

    def handle_starttag(self, tag, attrs):
        self.flush()
        if tag in CLOSES_P:
            depth = len(self.stack) - 1
            while self.stack[depth].tag in INLINE:
                depth -= 1
            if self.stack[depth].tag == "p":
                del self.stack[depth:]
        while self.stack[-1].tag in IMPLIED.get(tag, ()):
            self.stack.pop()
        if tag in NESTS:
            for element in reversed(self.stack):
                if element.tag == "table":
                    break
                if element.tag in NESTS[tag]:
                    raise NormalizationError("UNSUPPORTED_FORMAT")
        kept: dict[str, str] = {}
        for key, value in attrs:
            kept.setdefault(key, value or "")  # browsers keep the first of a repeated attribute
        node = Element(tag, kept)
        self.stack[-1].append(node)
        if tag not in VOID:
            self.stack.append(node)
            if len(self.stack) > MAX_DEPTH:
                raise NormalizationError("UNSUPPORTED_FORMAT")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        # Browsers read </br> as <br>, and a stray </p> as an empty paragraph. Both separate words.
        if tag == "br":
            self.handle_starttag(tag, [])
            return
        if tag in VOID:
            return
        closable = INLINE if tag in INLINE else OMITTABLE
        if tag == "html":
            closable = OMITTABLE | {"head", "body"}
        for depth in range(len(self.stack) - 1, 0, -1):
            if self.stack[depth].tag == tag:
                self.flush()
                del self.stack[depth:]
                return
            if self.stack[depth].tag not in closable:
                break
        # Stray formatting closers move no text. A stray or crossing block closer does. A stray </p> only
        # separates words: an element for it would shift the XPath of every paragraph written after it.
        if tag == "p":
            self.pending.append(" ")
        elif tag not in INLINE:
            raise NormalizationError("UNSUPPORTED_FORMAT")

    def handle_data(self, data):
        self.pending.append(data)

    def handle_decl(self, decl):
        if not DOCTYPE.fullmatch(decl):
            raise NormalizationError("UNSUPPORTED_FORMAT")

    def unknown_decl(self, data):
        raise NormalizationError("UNSUPPORTED_FORMAT")


def parse_html(data: bytes) -> Element:
    """Return the document node. A truncated filing is refused rather than partly read."""
    parser = TreeParser()
    parser.feed(decode_html(data))
    parser.close()
    parser.flush()
    if any(node.tag not in OMITTABLE for node in parser.stack[1:]):
        raise NormalizationError("UNSUPPORTED_FORMAT")
    for node in parser.stack[0].iter():
        if node.tag in UNSHOWN and (
            (node.text or "").strip()
            or any(child.tag not in UNSHOWN[node.tag] or (child.tail or "").strip() for child in node)
        ):
            raise NormalizationError("UNSUPPORTED_FORMAT")
    return parser.stack[0]
