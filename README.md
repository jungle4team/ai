# ai

Python, FastAPI, LangGraph, LangSmith

[Kafka 워커 실행·복구와 통합 검증](docs/document-worker.md)에서 별도 프로세스 설정과 백필 CSV 내보내기를 안내한다.

## 텍스트와 음성의 공통 에이전트 인터페이스

텍스트 API와 음성 모듈 모두 [AgentRequest](app/common/schemas.py)를 [orchestrate()](app/orchestrator/service.py)에 전달하고 `AgentResponse`를 받는다. 입력 경로에 따라 그래프나 도구를 다르게 선택하지 않는다.

### 텍스트 요청

FastAPI의 `POST /agent/requests`에 JSON을 보낸다. 응답 본문은 `AgentResponse` 그대로다. 이 예시는 모델 설정 시 입력 문장을 외부 모델에 전달하므로 가상 데이터를 사용한다.

```bash
curl -X POST http://localhost:8000/agent/requests \
  -H 'Content-Type: application/json' \
  -d '{"request_id":"req_001","conversation_id":"conv_001","input_type":"text","text":"삼전 10주 시장가로 사줘"}'
```

### 음성 모듈에서 호출

같은 FastAPI 프로세스 안에서 전사와 위임 이벤트를 조합한 최종 요청문을 전달한다.

```python
from app.common.schemas import AgentRequest
from app.orchestrator.service import orchestrate

request = AgentRequest(
    request_id="req_002",
    conversation_id="conv_001",
    input_type="voice",
    text="삼성전자 10주를 주당 7만 원에 지정가로 매수해 줘",
)
response = await orchestrate(request)
```

`request_id`는 요청마다 구분하고 같은 대화에서는 `conversation_id`를 유지한다. 현재는 요청 한 건씩 처리하며 이전 발화의 주문 조건을 자동으로 합치지 않는다. 두 ID는 각각 1~80자, `text`는 1~500자다. `input_type`은 `text`(기본값) 또는 `voice`다. 모델에는 사용자 입력 중 `text`만 보낸다.

### 공통 응답 예시

```json
{
  "request_id": "req_001",
  "status": "success",
  "answer": "삼성전자 10주 시장가 매수 조건을 확인해 주세요.",
  "action": {
    "type": "open_order_review",
    "params": {
      "symbol": "005930",
      "side": "BUY",
      "quantity": 10,
      "order_type": "MARKET",
      "limit_price": null
    }
  }
}
```

주문 조건은 기존 최상위 `order_intent`에서 `action.params`로 옮겼다. 텍스트와 음성 모두 `answer`로 사용자에게 안내하고, `action`이 있으면 화면을 담당하는 클라이언트로 전달한다.

| 상태 | 응답 처리 |
| --- | --- |
| `success` | `action.type`이 `open_order_review`이면 `params`로 기존 주문 검토 흐름을 시작한다. 조회 답변은 `action`이 `null`이다. |
| `needs_clarification` | 누락된 조건이나 지원하는 요청에 대해 `answer`의 질문만 안내한다. `action`은 `null`이다. |
| `error` | 모델 설정, 도구 호출 또는 검증에 문제가 있다. `action`은 `null`이다. |
| `cancelled` | 취소 처리를 위해 예약한 상태다. `action`은 `null`이다. |

HTTP 요청 형식이 잘못되면 모델 호출 전에 422로 거부한다. API 키가 없을 때는 `status="error"`를 반환한다. 주문 검토의 `success`는 추출값이 종목·필수 항목·형식 검사를 통과했다는 뜻이다. 사용자가 의도한 주문과 일치하는지는 검토 화면에서 직접 확인한다. 화면 표시, Spring 초안 저장, 최종 주문과 체결은 기존 주문 흐름에서 별도로 확인한다.

### 클라이언트 도구와 서버 도구

두 종류 모두 `@tool(args_schema=...)`로 정의하고 [도구 등록 목록](app/tools/__init__.py)에서 역할을 정한다. 모델은 도구 이름과 인자만 선택한다. 요청 본문이나 모델 인자로 `target`을 지정할 수 없다.

