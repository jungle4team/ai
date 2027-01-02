import re
from html import unescape
from html.parser import HTMLParser

from .common import NormalizationError, body_hash, clean
from .schemas import Candidate, NewsParagraph, NewsRequest, NewsResponse, Offset

BOUNDARY = {"p", "div", "br", "article", "section", "li", "h1", "h2", "h3", "blockquote"}
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
IGNORE = {"script", "style", "aside", "iframe", "noscript", "template", "head"}
MARKUP = BOUNDARY | set(
    "html body thead tbody tfoot tr th td colgroup dt dd rt rp option optgroup "
    "span strong em b i u small sup sub h4 h5 h6".split()
)
CLOSING_TAG = re.compile(r"</\s*([A-Za-z][\w:.-]*)\s*>")
# HTMLParser accepts ratios and title words as attributes of <p> or <a>.
ANGLE_TEXT = re.compile(r"<[A-Z]+(?:/[A-Z]+| [A-Z][a-z][^<>]*)>")
# Inspect only the prefix before a nested bracket. HTMLParser handles quoted
# attributes, including values that contain '<' or '>'.
TAG_PREFIX = re.compile(r"<([^<>]*)")
OPEN_ATTRIBUTE = re.compile(r"""=\s*(?:"[^"]*|'[^']*|“[^”]*|‘[^’]*)\Z""")
TITLE_WORDS = re.compile(r"(?:[A-Z][a-z]*(?: [\w&:+'’.,!?-]+)+|[A-Za-z]+[가-힣]+)")
COMPLETE_MARKUP = re.compile(r"<[^<>]*>")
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
REACTION = r"- (?:좋아요|응원해요|후속 원해요) [\d,]+"
KBS_CONTROLS = (
    r"▷\s*카카오톡\s*[:：]\s*['‘]?KBS제보['’]?\s*검색,?\s*채널 추가"
    rf"|▷\s*전화\s*[:：]\s*[\d, -]+|▷\s*이메일\s*[:：]\s*{EMAIL}"
    r"|▷\s*유튜브, 네이버, 다음에서도 KBS뉴스를 구독해주세요!"
    rf"|이 기사가 좋으셨다면|{REACTION}"
)
TF_CONTROLS = (
    r"카카오톡: ['‘]?더팩트제보['’]? 검색"
    rf"|이메일: {EMAIL}|뉴스 홈페이지: https?://\S+"
    r"|네이버 메인 더팩트 구독하고 \[특종보자→\]|그곳이 알고싶냐\? \[영상보기→\]"
)
# One line per normalized paragraph. Require the publisher's whole trailing panel.
PUBLISHER_FOOTERS = {
    "KBS": rf"■ 제보하기(?:\n(?:{KBS_CONTROLS}))+",
    "뉴스웨이": r"(?:관련 ?기사\n)?저작권자\n댓글",
    "노컷뉴스": r"영문기사 보기 \(View English Article\)",
    "조선비즈": r"※ This article has been translated by AI\. Share your feedback here\.",
    "스포츠서울": r"기사추천\n[\d,]+",
    "디지털타임스": rf"[가-힣]{{2,10}} ?= ?[가-힣]{{2,5}} ?기자 ?\({EMAIL}\)",
    "더팩트": (
        rf"(?:\[[가-힣]+부 \| {EMAIL}\]\n)?"
        r"- 발로 뛰는 <더팩트>는 24시간 여러분의 제보를 기다립니다\."
        rf"(?:\n· (?:{TF_CONTROLS}))+"
    ),
    "연합뉴스TV": (
        r"연합뉴스TV 기사문의 및 제보 ?[:：] ?카톡/라인 [\w-]+"
        rf"(?:\n(?:당신이 담은 순간이 뉴스입니다!|{REACTION}|ADVERTISEMENT))*"
    ),
}
SPORTS_CONTACT = re.compile(r"[.!?…] (?P<email>[\w.+-]+@sportsseoul\.com)$", re.I)
PHOTO_CONTACT = re.compile(
    r"\d{4}\.\d{1,2}\.\d{1,2}(?: \[[^\]]{1,30}기자단\])? (?P<email>[\w.+-]+@yna\.co\.kr)$", re.I
)
# Keep the usual credit cutoffs unless the marker is part of a sentence.
# A Korean predicate, English list/clause, or bracketed English title can
# continue past the marker. Bound lookahead to the current sentence.
# A dot between digits belongs to a date or decimal, not a sentence boundary.
KOREAN_CLAUSE = r"(?:[^.!?。\n©ⓒ]|(?<=\d)\.(?=\d)){1,120}[가-힣][다요][.!?]"
# A lowercase continuation ending in sentence punctuation differs from a
# publisher name. Keep explicit attribution and rights notices as cutoffs.
ENGLISH_CLAUSE = (
    r"(?-i:copyright(?:,| [a-z]+,)\s+[a-z])"
    r"|copyright(?!\s+(?:by\b|all rights reserved\b))"
    r"(?-i:\s+[a-z][^.!?\n©ⓒ]{0,120}[.!?](?=\s|\Z))"
)
REPRINT_NOTICE = r"\s*무단\s*전재\b.{0,40}금지(?:합니다)?[.!]?\s*\Z"
BRACKETED_TITLE = r"(?-i:(?: [A-Z][a-z]+){1,8}\])"
COPYRIGHT = (
    rf"(?:ⓒ|©(?={REPRINT_NOTICE})|©(?!{KOREAN_CLAUSE})"
    rf"|(?!{ENGLISH_CLAUSE})copyright\b(?!{KOREAN_CLAUSE}|{BRACKETED_TITLE})"
    r"|[<\[]?(?:저작권자|copyright)\s*(?:\(c\)|[ⓒ©:：])"
    rf"|무단\s*전재\b.{{0,40}}금지(?:합니다)?\b(?!{KOREAN_CLAUSE}))"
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
        self.last_close = {m[1].lower(): m.start() for m in CLOSING_TAG.finditer(content)}
        self.last_bracket = content.rfind(">")
        self.last_comment_end = content.rfind("-->")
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

    def literal_bracket(self, i):
        # Consume only '<' so later markup, entities and newlines retain their offsets.
        self.handle_data("<")
        return i + 1

    def parse_starttag(self, i):
        if i >= self.last_bracket:
            return self.literal_bracket(i)
        prefix = TAG_PREFIX.match(self.rawdata, i)
        words = prefix[1]
        # A second '<' starts a new candidate unless it is inside a quoted value.
        if self.rawdata[prefix.end()] == "<" and not OPEN_ATTRIBUTE.search(words):
            return self.literal_bracket(i)
        if "=" not in words:
            # Decide before HTMLParser can switch into script/style mode.
            if TITLE_WORDS.fullmatch(words) or (
                words.istitle()
                and words.isalpha()
                and len(words) > 1
                and words.lower() not in BOUNDARY
                and self.last_close.get(words.lower(), -1) < i
            ):
                return self.literal_bracket(i)
        end = super().parse_starttag(i)
        return end if end >= 0 else self.literal_bracket(i)

    def parse_endtag(self, i):
        if COMPLETE_MARKUP.match(self.rawdata, i):
            return super().parse_endtag(i)
        return self.literal_bracket(i)

    def parse_comment(self, i, report=True):
        if i + 4 <= self.last_comment_end:
            return super().parse_comment(i, report)
        return self.literal_bracket(i)

    def parse_pi(self, i):
        if COMPLETE_MARKUP.match(self.rawdata, i):
            return super().parse_pi(i)
        return self.literal_bracket(i)

    def parse_html_declaration(self, i):
        if self.rawdata.startswith("<!--", i):
            return self.parse_comment(i)
        if COMPLETE_MARKUP.match(self.rawdata, i) and not re.match(r"[가-힣]", self.rawdata[i + 2]):
            end = super().parse_html_declaration(i)
            if end >= 0:
                return end
        return self.literal_bracket(i)

    def handle_starttag(self, tag, attrs):
        # HTMLParser also reports literal titles such as <ABC, 기업의 미래> as start tags.
        raw = self.get_starttag_text()
        if (
            not self.hidden
            and tag not in IGNORE
            and tag not in VOID
            and not raw.endswith("/>")
            and not FOOTER.match(raw)
            and not any(value is not None for _, value in attrs)
            and ((tag not in MARKUP and tag not in self.last_close) or ANGLE_TEXT.fullmatch(raw))
        ):
            self.handle_data(raw)
            return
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
        # Avoid splitting a bracketed notice at its own copyright symbol.
        if raw.startswith(("<저작권자", "[저작권자"), left) and FOOTER.match(raw[left:right]):
            return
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


def trim_contact(block: NewsParagraph, content: str, pattern: re.Pattern[str]) -> None:
    """Shorten the source range using the original spacing, before normalization."""
    if match := pattern.search(block.text):
        email = match["email"]
        loc = block.locator
        raw = content[loc.start : loc.end]
        if raw.endswith(email):
            loc.end = loc.start + len(raw.removesuffix(email).rstrip())
            block.text = block.text.removesuffix(email).rstrip()


def trim_controls(blocks: list[NewsParagraph], publisher: str, content: str) -> None:
    if publisher == "KBS" and blocks and blocks[0].text == "기사 본문 영역":
        blocks.pop(0)
    pattern = PUBLISHER_FOOTERS.get(publisher)
    if not pattern:
        return
    lines = "\n".join(b.text for b in blocks)
    if footer := re.search(rf"^(?:{pattern})\Z", lines, re.MULTILINE):
        count = footer[0].count("\n") + 1
        del blocks[-count:]
        if publisher == "스포츠서울" and blocks:
            trim_contact(blocks[-1], content, SPORTS_CONTACT)
    if publisher == "연합뉴스TV":
        for block in blocks:
            trim_contact(block, content, PHOTO_CONTACT)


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
    trim_controls(blocks, request.input.publisher, content)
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
