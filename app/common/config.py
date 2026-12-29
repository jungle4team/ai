import os

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    backend_base_url: str = "http://127.0.0.1:8080"
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-5.4-mini"

    langsmith_tracing: bool = False
    langsmith_api_key: str = ""
    langsmith_project: str = "stock-agent-dev"


def configure_langsmith(settings: Settings) -> None:
    """LangSmith는 환경 변수만 읽으므로 .env 값을 옮겨 준다. 키가 없으면 끈다"""
    enabled = settings.langsmith_tracing and bool(settings.langsmith_api_key)
    os.environ["LANGSMITH_TRACING"] = "true" if enabled else "false"
    if enabled:
        os.environ["LANGSMITH_API_KEY"] = settings.langsmith_api_key
        os.environ["LANGSMITH_PROJECT"] = settings.langsmith_project
