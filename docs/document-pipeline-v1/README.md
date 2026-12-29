# 뉴스·공시 공통 데이터 계약 v1

**STEP 0 · 2026-12-30**　수집 완료 → 원문 조회 → 정규화 → 정제본 저장 → 청킹·분석 작업 등록

[샘플 4건과 장애 사례](examples.json) · [JSON Schema](schema.json) · [원공시 ZIP](dart/2026-12-28/20261228000001.zip) · [정정공시 ZIP](dart/2026-12-29/20261229000002.zip)

이 문서는 병렬 개발을 위한 **구현 기준**이다. Kafka 토픽은 기존 [infra 설정](https://github.com/jungle4team/infra/blob/main/kafka/topics.txt)을 따른다. 아래 HTTP 경로, 조회 뷰와 테이블 이름은 이번에 정한 v1 규격이다. 실제 서비스와 DB에 적용하는 작업은 각 이슈에서 진행한다.

## 1. 각 레포에서 시작할 일

| 레포와 이슈 | 받는 값 → 만드는 값 | 다른 서비스 없이 확인하는 방법 |
| --- | --- | --- |
| [infra #4](https://github.com/jungle4team/infra/issues/4) | 처리 경로 → Kafka 토픽 10개 | `kafka/topics.txt`를 2절과 대조하고 샘플 키와 이벤트로 송수신한다. |
| [stock-news-crawler #1](https://github.com/jungle4team/stock-news-crawler/issues/1) | 원문 버전 → 조회용 원문, Outbox, `collected` | `request.input`을 원문 조회 기대값으로, `key`와 `collected`를 발행 기대값으로 쓴다. |
| [ai #15](https://github.com/jungle4team/ai/issues/15) · [#16](https://github.com/jungle4team/ai/issues/16) | `request` → `response` 또는 `error` | `app/news`에서 뉴스와 공시를 분리한다. 공통 DTO는 한 곳에 정의한다. 공시 테스트는 이 폴더의 `dart/`를 읽는다. |
| [backend #47](https://github.com/jungle4team/backend/issues/47) | `collected` → 원문 조회 → HTTP → 정제본과 `normalized` | 원문 조회와 AI 호출을 같은 샘플의 `request.input`과 `response`로 대체한다. 후속 그룹 둘이 각각 한 번 처리하는지 검증한다. |

**예시를 쓰는 법**　[examples.json](examples.json)의 각 정상 사례는 한 문서의 전체 흐름이다. `key`는 Kafka 레코드의 키로 별도 전달한다. 정상 토픽의 값은 `collected` 또는 `normalized` 객체 한 건이다. HTTP 본문에는 `request` 또는 `response` 객체만 사용한다. 모든 사례는 합성 데이터다.

```sh
# 이 문서가 있는 폴더에서 실행
jq -c '.news_initial.collected' examples.json
jq -c '.news_initial.normalized' examples.json
jq '.dart_correction | {request, response}' examples.json
jq '.failure | {http_status, error, dlt}' examples.json
```

| 샘플 | 수집 이력 | 처리 경로 | 확인할 차이 |
| --- | --- | --- | --- |
| `news_live` | REALTIME | REALTIME | 신규 기사, HTML 제거 후 숫자·부정 표현과 원문 위치 보존 |
| `news_initial` | REALTIME | BACKFILL | 이미 수집한 기사. 위 기사와 본문 해시가 같아도 ID와 출처 링크는 별개 |
| `dart_original` | BACKFILL | BACKFILL | 원공시 표의 계약금액 증감은 −1,200백만원 |
| `dart_correction` | null | BACKFILL | 수집 이력 미상. 새 접수번호에서 −1,250백만원으로 정정, 원공시 연결 |
| `failure` | REALTIME | BACKFILL | `news_initial`을 처리하다 HTTP 503이 반복된 경우의 별도 시나리오 |

## 2. 라우팅과 이벤트

**`collection_mode`는 원문의 수집 이력, `processing_mode`는 이번 작업의 경로다.** 등록기가 처리 경로를 지정한다. 발행기는 `processing_mode`만 소문자로 바꿔 아래 `{mode}`에 넣는다. 문서 나이, 수집 이력, 발행 시각으로 다시 계산하지 않는다.

| 토픽 | 소비자 그룹 또는 복구 대상 | 로컬 파티션 / 보관 |
| --- | --- | --- |
| `documents.collected.{mode}` | `normalize.{mode}` | 3 / 7일 |
| `documents.normalized.{mode}` | `chunk.{mode}`, `analyze.{mode}`가 각각 전체를 소비 | 3 / 7일 |
| `dlt.normalize.{mode}` | 정규화만 복구 | 1 / 14일 |
| `dlt.chunk.{mode}` | 청킹만 복구 | 1 / 14일 |
| `dlt.analyze.{mode}` | 분석만 복구 | 1 / 14일 |

각 행에서 `realtime`과 `backfill`을 분리한다. 실시간 워커 용량을 따로 확보하고 백필에서는 알림을 보내지 않는다. 청크 생성·사건 추출 후의 임베딩 토픽은 후속 범위다.

### 수집 완료 예시

기존 실시간 기사 102번의 최초 RAG 적재다. Kafka 키는 UTF-8 문자열 `PUBLISHER:102`, 토픽은 `documents.collected.backfill`이다.

```json
{
  "schema_version": 1,
  "event_id": "00000000-0000-4000-8000-000000000014",
  "event_type": "documents.collected",
  "occurred_at": "2026-12-30T00:02:00Z",
  "raw_ref": {
    "document_type": "NEWS",
    "source": "PUBLISHER",
    "document_id": "102",
    "document_version": 1
  },
  "collection_mode": "REALTIME",
  "processing_mode": "BACKFILL"
}
```

### 필드와 식별자

UTF-8 JSON, `snake_case`를 쓴다. v1에서는 모든 키를 명시한다. 값이 없을 수 있는 필드만 JSON `null`을 허용한다. [schema.json](schema.json)은 개별 메시지 한 건을 검증하는 JSON Schema Draft 7이다. 시간은 UTC ISO 8601(`Z`), 달력 날짜는 `YYYY-MM-DD`다.

| 필드 | 형식과 규칙 |
| --- | --- |
| `schema_version` | 정수 `1`. 메시지와 HTTP 형식의 버전이다. |
| `event_id` | UUID 문자열. Outbox 등록 시 한 번 생성하며 재발행해도 유지한다. |
| `event_type`, `occurred_at` | `documents.collected` 또는 `documents.normalized`, 이벤트를 처음 등록한 시각. 재시도 시각이나 기사 발행 시각과 구분한다. |
| `raw_ref.document_type`, `raw_ref.source` | `NEWS`는 `PUBLISHER` 또는 `NAVER`, `DISCLOSURE`는 `DART`. 매체명은 별도 `publisher`다. |
| `raw_ref.document_id` | 문자열. 뉴스는 `news.news_articles.id`의 10진 표기, 공시는 `disclosure.filings.filing_id` 14자리다. 외부 URL·종목 코드와 구분한다. |
| `raw_ref.document_version` | 1부터 시작하는 정수. 출처와 문서 ID 안에서 원문이 바뀌면 증가한다. |
| `collection_mode` | `REALTIME`, `BACKFILL`, `null` 중 하나. 이력이 없는 기존 행은 그대로 둔다. |
| `processing_mode` | `REALTIME` 또는 `BACKFILL` 필수. 후속 이벤트, 재시도, 실패 복구에서도 유지한다. |

**정규화 완료**는 새 `event_id`와 새 `occurred_at`을 발급하고 `event_type`을 바꾼다. `raw_ref`와 두 모드는 복사한다. 다음 네 필드를 추가한다.

| 필드 | 값 |
| --- | --- |
| `causation_id` | 수집 완료 이벤트의 `event_id` |
| `normalized_id` | 백엔드가 저장한 정제본의 UUID. 두 후속 그룹이 이 ID로 같은 버전을 읽는다. |
| `normalizer_version` | 실제 사용한 정제 규칙 버전. 첫 구현은 `norm-1`이다. |
| `body_hash` | 정제 본문의 SHA-256 소문자 16진수 64자. 계산 규칙은 4절을 따른다. |

두 토픽의 키는 모두 `{source}:{document_id}`다. 본문, ZIP, 로컬 경로, DB 접속 정보는 Kafka에 싣지 않는다. 서로 다른 토픽 사이의 도착 순서에 기대지 않는다. 늦은 구버전이 최신 문서를 덮지 않게 한다.

## 3. 원문 버전과 ZIP 접근

**수집기**는 원문 저장소에 읽기 전용 조회 뷰 `pipeline.document_versions`를 제공한다. **백엔드**는 수집기 DB용 읽기 연결과 정제본 DB용 쓰기 연결을 구분한다. 같은 PostgreSQL 인스턴스에서도 이 책임을 유지한다.

| 뷰 컬럼 | PostgreSQL 형식 | 의미 |
| --- | --- | --- |
| `source`, `document_id`, `document_version` | text, text, integer | 복합 조회 키. 지정한 버전 한 행만 반환 |
| `document_type`, `collection_mode` | text, text nullable | 각각 `raw_ref`와 수집 이력에 대조 |
| `input` | jsonb | 4절의 뉴스 또는 공시 입력 객체. 백엔드는 이 객체를 HTTP 요청의 `input`으로 쓴다. |

- **뉴스**　본문이 처음 준비될 때 버전 1을 부여한다. 동일 입력 재수집이나 수집 시각만 달라진 경우는 유지한다. 제목·본문 등 정제 입력이 달라지면 이전 입력을 보존한 뒤 새 버전을 등록한다. 전재 기사는 본문 해시가 같아도 각각 저장한다.
- **공시**　`disclosure.filings`와 `disclosure.documents`를 `(source, filing_id)`로 연결한다. ZIP을 검증하고 저장한 뒤 `saved` 메타데이터와 Outbox를 함께 커밋한다. `missing`, `retry`, 목록만 있는 건은 제외한다. 정정공시는 새 접수번호로 시작한다. 같은 접수번호의 파일이 달라지면 기존 파일을 유지하고 새 경로에 저장한다.
- **과거 자료**　신규 저장과 Outbox의 동시 기록을 먼저 켠다. 초기 백필은 시작 시점 스냅샷에서 원문이 준비되고 등록·처리 이력이 모두 없는 버전에 Outbox만 추가한다. 기존 원문을 수정하지 않는다. 백엔드 완료 키 목록을 대조할 수 없으면 등록 전 확인을 보류한다.
- **조회 실패**　요청 버전이 없으면 최신 버전으로 대체하지 않는다. 일시적인 읽기 지연은 재시도하고 영구 불일치는 격리한다.

### 파일 경로 계약

| 위치 | 예시 |
| --- | --- |
| 수집기 DB의 `file_path` | `data/dart/2026-12-29/20261229000002.zip` |
| HTTP의 `input.archive.relative_path` | `2026-12-29/20261229000002.zip` |
| AI 프로세스의 `DART_ARCHIVE_ROOT` | 수집기의 `data/dart/`를 읽기 전용으로 연결한 경로. 샘플 테스트에서는 이 문서 옆 `dart/` |
| ZIP 안의 원문 | `20261229000002.xml` |

백엔드는 수집기 뷰에서 이미 접두어가 제거된 경로를 받는다. AI는 루트 안에서만 상대 경로를 해석하고, ZIP 바이트 수·SHA-256·CRC·접수번호 XML을 확인한다. 같은 접수번호의 새 파일은 `접수일/접수번호.sha256값.zip`도 허용한다. 절대 경로, 상위 경로 이동, 루트 밖으로 연결되는 경로는 거부한다. ZIP은 메모리에서 필요한 항목만 읽는다. 컨테이너가 다르면 AI 쪽에서도 같은 파일이 보이도록 마운트해야 한다.

## 4. 정규화 HTTP 계약

**Backend → AI**　`POST /internal/v1/documents/normalize` · `Content-Type: application/json` · 한 요청에 문서 한 버전. AI는 파싱·정제 결과를 반환한다. Kafka 모드, 재시도와 저장은 백엔드가 관리한다.

| 방향 | 필드와 규칙 |
| --- | --- |
| 공통 | `schema_version=1`, `request_id`는 수집 이벤트 ID, `raw_ref`는 해당 원문 참조, `normalizer_version`은 요청한 정제 규칙이다. 응답에서 네 값이 일치해야 한다. |
| 요청 · 뉴스 | `input`에 `title`, `publisher`, `url`, `published_at`, `content` 문자열을 보낸다. 원문 위치 계산 전 공백이나 줄바꿈을 바꾸지 않는다. |
| 요청 · 공시 | `input`에 `report_name`, `corp_name`, `corp_code`(8자리), `stock_code`(6자리 문자열 또는 null), `receipt_date`, `published_at`(미확인 시 null), `archive`를 보낸다. `archive`는 `relative_path`, 양의 정수 `size_bytes`, `sha256`으로 구성한다. |
| 성공 · HTTP 200 | 공통 필드와 `body_hash`, 순서가 있는 `blocks`(최소 1개), `company_candidates`(없으면 빈 배열), `disclosure`(뉴스는 null)를 반환한다. |
| 실패 | `schema_version`, `request_id`, `code`, `message`, `retryable`을 반환한다. 원문·내부 경로·인증 정보는 오류 메시지에 넣지 않는다. |

### 문단·표·기업 근거

- **블록**　문서 순서대로 배열에 담는다. `section_path`는 상위부터 나열한 항목명 배열이다. 모든 배열 인덱스와 셀 좌표는 0부터 시작한다. 공시의 XPath 위치 번호만 1부터 시작한다.
- **문단**　`kind=paragraph`와 `text`를 쓴다. 뉴스 `locator.start`는 원본 `content`의 시작 위치, `end`는 끝 다음 위치다. HTML 제거 전 유니코드 코드 포인트 기준이다. Java에서는 UTF-16 인덱스로 변환한 뒤 자른다. 공시는 `locator.entry`와 `xpath`로 원문 노드를 가리킨다.
- **표**　`kind=table`에 `title`, `unit`, `rows`, `columns`, `cells`, XML 위치를 남긴다. 제목이 없으면 빈 문자열, 단위를 모르면 null이다. 각 셀은 `row`, `column`, `row_span`, `column_span`, `role`, `text`를 가진다. 병합 셀은 좌상단만 기록한다. 빈 셀은 빈 문자열로 남긴다. 역할은 `COLUMN_HEADER`, `ROW_HEADER`, `VALUE`다. 표 안의 근거는 블록 위치와 행·열로 찾는다.
- **기업 후보**　`name`, `corp_code`, `stock_code`, `block_index`를 기록한다. 불명확한 코드는 null이다. 백엔드가 종목 마스터 서비스와 대조하기 전까지 후보로만 취급한다.
- **정정 근거**　공시의 `disclosure`에는 `report_name`, `is_correction`, `original_filing_id`, `evidence_block`을 넣는다. 명시적 근거가 없으면 원접수번호를 추측하지 않는다. 정정 여부와 원공시 연결 여부는 독립적이다.

**해시 계산**　광고·바이라인·저작권 안내를 제거하고 텍스트를 NFC로 통일한다. 문단·셀 내부의 연속 공백류는 공백 하나로 줄이고 양 끝을 자른다. 금액·단위·부호·날짜·부정 표현은 유지한다. 문단은 `text`를 쓴다. 표는 제목, 단위(null은 빈 문자열), 각 행을 LF로 잇는다. 행 안에서는 열을 탭으로 구분하고 병합된 나머지 칸은 빈 문자열로 둔다. 블록 사이는 LF 두 개로 이어 마지막에 구분자를 붙이지 않는다. 이 UTF-8 바이트의 SHA-256이 `body_hash`다. 동일 정제 버전의 본문 기반 연산만 재사용하며 출처, 근거 위치와 표 구조는 문서별로 유지한다.

## 5. PostgreSQL 저장과 재처리

아래는 논리 스키마다. 마이그레이션 번호는 각 레포에서 정한다. `raw_ref`의 네 필드는 DB에서 같은 이름의 개별 컬럼으로 저장한다. 두 모드는 모든 고유 키에서 제외한다.

| 소유자 · 테이블 | 주요 컬럼 | 고유성 |
| --- | --- | --- |
| 수집기 · `pipeline.outbox` | `event_id uuid PK`, 원문 키, `event_type text`, 두 모드, `payload jsonb`, `created_at timestamptz`, `published_at timestamptz null` | `(source, document_id, document_version, event_type)` |
| 백엔드 · `normalized_documents` | `normalized_id uuid PK`, 원문 키, 두 모드, `normalizer_version text`, `body_hash char(64)`, `result jsonb`(전체 200 응답), `created_at timestamptz` | `(source, document_id, document_version, normalizer_version)` |
| 백엔드 · `document_work` | 원문 키, `stage text`, `processor_version text`, `completed_at timestamptz` | `(source, document_id, document_version, stage, processor_version)` |
| 백엔드 · `document_outbox` | 수집기 Outbox와 같은 전송 필드, `normalized_id uuid FK` | `(normalized_id, event_type)` |

`source`, `document_id`, `document_type`, 두 모드는 text, `document_version`은 양의 integer다. 수집 이력과 발행 완료 시각만 null을 허용한다. `payload`는 실제 Kafka 값이다. 정규화 작업의 `processor_version`은 `normalizer_version`이다. 후속 작업은 정제 버전과 해당 처리기 버전을 함께 식별한다.

1. **수집기**　원문 버전과 수집 Outbox를 함께 커밋한다. 동시 등록 충돌 시 먼저 등록한 이벤트 ID와 처리 경로를 보존한다. 전송 성공(`acks=all`) 뒤에만 발행 완료 시각을 채운다. 응답 유실 시 같은 이벤트를 다시 전송한다.
2. **백엔드**　자동 커밋을 끈다. 완료 키가 이미 있으면 재호출을 생략한다. 원문 조회와 AI 호출은 쓰기 트랜잭션 밖에서 수행한다. 하나의 트랜잭션으로 완료 키를 선점하고 정제본과 정규화 완료 Outbox 한 행을 함께 저장한다. 경합에서 진 경우 기존 결과를 재사용한다.
3. **오프셋**　DB 커밋 뒤에만 그룹·파티션별로 연속 완료한 마지막 레코드의 다음 오프셋을 커밋한다. 백엔드 발행기도 전송 성공 후 발행 완료를 기록한다. 두 후속 그룹은 각자의 완료 키와 오프셋을 관리한다. DB 중복 방지는 외부 호출 비용까지 한 번으로 보장하지 않는다.

### 실패 처리

| 상황 | 판정과 처리 |
| --- | --- |
| HTTP 422 · `EMPTY_BODY`, `INVALID_ARCHIVE`, `UNSUPPORTED_FORMAT`, `INVALID_INPUT` | 재시도 불가. 정상 결과를 저장하지 않고 실패 토픽으로 격리한다. |
| HTTP 429 · `RATE_LIMITED`, HTTP 503 · `TEMPORARY_UNAVAILABLE`, 타임아웃 | 재시도 가능. 첫 호출 뒤 1·2·4초 대기로 최대 3회 추가 시도하는 로컬 기준을 쓴다. 서버가 안내한 더 긴 대기는 존중한다. |
| 원문·파일 접근 지연 | 일시 불가로 재시도한다. 해시 불일치나 손상은 영구 오류로 구분한다. |

실패 토픽 값은 [샘플의 `failure.dlt`](examples.json) 형식이다. `stage`, `original_topic`, `partition`, `offset`(10진 문자열), `attempts`(최초 포함), `failed_at`, `error`, `original_event`, `schema_version`을 남긴다. `error.request_id`는 실패한 입력 이벤트 ID다. 원래 이벤트 안의 두 모드와 키를 유지한다. 전송 성공 확인 전에는 원본 오프셋을 넘기지 않는다. 원인 수정 뒤 실패한 단계만 복구한다. 분석 실패를 공통 정규화 완료 토픽에 재발행하면 청킹까지 재실행될 수 있다.

## 6. 병합 전 대조표

- [ ] 네 사례 각각에서 원문 참조가 수집 이벤트 → 요청 → 응답 → 정규화 이벤트까지 같고, 두 이벤트의 모드가 일치한다.
- [ ] 초기 백필과 신규 실시간 등록이 경합해도 원문 버전별 수집 Outbox는 한 행이다. 백필은 수집 이력이 실시간이거나 null이어도 실시간 알림을 보내지 않는다.
- [ ] 같은 이벤트 10회 전달, DB 커밋 직전과 직후 강제 종료 후에도 정제본·완료 기록·정규화 Outbox가 버전별 한 건이다. 새 원문 버전은 별도로 처리한다.
- [ ] 원공시와 정정공시에서 표의 부호·단위·행·열과 원문 근거를 찾는다. 합성 ZIP을 변조하거나 파일을 누락시켜 실패 경로도 확인한다.
- [ ] 분석 그룹을 중지해도 청킹은 진행된다. 과거 작업이 쌓여도 실시간 처리 용량을 유지하며, 분석 실패만 재처리했을 때 청크 수가 늘지 않는다.

**병행 작업**　[거시지표 #2](https://github.com/jungle4team/stock-news-crawler/issues/2)는 관측 기준일·발표 시각·수집 시각·수정 이력을 구분한다. [시세 #46](https://github.com/jungle4team/backend/issues/46)은 한국 거래일·휴장·결측과 원주가·수정주가 구분을 검증한다. 두 작업은 이 문서 이벤트를 발행하지 않는다.

**변경 관리**　공통 작업 폴더의 `PIPELINE.md`와 함께 관리하는 `docs/document-pipeline-v1/`가 원본이다. 네 레포에서는 같은 경로에 둔 배포본을 사용한다. 계약 변경 시 원본에서 문서·스키마·예시를 함께 수정하고 네 배포본을 동기화한다. 본문 정제 규칙 변경은 `normalizer_version`, 실제 원문 변경은 `document_version`, 필드·타입·필수 여부 변경은 `schema_version`으로 구분한다. 호환되지 않는 변경은 소비자에 새 형식 지원을 먼저 배포하고 발행기를 전환한다.
