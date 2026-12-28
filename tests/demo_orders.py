"""Docker 터미널에서 테스트 주문서와 종목 조회를 재현한다. --live만 외부 모델을 호출한다."""

import argparse
import asyncio
from uuid import uuid4

from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage

from app.agents.trade.schemas import OrderIntent
from app.common.order_form import OrderFormAck, apply_order_form
from app.common.schemas import AgentRequest
from app.orchestrator.service import orchestrate


class ScriptedModel(FakeMessagesListChatModel):
    """API 키가 없는 환경에서 고정된 예제에만 사용하는 모델 대역."""

    def bind_tools(self, tools, **kwargs):
        return self


async def show_draft(request_id: str, intent: OrderIntent) -> OrderFormAck:
    print("테스트 주문서", intent.model_dump_json())
    return {"request_id": request_id, "applied": True}


async def run(text: str, model=None):
    request = AgentRequest(request_id=uuid4().hex, conversation_id="demo", text=text)
    print(f"\n입력  {text}")
    response = await orchestrate(request, model=model)
    print(f"응답  [{response.status}] {response.answer}")
    print("action", response.action.model_dump_json() if response.action else "null")
    if response.action is not None:
        applied = await apply_order_form(response, show_draft)
        print("터미널 표시 확인", applied)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", metavar="가상_주문_문장", help="이 문장만 실제 OpenAI 모델에 전달")
    args = parser.parse_args()
    if args.live:
        await run(args.live)
        return

    print("고정된 모델 응답 + 실제 LangGraph·도구 실행 · 터미널 표시만 확인")
    order = {"stock_name": "삼전", "side": "BUY", "order_type": "MARKET", "quantity": 10, "limit_price": None}
    examples = [
        ("삼전 10주 시장가로 사줘", "open_order_review", order),
        ("삼전 시장가로 팔아줘", "open_order_review", {**order, "side": "SELL", "quantity": None}),
        ("하닉 종목 코드 알려줘", "lookup_symbol", {"stock_name": "하닉"}),
    ]
    for text, name, fields in examples:
        message = AIMessage(content="", tool_calls=[{"name": name, "args": fields, "id": "demo"}])
        await run(text, ScriptedModel(responses=[message]))


if __name__ == "__main__":
    asyncio.run(main())