| 등록 위치 | 도구 | AI 서버 처리 | 클라이언트 처리 |
| --- | --- | --- | --- |
| `CLIENT_TOOLS` | [open_order_review](app/tools/client/trade.py) | 종목 별칭을 코드로 바꾸고 주문 조건을 검증해 `action` 생성 | 기존 주문 검토 화면에서 수정과 최종 확인 진행 |
| `CLIENT_TOOLS` | [update_chart](app/tools/client/chart.py) | 종목명·봉 주기·지표·이동평균선 검증 | 종목 매칭 후 현재 차트에 반영 |
| `SERVER_TOOLS` | [lookup_symbol](app/tools/server/market.py) | 시연용 목록에서 삼성전자 또는 SK하이닉스 종목 코드를 조회해 `answer` 생성 | 답변 안내 |

예를 들어 “하닉 종목 코드 알려줘”는 아래 응답으로 끝난다.

```json
{
  "request_id": "req_003",
  "status": "success",
  "answer": "SK하이닉스의 종목 코드는 000660입니다.",
  "action": null
}
```

## 1차 시연 · 테스트 주문서와 종목 코드 조회

```bash
docker compose up -d --build --wait
docker compose exec ai python -m tests.demo_orders
```

API 키 없이 고정된 모델 응답 3건으로 실제 그래프와 도구를 실행한다. 응답을 받은 뒤 별도로 터미널에 주문 조건을 표시하고 화면 반영 확인(ACK)을 모의한다. 실제 음성·Spring·브라우저 연결과 주문 제출은 포함하지 않는다.

| 입력 | 기대 결과 |
| --- | --- |
| 삼전 10주 시장가로 사줘 | 삼성전자 매수 초안에 10주와 시장가 표시 |
| 삼전 시장가로 팔아줘 | “몇 주인가요?”라고 질문하고 화면 동작은 반환하지 않음 |
| 하닉 종목 코드 알려줘 | SK하이닉스 종목 코드 000660 안내 |

텍스트와 음성 전사를 해석하는 오케스트레이터는 OpenAI Responses API와 `gpt-5.4-mini`를 기본으로 사용한다.
로컬 `.env`에 Responses API 호출 권한이 있는 `OPENAI_API_KEY`를 설정한다.
기존 `OPENAI_MODEL` 값은 기본값보다 우선하므로 이전 모델이 지정돼 있다면 해당 줄을 지우거나 `gpt-5.4-mini`로 바꾼 뒤 서버를 재시작한다.
이 설정은 음성을 전사하는 GPT-Live 세션에는 적용되지 않는다.
다음 명령은 입력 문장을 OpenAI에 전송하므로 가상 예시만 사용한다.

```bash
docker compose up -d --wait
docker compose exec ai python -m tests.demo_orders --live "삼전 10주 시장가로 사줘"
```

기존 주문 정정, 발화 중 수정, 수량·주당 가격의 단위와 유효성을 실제 모델로 확인하려면 아래 명령을 실행한다.
가상 문장 12건으로 모델이 선택한 도구와 인자, 최종 응답을 검사한다. OpenAI 비용이 발생하며 기본 테스트에서는 건너뛴다.

```bash
RUN_LIVE_ORDER_TESTS=1 uv run pytest -q tests/test_order_prompt_live.py
```

### 실행 흐름

```text
START → agent
          ├─ 도구 선택 → execute_tool → build_response → END
          └─ 미선택 또는 오류 ──────────→ build_response → END
```

