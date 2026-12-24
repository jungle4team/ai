# ai

Python, FastAPI, LangGraph, LangSmith

```bash
# uv 설치: https://docs.astral.sh/uv/
cp .env.example .env
uv sync
uv run uvicorn app.main:app --reload --port 8000   # http://localhost:8000/docs
```

올리기 전에: `uv run ruff check . && uv run ruff format --check . && uv run pytest`

| 폴더 (`app/`) | 담당 | 내용 |
| --- | --- | --- |
| `orchestrator` | 민서 | 요청 분류, 되묻기, 순서대로 실행 |
| `news` | 민서 | 브리핑에 쓸 뉴스·공시 모으기, 정리, 요약 |
| `agents/trade` | 민희 | 주문서 초안 |
| `agents/market` | 민희 | 시세 조회 |
| `agents/chart` | 민희 | 말로 차트 바꾸기 |
| `agents/analysis` | 민희 | 종목 분석 |
| `agents/portfolio` | 동연 | 내 계좌 분석 |
| `agents/ui` | 명준 | 화면 배치, 탭 만들기 |
| `common` | 공통 | 주고받는 형식, 설정 |

## 규칙

- 에이전트끼리 직접 부르지 않는다. 순서는 `orchestrator`가 정한다.
- 주문을 제출하는 도구는 만들지 않는다. 주문서 초안까지만 만든다.
- LangSmith를 켜면 질문과 답변이 외부 서버로 나간다. 계좌 정보가 들어간 요청에는 켜지 않는다.
