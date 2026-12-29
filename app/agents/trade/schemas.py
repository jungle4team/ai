from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, PositiveInt, model_validator


def validate_symbol(value: str) -> str:
    if len(value) != 6 or not value.isascii() or not value.isalnum() or value != value.upper():
        raise ValueError("종목 코드는 영문 대문자와 숫자 6자리여야 합니다.")
    return value


StockSymbol = Annotated[str, AfterValidator(validate_symbol)]


class OrderIntent(BaseModel):
    """사용자가 말한 주문 조건. 계좌, 서버 초안 ID, 제출 권한은 포함하지 않는다."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    symbol: StockSymbol | None = None
    side: Literal["BUY", "SELL"] | None = None
    quantity: PositiveInt | None = None  # 주
    order_type: Literal["LIMIT", "MARKET"] | None = None
    limit_price: PositiveInt | None = None  # 주당 원화 가격

    @model_validator(mode="after")
    def check_market_price(self) -> Self:
        if self.order_type == "MARKET" and self.limit_price is not None:
            raise ValueError("시장가 주문에는 지정가를 입력할 수 없습니다.")
        return self

    @property
    def missing_fields(self) -> list[str]:
        """되물을 항목을 초안에서 계산해 별도 상태와 어긋나지 않게 한다."""
        required = ["symbol", "side", "quantity", "order_type"]
        if self.order_type == "LIMIT":
            required.append("limit_price")
        return [field for field in required if getattr(self, field) is None]


class LimitReference(BaseModel):
    """프론트가 현재 계좌와 거래소에서 지정가 후보를 요청하는 데 필요한 조건."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    symbol_source: Literal["EXPLICIT", "CURRENT_CHART"]
    symbol: StockSymbol | None
    side: Literal["BUY", "SELL"]
    quantity: PositiveInt
    venue: Literal["KRX", "NXT"] | None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if (self.symbol_source == "EXPLICIT") != (self.symbol is not None):
            raise ValueError("종목을 직접 지정했을 때만 코드가 필요합니다.")
        return self
