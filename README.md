# ai

Python, FastAPI, LangGraph, LangSmith

## Docker로 개발하기

```bash
docker compose up -d --build --wait
docker compose exec ai pytest
docker compose exec ai ruff check .
docker compose exec ai ruff format --check .
docker compose logs -f ai
docker compose down
```

[API 문서](http://localhost:8000/docs) · [상태 확인](http://localhost:8000/health)

- Python 3.13과 가상환경(`/opt/venv`)은 컨테이너 안에 있다. 로컬에서 `app/`의 Python 파일을 저장하면 서버가 다시 로드된다. `tests/` 변경도 바로 반영된다.
- 기본값으로 실행할 때는 `.env`가 필요 없다. 설정을 바꾸려면 `.env.example`을 `.env`로 복사해 수정하고 `docker compose up -d --wait`를 실행한다. 포트는 `AI_PORT`로 바꿀 수 있다.
- Docker와 CI는 `uv.lock`을 사용한다. 의존성 변경 후에는 이미지를 다시 빌드하고, 개발 도구가 포함된 pip용 `requirements.txt`를 다음 명령으로 갱신한다.

```bash
docker compose up -d --build --wait
docker compose exec -T ai uv export --locked --no-hashes --no-annotate > requirements.txt
```

## 로컬 uv로 개발하기

```bash
# uv 설치: https://docs.astral.sh/uv/
cp .env.example .env
uv sync
uv run uvicorn app.main:app --reload --port 8000   # http://localhost:8000/docs
```

올리기 전에: `uv run ruff check . && uv run ruff format --check . && uv run pytest`

| 폴더 (`app/`) | 담당 | 내용 |
| --- | --- | --- |
| `orchestrator` | 민서 | 화면·대화 문맥 해석, 되묻기, 복합 요청 순서와 실패 처리 |
| `news` | 민서 | 브리핑에 쓸 뉴스·공시 모으기, 정리, 요약 |
| `agents/trade` | 민희 | 수량·금액·비율 해석과 주문서 초안 |
| `agents/market` | 민희 | 시세 조회 |
| `agents/chart` | 민희 | 말로 차트 바꾸기 |
| `agents/analysis` | 민희 | 종목 분석 |
| `agents/portfolio` | 동연 | 내 계좌 분석 |
| `agents/ui` | 명준 | 허용된 화면 요소 선택, 탭 배치 제안 |
| `common` | 공통 | 주고받는 형식, 설정 |

## 규칙

- 에이전트끼리 직접 부르지 않는다. 순서는 `orchestrator`가 정한다.
- 주문을 제출하는 도구는 만들지 않는다. 주문서 초안까지만 만든다.
- LangSmith를 켜면 질문과 답변이 외부 서버로 나간다. 계좌 정보가 들어간 요청에는 켜지 않는다.

## 협업 기준

- [팀 기능명세서](https://app.notion.com/p/43fc061d38508015b7fbed7085b4188b)에서 사용자 흐름과 기능 범위를 관리한다. 로그인 방식이나 온보딩 순서가 바뀌면 이 페이지를 갱신한다.
- 레포에는 모듈별 책임과 공통 규격을 남긴다. 요청·응답 변경은 구현과 Swagger에 함께 반영하고 PR에서 영향을 받는 호출 측을 명시한다.

FastAPI의 내부 계약은 로컬 [FastAPI 문서](http://localhost:8000/docs)에서 확인한다. Spring이 브라우저로 반환할 때만 공통 성공 본문 `{"data": ...}`을 적용한다. AI 응답에서 중복으로 감싸지 않는다. 요청 ID로 실패를 추적하며 인증 정보와 계좌 원문은 모델·로그에 보내지 않는다.
