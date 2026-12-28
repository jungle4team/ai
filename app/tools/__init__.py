"""1차 시연에서 Agent가 선택할 수 있는 도구."""

from app.tools.stocks import lookup_symbol
from app.tools.trade import create_order_draft

DEMO_TOOLS = (create_order_draft, lookup_symbol)
