# ai

Python, FastAPI, LangGraph, LangSmith

## 1차 시연 · 테스트 주문서와 종목 코드 조회

```bash
docker compose up -d --build --wait
docker compose exec ai python -m tests.demo_orders
```

API 키 없이 고정된 모델 응답 3건으로 실제 그래프와 도구를 실행한다. 터미널에 초안을 표시하면 테스트용 화면 확인(ACK)을 반환한다. 실제 음성·Spring·브라우저 연결과 주문 제출은 포함하지 않는다.

| 입력 | 기대 결과 |
| --- | --- |
| 삼전 10주 시장가로 사줘 | 삼성전자 매수 초안에 10주와 시장가 표시 |
| 삼전 시장가로 팔아줘 | 수량을 빈칸으로 두고 몇 주인지 질문 |
| 하닉 종목 코드 알려줘 | SK하이닉스 종목 코드 000660 안내 |

실제 모델로 입력을 해석하려면 로컬 `.env`에 `OPENAI_API_KEY`와 `OPENAI_MODEL`(기본 `gpt-5-mini`)을 설정한다. 다음 명령은 입력 문장을 OpenAI에 전송하므로 가상 예시만 사용한다.

```bash
docker compose up -d --wait
docker compose exec ai python -m tests.demo_orders --live "삼전 10주 시장가로 사줘"
```

### 실행 흐름

```text
START → agent ─┬─ 도구 1개 선택 → execute_tool ─┐
               └─ 미선택 또는 오류 ────────────┴→ build_response → END
```

- `app/orchestrator/service.py`의 `await orchestrate(request, apply_form=...)`가 기존 `AgentResponse` 형식으로 응답한다. 이 경로는 LangSmith 추적을 끈다.
- Agent는 요청당 모델을 한 번 호출한다. [DEMO_TOOLS](app/tools/__init__.py)에 등록한 도구의 명세만 제공하며, 미등록 도구·복수 호출·잘못된 인자를 거부한다.
- `create_order_draft`는 확인한 값으로만 초안을 만든다. `lookup_symbol`은 시연 목록에서 삼성전자와 SK하이닉스의 코드만 조회한다.
- `apply_form(request_id, draft)`는 초안을 표시하고 `{"request_id": "...", "applied": true}`를 반환하는 비동기 함수다. 필수 값이 빠지면 되묻고, 완성된 초안도 같은 요청의 적용 확인이 있어야 성공으로 안내한다.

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
| `tools` | 민서 | 시연용 종목 코드 조회와 주문서 초안 생성 |
| `news` | 민서 | 브리핑에 쓸 뉴스·공시 모으기, 정리, 요약 |
| `agents/trade` | 민서 | 수량·금액·비율 해석과 주문서 초안 |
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