- `await orchestrate(request)`가 두 입력 경로의 공통 진입점이다. 이 경로는 LangSmith 추적을 끈다.
- Agent는 요청당 모델을 한 번 호출한다. [그래프](app/orchestrator/graph.py) 구성 시 도구 이름의 중복을 검사하고, 실행 시 미등록 도구·복수 호출·잘못된 인자를 거부한다.
- [execute_tool](app/orchestrator/executor.py)은 등록된 도구를 `await tool.ainvoke(args)`로 호출한다. 클라이언트 도구는 화면 동작과 안내 문구를 담은 `ClientToolResult`를 반환한다. 실제 화면 동작은 프론트가 수행한다. 서버 도구는 조회 결과를 문자열로 반환한다.
- 화면과 연결된 호출자는 응답을 받은 뒤 선택적으로 [apply_order_form(response, apply_form)](app/common/order_form.py)을 실행할 수 있다. 같은 요청의 ACK만 확인하며 이 결과는 에이전트 응답을 바꾸지 않는다.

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
| `tools` | 민서 | 클라이언트의 주문 검토 동작 준비와 서버의 종목 코드 조회 |
| `news` | 민서 | 브리핑에 쓸 뉴스·공시 모으기, 정리, 요약 |
| `agents/trade` | 민서 | 주문 조건 검증과 누락 항목 확인 |
| `agents/market` | 민희 | 시세 조회 |
| `agents/chart` | 민희 | 말로 차트 바꾸기 |
| `agents/analysis` | 민희 | 종목 분석 |
| `agents/portfolio` | 동연 | 내 계좌 분석 |
| `agents/ui` | 명준 | 허용된 화면 요소 선택, 탭 배치 제안 |
| `common` | 공통 | 주고받는 형식, 설정 |

## 규칙

- 에이전트끼리 직접 부르지 않는다. 순서는 `orchestrator`가 정한다.
- AI는 주문 검토에 필요한 조건만 전달한다. 최종 주문은 사용자가 기존 화면에서 확인하고 제출한다.
- LangSmith를 켜면 질문과 답변이 외부 서버로 나간다. 계좌 정보가 들어간 요청에는 켜지 않는다.

## 협업 기준

