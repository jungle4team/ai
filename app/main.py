from fastapi import FastAPI

from app.common.config import Settings, configure_langsmith

configure_langsmith(Settings())
app = FastAPI(title="AI 서버")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
