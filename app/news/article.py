import re
from html import unescape
from html.parser import HTMLParser

from .common import NormalizationError, body_hash, clean
from .schemas import Candidate, NewsParagraph, NewsRequest, NewsResponse, Offset

BOUNDARY = {"p", "div", "br", "article", "section", "li", "h1", "h2", "h3", "blockquote"}
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
IGNORE = {"script", "style", "aside", "iframe", "noscript", "template", "head"}
NOISE = re.compile(
    r"(?:^|[\s_-])(ad|ads|advert|advertisement|banner|byline|copyright|reporter)(?:$|[\s_-])", re.I
)
BRACKET_CREDIT = re.compile(r"^[\[(][^\])]{1,60}(?:기자|특파원)[\])]\s*")
EMAIL = r"(?:[\w.+-]+@[\w.-]+|\[email\s+protected\])"
SIGNATURE = re.compile(
    rf"(?:[가-힣]{{2,10}}\s*=\s*)?[가-힣]{{2,5}}(?:\s+[\w.]{{2,20}})?\s*(?:특파원|기자)\s+{EMAIL}"
    rf"|/?(?:[\w.]{{2,20}}\s+)?[가-힣]{{2,5}}(?:\s*기자)?\s*\({EMAIL}\)"
    rf"|(?:[☞◎]\s*[\w.]+(?:\s+[\w.]+)?\s+)?{EMAIL}",
    re.I,
)
RELATED = re.compile(r"(?:관련|추천)\s*(?:기사|뉴스)")
DATED_LINK = re.compile(r"- .+\d{4}\.\d{2}\.\d{2}")
TIP_LINE = re.compile(
    r"제보는 카카오톡 [\w-]+|※\s*['‘]?당신의 제보가 뉴스가 됩니다['’]?"
    r"|\[카카오톡\] .{1,30} 검색해 채널 추가|\[전화\] [\d -]+"
    rf"|\[메일\] {EMAIL}|\(끝\)"
)
COPYRIGHT = (
    r"(?:[ⓒ©]|copyright\b|[<\[]?저작권자\s*(?:\(c\)|[ⓒ©:：])"
    r"|무단\s*전재\b.{0,40}금지(?:합니다)?\b)"
)
TRAILER = re.compile(rf"(?<!\s)\s+{COPYRIGHT}", re.I)
INLINE_CREDIT = re.compile(rf"(?<!\s)\s+[가-힣]{{2,5}}\s*기자\s+{EMAIL}$", re.I)
CREDIT = re.compile(
    r"^(?:[\[(][^\])]{1,40}[\])]\s*)?[가-힣]{2,5}\s*(?:특파원|기자)"
    rf"(?:\s*{EMAIL})?(?:$|\s*[=:]\s*)"
)
FOOTER = re.compile(rf"^(?:광고|\[광고\].*|AD)$|^{COPYRIGHT}", re.I)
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
        self.signature_at: int | None = None

    def parse(self) -> list[NewsParagraph]:
        self.feed(self.content)
        self.close()
        self.flush()
        body = self.without_related_links()
        while body and (TIP_LINE.fullmatch(body[-1].text) or RELATED.fullmatch(body[-1].text)):
            body.pop()
        return body

    def without_related_links(self) -> list[NewsParagraph]:
        """Skip only links following a standalone heading. The article may resume below."""
        body = []
        index = 0
        while index < len(self.blocks):
            block = self.blocks[index]
            if RELATED.fullmatch(block.text):
                following = index + 1
                while following < len(self.blocks) and DATED_LINK.fullmatch(self.blocks[following].text):
                    following += 1
                if following > index + 1:
                    index = following
                    continue
                # A single undated headline after a byline at the very end.
                if index == self.signature_at and index > 0 and index + 2 == len(self.blocks):
                    break
            body.append(block)
            index += 1
        return body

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
        right = len(raw.rstrip())
        if trailer := TRAILER.search(raw, left, right):
            right = trailer.start()
        trimmed = raw[left:right]
        if SIGNATURE.fullmatch(unescape(trimmed)):
            self.signature_at = len(self.blocks)
            return
        if match := BRACKET_CREDIT.match(trimmed) or CREDIT.match(trimmed):
            left += match.end()
        if credit := INLINE_CREDIT.search(raw, left, right):
            right = credit.start()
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


def has_garbled_publisher(content: str, publisher: str) -> bool:
    """Detect known misdecodings without rewriting the source used for offsets."""
    if re.search("[가-힣]", content) or not re.search("[가-힣]{2,}", publisher):
        return False
    # These single-byte encodings were observed in collected Korean articles.
    name = publisher.encode("utf-8")
    return any(
        name.decode(codec, errors="replace") in content
        for codec in ("mac_latin2", "mac_cyrillic", "ptcp154", "cp866", "cp1256")
    )


def normalize_news(request: NewsRequest) -> NewsResponse:
    content = request.input.content
    if has_garbled_publisher(content, request.input.publisher):
        raise NormalizationError("UNSUPPORTED_FORMAT")
    blocks = ArticleParser(content).parse()
    candidates = {}
    for index, block in enumerate(blocks):
        for name in COMPANY.findall(block.text):
            candidates.setdefault(
                name, Candidate(name=name, corp_code=None, stock_code=None, block_index=index)
            )
    return NewsResponse(
        **request.model_dump(exclude={"input"}),
        blocks=blocks,
        body_hash=body_hash(blocks),
        company_candidates=list(candidates.values()),
        disclosure=None,
    )