- [팀 기능명세서](https://app.notion.com/p/43fc061d38508015b7fbed7085b4188b)에서 사용자 흐름과 기능 범위를 관리한다. 로그인 방식이나 온보딩 순서가 바뀌면 이 페이지를 갱신한다.
- 레포에는 모듈별 책임과 공통 규격을 남긴다. 요청·응답 변경은 구현과 Swagger에 함께 반영하고 PR에서 영향을 받는 호출 측을 명시한다.

FastAPI의 내부 계약은 로컬 [FastAPI 문서](http://localhost:8000/docs)에서 확인한다. Spring이 브라우저로 반환할 때만 공통 성공 본문 `{"data": ...}`을 적용한다. AI 응답에서 중복으로 감싸지 않는다. 요청 ID로 실패를 추적하며 인증 정보와 계좌 원문은 모델·로그에 보내지 않는다.

### GPT-Live 음성 차트와 지정가 주문 검토

[AI #18](https://github.com/jungle4team/ai/issues/18)과 [프론트 #62](https://github.com/jungle4team/frontend/issues/62)는 같은 연결 규격을 사용한다.
기존 전사 중계 전용 프론트는 연결 ID를 보내지 않으므로 두 브랜치를 함께 검증한 뒤 전환한다.

로컬 시연은 AI 저장소의 `.env`에서 `OPENAI_API_KEY`, `MAX_SESSION_SECONDS`(기본 120, 범위 15~120)를 설정하고
`docker compose up --build`와 프론트의 `npm run dev`로 실행한다. Vite가 같은 호스트의 HTTP와 WebSocket을 중계한다.
연결 매핑은 프로세스 메모리에만 있으므로 FastAPI 워커를 한 개 사용하고 외부에 포트를 공개하지 않는다.
실제 연결은 GPT-Live와 오케스트레이터 모델 비용이 발생할 수 있다.

| 연결 | 담당 동작 |
| --- | --- |
| 브라우저 ↔ GPT-Live WebRTC | 마이크 입력과 음성 재생. 브라우저가 DataChannel에서 받은 입력 전사를 임시 자막으로 직접 표시 |
| AI 서버 ↔ [GPT-Live Sideband](https://developers.openai.com/api/docs/guides/voice-server-controls?api=live) | 같은 세션의 입력 전사와 client 위임 수신, 결과 음성 안내, 세션 종료 |
| 브라우저 ↔ AI 서버 WebSocket | 연결 준비, 화면 명령, 취소, 화면 결과, 종료 통지 |

서버는 Sideband에 복제되는 입출력 오디오를 전사 검증 전에 버리고 저장하거나 기록하지 않는다.
GPT-Live 답변 전사는 수집하지 않는다. 위임과 전사를 브라우저에서 중계해도 업무 입력으로 사용하지 않는다.
연결별 `Turns`가 중복 이벤트와 위임을 걸러내고 발화를 조합한다. 확정된 업무 요청만 같은 프로세스에서
`input_type="voice"`로 `orchestrate()`에 전달한다. 한 세션의 `conversation_id`는 유지하고 요청마다 새 `request_id`를 발급한다.

#### 연결과 종료

1. `GET /__jay/voice`로 설정과 제한 시간을 확인한다. GET과 POST 모두 `X-Jay-Voice: 1`을 사용한다.
2. `WS /__jay/voice/events`를 열면 서버가 `{"type":"connection_ready","connection_id":"c1"}`을 보낸다.
3. 같은 호스트에서 `POST /__jay/voice`에 `X-Jay-Voice-Connection-Id: c1`과 `Content-Type: application/sdp`를 넣고 SDP offer를 본문으로 보낸다.
   ID는 45초 이내 한 번만 사용한다. 헤더 누락은 422, 만료·재사용은 409다. 실패하면 새 연결로 시작한다.
4. 응답의 `sdp`와 `limit`을 사용해 WebRTC를 연결한다. OpenAI 세션 ID와 키는 서버에서만 관리한다.
   브라우저는 제어 소켓의 `sideband_ready`와 DataChannel의 `session.started`를 순서에 관계없이 모두 확인한 뒤 마이크 입력을 활성화한다.
5. 종료 시 마이크를 끄고 브라우저가 `{"type":"session_stop"}`을 보낸다. 서버는 진행 중인 작업을 취소하고
   Sideband로 `session.close`를 보낸 뒤 `session.closed`를 최대 2초 기다린다. 브라우저는 `session_closed` 수신 또는 연결 단절 시 대기 요청과 WebRTC를 정리한다.
   연결 오류나 제한 시간 만료 시 자동으로 재연결하지 않는다.

#### 요청과 화면 처리

아래는 지정가 매수 검토 예시다. 첫 두 줄은 서버가 보내고 마지막 줄은 화면을 열고 나서 브라우저가 보낸다.

```jsonl
{"type":"request_started","request_id":"r1"}
{"type":"command","request_id":"r1","text":"삼성전자 10주를 주당 7만 원에 지정가로 매수해 줘","status":"success","answer":"삼성전자 10주 주당 70,000원 지정가 매수 조건을 확인해 주세요.","action":{"type":"open_order_review","params":{"symbol":"005930","side":"BUY","quantity":10,"order_type":"LIMIT","limit_price":70000}}}
{"type":"action_result","request_id":"r1","status":"applied","message":"삼성전자 10주 주당 70,000원 지정가 매수 조건을 확인해 주세요."}
```

- 프론트는 `request_started`로 최신 ID를 등록한다. 해당 ID의 첫 `command`만 소비하고 `status=success`이며 지원하는 `action`일 때만 실행한다.
  동작이 끝나기 전까지 취소할 수 있어야 한다. `action: null`이면 `answer`만 표시한다. 서버가 바로 음성 안내를 요청하므로 회신하지 않는다.
- 화면을 처리한 뒤 `applied`(반영) 또는 `failed`(실패)와 함께 사용자에게 읽어 줄 한 줄 문구(1~300자)를 보낸다.
  계좌 정보와 오류 원문은 포함하지 않는다. 건너뛰면 `skipped`와 `message: null`을 보낸다.
  서버는 대기 중인 ID의 첫 유효 결과만 받아 `session.commentary.append`를 보낸다. 건너뛴 요청은 안내하거나 직전 안내를 갱신하지 않는다.
- 대기 중인 요청과 ID가 같은 `action_result`의 형식이 잘못되면 서버는 요청 ID와 오류 필드 이름만 경고로 기록한다.
  입력값과 예외 원문은 기록하지 않으며, 기존 제한 시간 안에 다시 온 유효한 결과를 받는다.
- 오케스트레이터 실행 중에는 짧은 맞장구를 제외한 새 발화로 이전 요청을 취소한다.
  화면 결과 대기 중에는 “잠깐”, “아니”, “말고” 같은 중단·정정은 즉시, 새 업무 명령은 발화가 확정될 때 `request_cancelled`를 보낸다.
  “빨리”, “됐어?”처럼 명령으로 확정되지 않은 발화나 다시 듣기는 화면 요청을 유지한다.
  프론트는 해당 ID의 진행 중인 초안을 중단하고 표시 직전에 최신 ID를 확인한다. 이미 열린 확인 창은 사용자가 직접 닫는다.
- `command` 전송 후 주문 검토(`open_order_review`)는 최대 20초, 차트 변경(`update_chart`)은 최대 5초 기다린다.
  시간 안에 결과가 오지 않으면 요청을 만료시키고 화면을 확인하도록 안내한다. 세션 제한 시간은 그대로 적용한다.
  취소·만료 후의 회신은 무시한다. 화면 동작을 자동 재시도하지 않는다.
- “다시 알려 줘”는 서버가 직전 안내만 반복한다. 추가 오케스트레이터 호출이나 화면 명령이 없다.
  “하이닉스 주봉 다시 알려 줘”는 새 차트 요청이다. 발화 확정 전에 “다시 듣기”를 덧붙이면 앞선 명령은 실행하지 않는다.

서로 다른 요청의 실패·건너뜀 회신과 서버의 취소 통지 예시다.

```jsonl
{"type":"action_result","request_id":"r2","status":"failed","message":"주문 확인 창을 닫은 뒤 다시 말씀해 주세요."}
{"type":"action_result","request_id":"r3","status":"skipped","message":null}
{"type":"request_cancelled","request_id":"r4"}
```

#### 모의 테스트와 연동 검증

`uv run pytest -q tests/test_speech.py`는 세션 생성 HTTP, Sideband, 모델을 대역으로 바꾸고 FastAPI의 실제 제어 WebSocket 경로를 검사한다.
API 키, 마이크, 주문 서버가 필요 없다. 양쪽 브랜치 연동 검증은 별도다. 구현 커밋을 맞춘 뒤 자막 중복, 차트 반영, 지정가 매수·매도 검토,
초안 생성 중 “잠깐”, 늦은 결과 무시, 다시 듣기와 종료를 확인한다. 시연에서는 주문을 제출하지 않는다.

`open_order_review`는 한 문장에서 추출한 지정가 조건의 검토 요청이다. 여러 발화의 조건을 합치지 않는다.
시장가, 기존 주문 변경·취소, 음성 제출은 지원하지 않는다. AI의 `request_id`는 주문 또는 초안의 ID로 사용하지 않는다.

**주문 검토 화면 연동 제안 · [프론트 #52](https://github.com/jungle4team/frontend/issues/52)**

- 같은 `command`의 `text`와 `action.params`를 나란히 표시한다. `text`는 차트 용어 등 일부 표기를 정리한 최종 전사 문장이다.
  예를 들어 “삼전 말고 하이닉스”에서 잘못 추출한 삼성전자도 형식 검사를 통과할 수 있다.
- 사용자가 종목명·코드, 매수·매도, 수량, 주당 지정가와 예상 금액을 직접 대조하고 수정하거나 취소할 수 있게 한다.
  기존에 작성 중인 주문을 덮어쓰지 않고 실제로 검토 창이 열린 뒤에만 그 결과를 안내한다.
- 가상·실전 모드와 계좌를 표시한다. 조건이나 계좌가 바뀌면 초안을 다시 검토한다.
  음성 동의·다시 듣기·취소로는 제출하지 않고 사용자가 최종 조건을 확인해 제출 버튼을 누른 경우에만 한 번 제출한다.

차트 예시도 같은 등록 절차를 따른다.

```jsonl
{"type":"request_started","request_id":"r5"}
{"type":"command","request_id":"r5","status":"success","answer":"차트 변경 요청을 준비했어요.","text":"하닉 주봉 켜고 RSI 보여 줘","action":{"type":"update_chart","params":{"stock_name":"하닉","frame":"week","enable":["RSI"],"disable":[],"clear_all":false,"ma_mode":null,"periods":[]}}}
{"type":"action_result","request_id":"r5","status":"applied","message":"SK하이닉스 주봉과 RSI를 표시했어요."}
```

stock_name과 frame이 null이면 기존 값을 유지한다. clear_all을 먼저 적용하고 지표를 켜거나 끈다.
이동평균 기간은 2~400일, 최대 5개이며 ma_mode로 add, remove, replace를 지원한다.

## 뉴스·OpenDART 공시 정규화

[공통 계약 4절](docs/document-pipeline-v1/README.md)에 따라 문서 한 버전을 정제한다.
[AI 워커](https://github.com/jungle4team/ai/issues/26)는 정제 함수를 직접 호출하고 Kafka 소비,
`GET /api/stocks`를 통한 후보 대조, 저장과 재시도를 담당한다. 정제 함수는 외부 모델을 호출하지 않는다.

### 공통 검증

[DTO](app/news/schemas.py)는 원본 `content`의 공백을 보존한다. 정제 후에는 [공통 규칙](app/news/common.py)으로
문단과 표를 직렬화해 본문 해시를 계산한다. 같은 해시를 가진 문서도 출처와 근거 위치는 개별적으로 관리한다.
현재 규칙은 `norm-1`이고 응답에는 요청의 `schema_version`, `request_id`, `raw_ref`, `normalizer_version`을 유지한다.

[호환용 라우터](app/news/router.py)는 `POST /internal/v1/documents/normalize`에 요청 JSON 한 건을 받는다.
잘못된 입력과 영구 오류는 422, 일시 장애는 503이다. 요청 ID가 없거나 UUID 형식이 잘못된 경우에만
오류용 UUID를 발급한다. 직접 호출 시 입력 검증 오류는 `INVALID_INPUT`으로 분류하고,
`NormalizationError.code` 중 `TEMPORARY_UNAVAILABLE`만 재시도한다.

저장소 루트에서 다음과 같이 서버를 시작한다. 공시를 처리할 때는 수집기 ZIP 폴더를 읽기 전용으로
마운트한다. 아래 명령은 합성 샘플을 사용한다. 뉴스만 처리할 때는 `DART_ARCHIVE_ROOT`를 생략할 수 있다.

```bash
uv sync --locked
DART_ARCHIVE_ROOT="$PWD/docs/document-pipeline-v1/dart" \
  uv run uvicorn app.main:app --host 127.0.0.1 --port 18080
```

다른 터미널에서 다음 함수를 정의한다. 각 문서 유형의 예시 키를 넘기면 HTTP 전체 응답을
[예시의 기대값](docs/document-pipeline-v1/examples.json)과 비교한다.

```bash
check_document() {
  local samples=docs/document-pipeline-v1/examples.json
  jq -c --arg k "$1" '.[$k].request' "$samples" |
    curl -fsS -H 'Content-Type: application/json' --data-binary @- \
      http://127.0.0.1:18080/internal/v1/documents/normalize |
    jq -e --arg k "$1" --slurpfile cases "$samples" '. == $cases[0][$k].response'
}
```

### 뉴스

[normalize_news](app/news/article.py)는 수집기가 저장한 본문에서 문단별 코드 포인트 위치를 먼저 추적한다.
`content[start:end]`에 인라인 태그와 엔티티가 포함될 수 있다. Java에서는 `offsetByCodePoints`로 변환한다.
기업명 접미사를 사용하는 규칙은 누락과 오탐이 가능하다. 기업 후보의 종목은 확정하지 않는다.

원문을 미리 치환하지 않고 여는 태그의 이름과 속성 구문, 닫는 꺾쇠를 확인한다.
`<Head First Java>` 같은 작품명과 `PER<PBR` 같은 비교식은 뒤 문단까지 보존한다.
`Copyright Act`나 ‘무단 전재 금지 조항’처럼 본문에 쓰인 표현은 저작권 안내로 자르지 않는다.
본문 중간에 별도 ‘관련기사’ 제목과 날짜가 붙은 링크 목록이 있으면 목록 다음
문단부터 다시 읽는다.

기자 서명과 저작권 안내를 정리한 뒤 매체명과 문구가 일치하는 말미의 제보·구독·반응 안내를 제외한다.
스포츠서울 추천 버튼 직전과 연합뉴스TV 사진 설명의 날짜 뒤에 붙은 기자 이메일을 지울 때는
원문 범위의 끝도 조정한다. 남긴 문단 순서로 기업 후보와 본문 해시를 계산한다.
수집 시 누락된 문단이나 다른 기사 목록의 혼입은 수집기에서 처리한다.

한글이 없는 본문에서 매체명의 UTF-8 바이트를 잘못 해석한 흔적이 확인되면 `UNSUPPORTED_FORMAT`으로
반환한다. 수집기에서 인코딩을 확인하고 원문을 복구한 뒤 다시 처리한다.

```bash
uv run python - <<'PY'
import json
from pathlib import Path
from app.news.article import normalize_news
from app.news.schemas import NewsRequest

cases = json.loads(Path("docs/document-pipeline-v1/examples.json").read_text(encoding="utf-8"))
for key in ("news_live", "news_initial"):
    case = cases[key]
    result = normalize_news(NewsRequest.model_validate(case["request"]))
    assert result.model_dump(mode="json") == case["response"], key
    print(key, "OK")
PY
check_document news_live
check_document news_initial
uv run pytest -q tests/test_news_normalization.py
```

### OpenDART 공시

[normalize_dart](app/news/disclosure.py)는 [ZIP 검증](app/news/archive.py) 후 DOCUMENT/BODY 아래 P와 TABLE을 순서대로 읽는다.
접수일·접수번호와 맞는 경로만 열고 심볼릭 링크와 DTD를 거부한다. ZIP 크기와 SHA-256, 대상 XML의 CRC를 검사한다.
대상 XML은 STORED(무압축)와 DEFLATE만 지원하며 실제 해제 크기가 선언값과 일치해야 한다.
루트 미설정·루트 열기 실패·파일 접근 지연은 503, 손상·미지원 형식·빈 본문은 422다. ZIP과 XML은 각각 최대 64 MiB, 표는
최대 100만 칸, 본문 탐색 깊이는 100단계로 제한한다. 표 위 단위와 제목을 복원하고 기업명이 등장하는 첫 블록을
후보 근거로 사용한다. 정정 대상이 모호하면 원접수번호와 근거 인덱스는 null이다.

```bash
DART_ARCHIVE_ROOT="$PWD/docs/document-pipeline-v1/dart" uv run python - <<'PY'
import json
from pathlib import Path
from app.news.disclosure import normalize_dart
from app.news.schemas import DartRequest

cases = json.loads(Path("docs/document-pipeline-v1/examples.json").read_text(encoding="utf-8"))
for key in ("dart_original", "dart_correction"):
    case = cases[key]
    result = normalize_dart(DartRequest.model_validate(case["request"]))
    assert result.model_dump(mode="json") == case["response"], key
    print(key, "OK")
PY
check_document dart_original
check_document dart_correction
uv run pytest -q tests/test_dart_normalization.py
```

### 자동 테스트

```bash
uv run pytest -q tests/test_document_contract.py
uv run ruff check . && uv run ruff format --check . && uv run pytest -q
```
