from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.agents.chart.schemas import ChartParams

# 화면에 보이는 이름 그대로 쓴다. 주문 단추가 있는 블록(주문, 오늘 주문)은 AI가 다룰 수 없어 목록에 없다.
Block = Literal[
    "차트",
    "내 계좌",
    "관심종목",
    "호가",
    "크게 움직인 날",
    "누가 샀을까",
    "종목 정보",
    "업종과 비교",
    "체결",
    "계좌 요약",
    "보유 종목",
]


def check_name(value: str) -> str:
    if not 1 <= len(value) <= 60:
        raise ValueError("이름을 확인해 주세요.")
    return value


# 길이 제한은 모델에 주는 스키마에 넣지 않고 받은 뒤에 확인한다.
Name = Annotated[str, AfterValidator(check_name)]
StockName = Annotated[Name, Field(description="발화에 나온 종목명, 별칭 또는 코드 하나")]


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, frozen=True)


class GoPage(Step):
    """화면을 옮긴다. my_tab은 사용자가 직접 만든 '내 탭' 화면이다."""

    kind: Literal["go_page"]
    page: Literal["home", "account", "my_tab", "mypage", "settings"]


class ShowStock(Step):
    """종목을 화면에 띄운다. "삼성전자 보여 줘"."""

    kind: Literal["show_stock"]
    stock_name: StockName


class CompareStocks(Step):
    """두 종목을 견준다. 하나만 말했으면 stock_name은 null이고, 화면이 지금 보는 종목을 쓴다."""

    kind: Literal["compare_stocks"]
    stock_name: Name | None
    other_name: StockName


class SetChart(ChartParams):
    """차트의 종목·봉·지표를 바꾼다. update_chart와 같고 분봉·시간봉도 된다."""

    kind: Literal["set_chart"]
    frame: Literal["1m", "3m", "5m", "10m", "15m", "30m", "1h", "2h", "4h", "day", "week", "month"] | None


class SetChartStyle(Step):
    """차트 모양을 바꾸거나 지지선·저항선을 켜고 끈다. 말하지 않은 값은 null."""

    kind: Literal["set_chart_style"]
    chart_type: Literal["candle", "hollow", "bar", "line", "heikin"] | None
    support_lines: bool | None

    @model_validator(mode="after")
    def check_change(self):
        if self.chart_type is None and self.support_lines is None:
            raise ValueError("차트 모양의 변경 내용이 없습니다.")
        return self


class SetBlock(Step):
    """블록 하나를 켜거나(show) 끄거나(hide) 크게 본다(enlarge). restore는 크게 본 것을 되돌린다."""

    kind: Literal["set_block"]
    block: Block
    action: Literal["show", "hide", "enlarge", "restore"]


class OpenTab(Step):
    """이름을 말한 내 탭을 연다. "급락 점검 탭 열어 줘"."""

    kind: Literal["open_tab"]
    name: Name


class MakeTab(Step):
    """내 탭을 새로 만든다. blocks는 말한 블록만 담는다.
    "나한테 맞는", "자주 쓰는 것으로"처럼 사용 습관을 바탕으로 하라면 from_usage=true, blocks=[]다."""

    kind: Literal["make_tab"]
    name: Name | None = Field(description="사용자가 정한 탭 이름. 없으면 null")
    blocks: list[Block]
    from_usage: bool

    @model_validator(mode="after")
    def check_source(self):
        if self.from_usage == bool(self.blocks):
            raise ValueError("담을 블록과 사용 습관 가운데 하나만 정해야 합니다.")
        return self


class SetFlowTerm(Step):
    """'누가 샀을까' 블록의 투자자별 순매수 기간. 최근 1, 5, 20거래일만 있다."""

    kind: Literal["set_flow_term"]
    days: Literal[1, 5, 20]


class SortHome(Step):
    """홈의 종목 순위를 다시 세운다."""

    kind: Literal["sort_home"]
    key: Literal["change", "volume", "value", "market_cap"]
    descending: bool = Field(description="많이 오른·많은·큰 순이면 true, 많이 내린·적은 순이면 false")


class SetWatchlist(Step):
    """관심종목에 넣거나(on=true) 뺀다(on=false)."""

    kind: Literal["set_watchlist"]
    stock_name: StockName
    on: bool


class SetTheme(Step):
    """화면 색을 바꾼다."""

    kind: Literal["set_theme"]
    theme: Literal["light", "dark", "system"]


class Undo(Step):
    """AI가 방금 바꾼 화면을 되돌린다. 주문 취소가 아니다."""

    kind: Literal["undo"]


ScreenStep = (
    GoPage
    | ShowStock
    | CompareStocks
    | SetChart
    | SetChartStyle
    | SetBlock
    | OpenTab
    | MakeTab
    | SetFlowTerm
    | SortHome
    | SetWatchlist
    | SetTheme
    | Undo
)


class ScreenPlan(BaseModel):
    """말한 순서대로 할 화면 조작. 종목·탭 이름은 화면이 확인하고, 주문은 담을 수 없다."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    steps: list[ScreenStep] = Field(description="말한 순서대로 1~6개")

    @model_validator(mode="after")
    def check_size(self):
        if not 1 <= len(self.steps) <= 6:
            raise ValueError("화면 조작은 한 번에 1~6개까지 할 수 있습니다.")
        return self
