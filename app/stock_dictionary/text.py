"""사전의 검색 키와 본문 탐색이 함께 쓰는 정규화 규칙."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from unicodedata import is_normalized, normalize

# 규칙을 바꾸면 이 값을 올린다. 사전 버전 해시에 들어간다.
KEY_RULE = "name-key-1"
# 한국은 서머타임이 없어 고정 시차를 쓴다.
KST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class Folded:
    key: str
    offsets: tuple[int, ...]  # key[i]가 원문의 몇 번째 문자였는지

    def span(self, start: int, end: int) -> tuple[int, int]:
        """키의 [start, end)를 원문의 [start, end)로 되돌린다."""
        if not 0 <= start < end <= len(self.key):
            raise ValueError("span is outside the folded key")
        return self.offsets[start], self.offsets[end - 1] + 1


def fold(text: str) -> Folded:
    """공백을 빼고 영문을 대문자로 맞춘다. 숫자와 기호(&, -, ., 괄호)는 그대로 둔다.

    위치를 원문 기준으로 돌려줘야 해서 여기서는 NFC 변환을 하지 않는다.
    정제 문단은 이미 NFC다.
    """
    if not is_normalized("NFC", text):
        raise ValueError("fold requires NFC text")
    chars, offsets = [], []
    for index, char in enumerate(text):
        if char.isspace():
            continue
        upper = char.upper()
        chars.append(upper if len(upper) == 1 else char)
        offsets.append(index)
    return Folded("".join(chars), tuple(offsets))


def search_key(name: str) -> str:
    return fold(normalize("NFC", name)).key


def business_date(instant: str | datetime) -> date:
    """UTC 시각을 한국 날짜로 바꾼다. 유효 기간과 관측일은 모두 이 날짜 기준이다."""
    if isinstance(instant, str):
        instant = datetime.fromisoformat(instant)
    if instant.tzinfo is None:
        raise ValueError("timezone is required")
    return instant.astimezone(KST).date()
