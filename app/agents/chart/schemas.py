from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Indicator = Literal[
    "이동평균선",
    "일목균형표",
    "MACD",
    "엔벨로프",
    "파라볼릭 SAR",
    "ADX",
    "RSI",
    "스토캐스틱",
    "CCI",
    "볼린저밴드",
    "ATR",
    "거래량",
    "매물대",
    "OBV",
]


class ChartParams(BaseModel):
    """생략한 설정은 현재 차트를 유지한다. 종목명과 별칭은 화면의 종목 목록에서 확인한다."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, frozen=True)

    stock_name: str | None = Field(description="요청한 종목 하나의 이름, 별칭 또는 코드. 생략하면 null")
    frame: Literal["day", "week", "month"] | None
    enable: list[Indicator]
    disable: list[Indicator]
    clear_all: bool = Field(description="모든 지표를 끄라는 요청일 때만 true")
    ma_mode: Literal["add", "remove", "replace"] | None
    periods: list[int] = Field(description="이동평균선 기간 2~400일, 최대 5개. 없으면 빈 배열")

    @model_validator(mode="before")
    @classmethod
    def merge_moving_average(cls, data: Any) -> Any:
        """모델이 기간 추가와 이동평균선 켜기를 함께 보내면 같은 뜻이므로 기간 설정만 남긴다."""
        if not isinstance(data, dict) or not data.get("periods"):
            return data
        enable = data.get("enable")
        if data.get("ma_mode") not in ("add", "replace") or not isinstance(enable, list):
            return data
        return {**data, "enable": [name for name in enable if name != "이동평균선"]}

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if self.stock_name is not None and not 1 <= len(self.stock_name) <= 60:
            raise ValueError("종목명을 확인해 주세요.")
        if not any((self.stock_name, self.frame, self.enable, self.disable, self.clear_all, self.periods)):
            raise ValueError("차트 변경 내용이 없습니다.")
        indicators = self.enable + self.disable
        if len(set(indicators)) != len(indicators) or (self.clear_all and self.disable):
            raise ValueError("지표 설정이 중복됩니다.")
        if bool(self.periods) != bool(self.ma_mode) or (self.periods and "이동평균선" in indicators):
            raise ValueError("이동평균선 설정을 확인해 주세요.")
        if self.clear_all and self.ma_mode == "remove":
            raise ValueError("지표 전체 해제와 기간 제거를 함께 사용할 수 없습니다.")
        if (
            len(self.periods) > 5
            or len(set(self.periods)) != len(self.periods)
            or any(not 2 <= n <= 400 for n in self.periods)
        ):
            raise ValueError("기간 범위와 개수를 확인해 주세요.")
        return self
