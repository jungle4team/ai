from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator


class OrderIntent(BaseModel):
    """사용자가 말한 주문 조건. 계좌, 서버 초안 ID, 제출 권한은 포함하지 않는다."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    symbol: str | None = Field(default=None, pattern=r"^[0-9A-Z]{6}$")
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


# 기존 화면 콜백의 타입 이름을 유지한다.
OrderDraft = OrderIntent
