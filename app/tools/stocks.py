# 종목 마스터 연동 전 시연용 목록. 부분 일치로 종목을 추측하지 않는다.
DEMO_STOCKS = {
    "005930": ("삼성전자", "삼전"),
    "000660": ("SK하이닉스", "하이닉스", "하닉"),
    "010140": ("삼성중공업",),
}


def resolve_symbol(stock_name: str | None) -> str | None:
    if not stock_name:
        return None
    name = stock_name.replace(" ", "").upper()
    for code, aliases in DEMO_STOCKS.items():
        if name == code or name in aliases:
            return code
    return None
