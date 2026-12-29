"""가격을 생략한 단일 주문만 프론트의 지정가 후보 조회로 전달한다."""

import re
from typing import Literal

from langchain_core.tools import ToolException

from app.tools.stocks import Stock, normalize, without_stock

_VENUE = re.compile(r"(?P<KRX>KRX|한국거래소|케이알엑스)|(?P<NXT>NXT|넥스트레이드|엔엑스티)")
_SIDE = re.compile(
    r"(?P<BUY>매수|매입|구매|사줘|사주세요|사줄래|사자|살래|사고싶어)|"
    r"(?P<SELL>매도|처분|판매|팔아|팔자|팔래|팔고싶어)"
)
_SHARES = re.compile(r"([0-9]+|[영공일이삼사오육칠팔구십백천만억한두세네다섯여섯일곱여덟아홉열스물]+)주")
_FILLER = re.compile(r"주식|주문서?|줄래|에서|으로|로|을|를|만|좀|지금|바로|해|줘|주세요|요|부탁|작성|[.!?]")


def reference_venue(text: str, stock: Stock | None, side: str, quantity: int) -> Literal["KRX", "NXT"] | None:
    # 모델이 종목이나 잘못된 가격을 누락해도 현재 차트/호가로 대체하지 않는다.
    terms = without_stock(text, stock) if stock else normalize(text)
    if not terms:
        raise ToolException("종목 하나와 주문 조건을 다시 말씀해 주세요.")
    if "시장가" in terms:
        raise ToolException("시장가와 지정가를 구분하지 못해 가격 후보를 요청하지 않았어요.")
    if re.search(r"지정가|원|주당|₩|가격|총액|예산", terms):
        raise ToolException("주당 지정가를 확인해 주세요.")
    if not stock:
        terms = re.sub(r"(?:지금)?(?:보고있는|현재|이)?(?:차트(?:의?종목)?|종목)", "", terms, count=1)
    venues = list(_VENUE.finditer(terms))
    if len(venues) > 1:
        raise ToolException("거래소를 하나만 말씀해 주세요.")
    terms = _VENUE.sub("", terms)
    # "사 주세요"의 "사 주"를 두 번째 수량으로 읽지 않도록 방향 표현부터 제거한다.
    directions = list(_SIDE.finditer(terms))
    if len(directions) != 1 or directions[0].lastgroup != side:
        raise ToolException("매수와 매도 중 한 방향을 말씀해 주세요.")
    terms = _SIDE.sub("", terms)
    shares = _SHARES.findall(terms)
    if len(shares) != 1 or (shares[0].isdigit() and int(shares[0]) != quantity):
        raise ToolException("종목과 수량을 다시 말씀해 주세요.")
    terms = _SHARES.sub("", terms)
    if _FILLER.sub("", terms):
        raise ToolException("종목 하나와 주문 조건을 다시 말씀해 주세요.")
    if not venues:
        return None
    return "KRX" if venues[0].lastgroup == "KRX" else "NXT"
