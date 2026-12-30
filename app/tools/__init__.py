"""도구의 실행 위치는 등록할 때 정한다. 모델은 도구 이름과 인자만 선택한다."""

from app.tools.client.chart import update_chart
from app.tools.client.screen import control_screen
from app.tools.client.trade import open_order_review
from app.tools.server.market import lookup_symbol

CLIENT_TOOLS = (open_order_review, update_chart, control_screen)
SERVER_TOOLS = (lookup_symbol,)
