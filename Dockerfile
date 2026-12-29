FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

RUN pip install --no-cache-dir uv==0.14.0 && useradd --create-home developer

WORKDIR /workspace
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-cache && chown developer:developer /workspace

COPY app ./app
COPY tests ./tests
COPY docs/document-pipeline-v1 ./docs/document-pipeline-v1
USER developer

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
