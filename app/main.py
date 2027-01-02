from fastapi import FastAPI

from app.common.config import Settings, configure_langsmith
from app.common.schemas import AgentRequest, AgentResponse
from app.news.router import router as news_router
from app.orchestrator.service import orchestrate
from app.speech.router import router as speech_router

configure_langsmith(Settings())
app = FastAPI(title="AI 서버")
app.include_router(speech_router)
app.include_router(news_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/agent/requests", response_model=AgentResponse, summary="에이전트 요청 처리")
async def request_agent(request: AgentRequest) -> AgentResponse:
    """답변과 선택적인 화면 동작(action)을 반환한다. 주문을 생성하거나 제출하지 않는다."""
    return await orchestrate(request)
