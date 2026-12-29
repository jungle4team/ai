import re
from html import unescape
from html.parser import HTMLParser

from .common import body_hash, clean
from .schemas import Candidate, NewsParagraph, NewsRequest, NewsResponse, Offset

BOUNDARY = {"p", "div", "br", "article", "section", "li", "h1", "h2", "h3", "blockquote"}
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
IGNORE = {"script", "style", "aside", "iframe", "noscript", "template", "head"}
NOISE = re.compile(
    r"(?:^|[\s_-])(ad|ads|advert|advertisement|banner|byline|copyright|reporter)(?:$|[\s_-])", re.I
)
BRACKET_CREDIT = re.compile(r"^[\[(][^\])]{1,60}(?:기자|특파원)[\])]\s*")
TRAILER = re.compile(
    r"(?<!\s)\s+(?:[ⓒ©]|copyright\b|무단\s*전재.{0,40}금지|[가-힣]{2,5}\s*기자\s+[\w.+-]+@[\w.-]+$)", re.I
)
CREDIT = re.compile(
    r"^(?:[\[(][^\])]{1,40}[\])]\s*)?[가-힣]{2,5}\s*(?:특파원|기자)"
    r"(?:\s*[\w.+-]+@[\w.-]+)?(?:$|\s*[=:]\s*)"
)
FOOTER = re.compile(
    r"^(?:광고|\[광고\].*|AD|[\w.+-]+@[\w.-]+)$"
    r"|^(?:©|ⓒ|저작권자|copyright\b|무단\s*전재.*금지)",
    re.I,
)
COMPANY = re.compile(
    r"(?<!\w)([가-힣A-Za-z0-9]+(?:전자|산업|건설|화학|바이오|금융|제약|테크|에너지|반도체|자동차|"
    r"홀딩스|은행|증권|통신|시스템즈))(?=$|[^\w]|은|는|이|가|과|와|의|에|를|을)"
)


class ArticleParser(HTMLParser):
    """Track raw offsets separately from decoded and normalized paragraph text."""

    def __init__(self, content: str):
        super().__init__(convert_charrefs=False)
        self.content = content
        self.lines = [0, *(m.end() for m in re.finditer("\n", content))]
        self.hidden: list[str] = []
        self.in_paragraph = False
        self.parts: list[tuple[int, str]] = []
        self.blocks: list[NewsParagraph] = []

    def position(self):
        line, col = self.getpos()
        return self.lines[line - 1] + col

    def handle_starttag(self, tag, attrs):
        if not self.hidden and tag in BOUNDARY:
            self.flush()
        if not self.hidden and tag == "p":
            self.in_paragraph = True
        labels = " ".join(v or "" for k, v in attrs if k in ("id", "class"))
        if tag not in VOID and (self.hidden or tag in IGNORE or NOISE.search(labels)):
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in self.hidden:
                while self.hidden.pop() != tag:
                    pass
        elif tag in BOUNDARY:
            self.flush()
            if tag == "p":
                self.in_paragraph = False

    def handle_data(self, data):
        if self.hidden:
            return
        start = self.position()
        for line in data.splitlines(keepends=True):
            self.parts.append((start, line))
            if not self.in_paragraph and line.endswith(("\r", "\n")):
                self.flush()
            start += len(line)

    def handle_entityref(self, name):
        if not self.hidden:
            start = self.position()
            end = start + len(name) + 1
            self.parts.append((start, self.content[start : end + (self.content[end : end + 1] == ";")]))

    def handle_charref(self, name):
        self.handle_entityref("#" + name)

    def flush(self):
        if not self.parts:
            return
        parts, self.parts = self.parts, []
        raw = "".join(piece for _, piece in parts)
        left = len(raw) - len(raw.lstrip())
        trimmed = raw.strip()
        if match := BRACKET_CREDIT.match(trimmed) or CREDIT.match(trimmed):
            left += match.end()
        right = len(raw.rstrip())
        if trailer := TRAILER.search(raw, left, right):
            right = trailer.start()
        text = clean(unescape(raw[left:right]))
        if not text or FOOTER.match(text):
            return

        # Inline tags create gaps in the source, even within a single sentence.
        def offset(index):
            for start, piece in parts:
                if index < len(piece):
                    return start + index
                index -= len(piece)
            raise IndexError

        self.blocks.append(
            NewsParagraph(
                text=text, section_path=[], locator=Offset(start=offset(left), end=offset(right - 1) + 1)
            )
        )


def normalize_news(request: NewsRequest) -> NewsResponse:
    parser = ArticleParser(request.input.content)
    parser.feed(request.input.content)
    parser.close()
    parser.flush()
    candidates = {}
    for index, block in enumerate(parser.blocks):
        for name in COMPANY.findall(block.text):
            candidates.setdefault(
                name, Candidate(name=name, corp_code=None, stock_code=None, block_index=index)
            )
    return NewsResponse(
        **request.model_dump(exclude={"input"}),
        blocks=parser.blocks,
        body_hash=body_hash(parser.blocks),
        company_candidates=list(candidates.values()),
        disclosure=None,
    )
