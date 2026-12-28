from functools import cache

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI
from langsmith import tracing_context

from app.common.config import Settings
from app.common.schemas import AgentRequest, AgentResponse
from app.orchestrator.executor import ApplyForm
from app.orchestrator.graph import build_graph


@cache
def _configured_model() -> ChatOpenAI | None:
    settings = Settings()
    if not settings.openai_api_key:
        return None
    return ChatOpenAI(
        model=settings.openai_model,
        api_key=settings.openai_api_key,
        timeout=12,
        max_retries=0,
        store=False,
    )


async def orchestrate(
    request: AgentRequest,
    *,
    apply_form: ApplyForm | None = None,
    model: BaseChatModel | None = None,
) -> AgentResponse:
    """Speech와 텍스트 입력이 공유하는 진입점. 화면 연동은 서버가 제공한다."""
    if model is None:
        model = _configured_model()
    if model is None:
        return AgentResponse(request_id=request.request_id, status="error", answer="모델 설정이 필요해요.")

    # 주문 내용과 원문 요청은 LangSmith로 전송하지 않는다.
    with tracing_context(enabled=False):
        graph = build_graph(model, apply_form=apply_form)
        state = await graph.ainvoke({"request": request})
        return state["response"]
