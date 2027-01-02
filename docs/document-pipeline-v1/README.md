# 뉴스·공시 공통 데이터 계약 v1

**STEP 0 · 2026-12-30**　수집 완료 → 원문 조회 → 정규화 → 종목 대조 → 정제본 저장 → 청킹·분석 작업 등록

[샘플 4건과 장애 사례](examples.json) · [종목 대조 예시 14건](stock-lookup.examples.json) · [JSON Schema](schema.json) · [원공시 ZIP](dart/2026-12-28/20261228000001.zip) · [정정공시 ZIP](dart/2026-12-29/20261229000002.zip)

이 문서는 병렬 개발을 위한 **구현 기준**이다. Kafka 토픽은 기존 [infra 설정](https://github.com/jungle4team/infra/blob/main/kafka/topics.txt)을 따른다. 세션 B의 정제 함수와 세션 C의 Kafka 워커는 `ai` 레포에서 개발한다. C는 FastAPI와 독립된 Python 프로세스다. 백엔드는 기존 종목 검색 API를 제공한다. Kafka 이벤트와 정규화 입출력은 v1을 유지한다.

## 1. 각 레포에서 시작할 일

| 레포와 이슈 | 받는 값 → 만드는 값 | 다른 서비스 없이 확인하는 방법 |
| --- | --- | --- |
| [infra #4](https://github.com/jungle4team/infra/issues/4) | 처리 경로 → Kafka 토픽 10개 | `kafka/topics.txt`를 2절과 대조하고 샘플 키와 이벤트로 송수신한다. |
| [stock-news-crawler #1](https://github.com/jungle4team/stock-news-crawler/issues/1) | 원문 버전 → 조회용 원문, Outbox, `collected` | `request.input`을 원문 조회 기대값으로, `key`와 `collected`를 발행 기대값으로 쓴다. |
| [ai #15](https://github.com/jungle4team/ai/issues/15) · [#16](https://github.com/jungle4team/ai/issues/16) | `request` → `response` 또는 `error` | `app/news`에서 뉴스와 공시를 분리한다. 공통 DTO는 한 곳에 정의한다. 공시 테스트는 이 폴더의 `dart/`를 읽는다. |
| [ai #26](https://github.com/jungle4team/ai/issues/26) | `collected` → 원문 조회 → B 함수 호출 → 종목 대조 → 정제본과 `normalized` | `request.input`으로 뷰를 대체하고 B의 결과를 `response`와 비교한다. 합성 종목 사전을 연결하고 청킹·분석 그룹이 각각 한 번 처리하는지 검증한다. |
| [backend 기존 종목 API](https://github.com/jungle4team/backend/blob/develop/docs/stocks.md) | `GET /api/stocks` → 활성 종목 목록 | C의 [종목 사전](../stock-dictionary.md) 갱신이 읽는다. 문서를 처리할 때는 부르지 않는다. 백엔드에 새 워커·정제 테이블·API를 추가할 필요가 없다. |

**예시를 쓰는 법**　[examples.json](examples.json)의 각 정상 사례는 한 문서의 전체 흐름이다. `key`는 Kafka 레코드의 키로 별도 전달한다. 정상 토픽의 값은 `collected` 또는 `normalized` 객체 한 건이다. 정제 함수의 입력과 반환값은 `request`와 `response`다. 호환용 HTTP 경로도 같은 객체를 본문으로 쓴다. 모든 사례는 합성 데이터다.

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
| `failure` | REALTIME | BACKFILL | `news_initial` 처리 중 `TEMPORARY_UNAVAILABLE`이 반복된 경우. `http_status`는 호환용 HTTP 응답 예시 |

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
| `schema_version` | 정수 `1`. 메시지와 정규화 입출력 형식의 버전이다. |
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
| `normalized_id` | AI 워커가 저장한 정제본의 UUID. 두 후속 그룹이 이 ID로 같은 버전을 읽는다. |
| `normalizer_version` | 실제 사용한 정제 규칙 버전. 뉴스는 `norm-3`, 공시는 `norm-1`이다. |
| `body_hash` | 정제 본문의 SHA-256 소문자 16진수 64자. 계산 규칙은 4절을 따른다. |

두 토픽의 키는 모두 `{source}:{document_id}`다. 본문, ZIP, 로컬 경로, DB 접속 정보는 Kafka에 싣지 않는다. 서로 다른 토픽 사이의 도착 순서에 기대지 않는다. 늦은 구버전이 최신 문서를 덮지 않게 한다.

## 3. 원문 버전과 ZIP 접근

**수집기**는 원문 저장소에 읽기 전용 조회 뷰 `pipeline.document_versions`를 제공한다. **AI 워커**는 수집기 DB용 읽기 연결과 정제본 DB용 쓰기 연결을 구분한다. 수집기 연결에는 `pipeline` 스키마의 `USAGE`와 해당 뷰의 `SELECT`만 부여한다. 같은 PostgreSQL 인스턴스에서도 이 책임을 유지한다.

| 뷰 컬럼 | PostgreSQL 형식 | 의미 |
| --- | --- | --- |
| `source`, `document_id`, `document_version` | text, text, integer | 복합 조회 키. 지정한 버전 한 행만 반환 |
| `document_type`, `collection_mode` | text, text nullable | 각각 `raw_ref`와 수집 이력에 대조 |
| `input` | jsonb | 4절의 뉴스 또는 공시 입력 객체. AI 워커가 이 객체를 정제 함수의 `request.input`으로 쓴다. |

- **뉴스**　본문이 처음 준비될 때 버전 1을 부여한다. 동일 입력 재수집이나 수집 시각만 달라진 경우는 유지한다. 제목·본문 등 정제 입력이 달라지면 이전 입력을 보존한 뒤 새 버전을 등록한다. 전재 기사는 본문 해시가 같아도 각각 저장한다.
- **공시**　`disclosure.filings`와 `disclosure.documents`를 `(source, filing_id)`로 연결한다. ZIP을 검증하고 저장한 뒤 `saved` 메타데이터와 Outbox를 함께 커밋한다. `missing`, `retry`, 목록만 있는 건은 제외한다. 정정공시는 새 접수번호로 시작한다. 같은 접수번호의 파일이 달라지면 기존 파일을 유지하고 새 경로에 저장한다.
- **과거 자료**　신규 저장과 Outbox의 동시 기록을 먼저 켠다. 초기 백필은 시작 시점 스냅샷에서 원문이 준비되고 등록·처리 이력이 모두 없는 버전에 Outbox만 추가한다. 기존 원문을 수정하지 않는다. AI 워커가 제공한 전체 완료 키 목록(5절)의 범위·기준 시각을 확인할 수 없으면 초기 백필을 보류한다.
- **조회 실패**　요청 버전이 없으면 최신 버전으로 대체하지 않는다. 일시적인 읽기 지연은 재시도하고 영구 불일치는 격리한다.

### 파일 경로 계약

| 위치 | 예시 |
| --- | --- |
| 수집기 DB의 `file_path` | `data/dart/2026-12-29/20261229000002.zip` |
| 정제 입력 `input.archive.relative_path` | `2026-12-29/20261229000002.zip` |
| AI 워커의 `DART_ARCHIVE_ROOT` | 수집기의 `data/dart/`를 읽기 전용으로 연결한 경로. 샘플 테스트에서는 이 문서 옆 `dart/` |
| ZIP 안의 원문 | `20261229000002.xml` |

AI 워커는 수집기 뷰에서 접두어가 제거된 경로를 받는다. 공시 정제 함수는 루트 안에서만 상대 경로를 해석하고, ZIP 바이트 수·SHA-256·CRC·접수번호 XML을 확인한다. 같은 접수번호의 새 파일은 `접수일/접수번호.sha256값.zip`도 허용한다. 절대 경로, 상위 경로 이동, 루트 밖으로 연결되는 경로는 거부한다. ZIP은 메모리에서 필요한 항목만 읽는다. 호환용 HTTP 경로로도 공시를 시험한다면 해당 서버에도 같은 파일을 읽기 전용으로 마운트한다.

## 4. 정규화 함수와 종목 대조 계약

### 정제 함수 · 세션 C → 세션 B

AI 워커가 문서 한 버전으로 `app.news.schemas`의 요청 객체를 만들고 같은 프로세스에서 아래 함수를 직접 호출한다. B는 정제와 공시의 기업 후보 추출을 맡는다. 뉴스의 기업 후보 탐색, Kafka 소비, 종목 대조, 저장과 재시도는 C가 맡는다.

| 문서 유형 | 호출할 함수 | 입력 → 출력 |
| --- | --- | --- |
| `NEWS` | `app.news.article.normalize_news` | `NewsRequest` → `NewsResponse` |
| `DISCLOSURE` | `app.news.disclosure.normalize_dart` | `DartRequest` → `DartResponse` |

호환·단독 테스트용 `POST /internal/v1/documents/normalize`는 유지한다. HTTP 본문은 `application/json`이다. 워커는 FastAPI 서버 없이 실행하며 정제 함수를 자기 서비스의 HTTP 경로로 다시 호출하지 않는다.

| 방향 | 필드와 규칙 |
| --- | --- |
| 공통 | `schema_version=1`, `request_id`는 수집 이벤트 ID, `raw_ref`는 해당 원문 참조, `normalizer_version`은 요청한 정제 규칙이다. 응답에서 네 값이 일치해야 한다. |
| 요청 · 뉴스 | `input`에 `title`, `publisher`, `url`, `published_at`, `content` 문자열을 보낸다. 원문 위치 계산 전 공백이나 줄바꿈을 바꾸지 않는다. |
| 요청 · 공시 | `input`에 `report_name`, `corp_name`, `corp_code`(8자리), `stock_code`(6자리 문자열 또는 null), `receipt_date`, `published_at`(미확인 시 null), `archive`를 보낸다. `archive`는 `relative_path`, 양의 정수 `size_bytes`, `sha256`으로 구성한다. |
| 반환값 · HTTP 사용 시 200 | 공통 필드와 `body_hash`, 순서가 있는 `blocks`(최소 1개), `company_candidates`(없으면 빈 배열. 뉴스는 항상 빈 배열이며 워커가 저장 전에 채운다), `disclosure`(뉴스는 null)를 반환한다. |
| 실패 | 워커는 입력 검증 오류와 `app.news.common.NormalizationError.code`를 5절에 따라 처리한다. HTTP 오류 및 실패 이벤트의 `error`에는 `schema_version`, `request_id`, `code`, `message`, `retryable`을 쓴다. 원문·내부 경로·인증 정보는 오류 메시지에 넣지 않는다. |

### 문단·표·기업 근거

- **블록**　문서 순서대로 배열에 담는다. `section_path`는 상위부터 나열한 항목명 배열이다. 모든 배열 인덱스와 셀 좌표는 0부터 시작한다. 공시의 XPath 위치 번호만 1부터 시작한다.
- **문단**　`kind=paragraph`와 `text`를 쓴다. 뉴스 `locator.start`는 원본 `content`의 시작 위치, `end`는 끝 다음 위치다. HTML 제거 전 유니코드 코드 포인트 기준이다. Java에서는 UTF-16 인덱스로 변환한 뒤 자른다. 공시는 `locator.entry`와 `xpath`로 원문 노드를 가리킨다.
- **표**　`kind=table`에 `title`, `unit`, `rows`, `columns`, `cells`, XML 위치를 남긴다. 제목이 없으면 빈 문자열, 단위를 모르면 null이다. 각 셀은 `row`, `column`, `row_span`, `column_span`, `role`, `text`를 가진다. 병합 셀은 좌상단만 기록한다. 빈 셀은 빈 문자열로 남긴다. 역할은 `COLUMN_HEADER`, `ROW_HEADER`, `VALUE`다. 표 안의 근거는 블록 위치와 행·열로 찾는다.
- **기업 후보**　`name`, `corp_code`, `stock_code`, `block_index`를 기록한다. 불명확한 코드는 null이다. 뉴스는 워커가 정제 문단에서 종목 사전의 이름·별칭을 [탐색](../company-matcher.md)해 만든다. `name`은 문단에 쓰인 표기이고 코드는 null이다. 이 배열과 근거 위치를 원형 그대로 저장하고, AI 워커의 종목 대조 결과를 별도로 연결한다.
- **정정 근거**　공시의 `disclosure`에는 `report_name`, `is_correction`, `original_filing_id`, `evidence_block`을 넣는다. 명시적 근거가 없으면 원접수번호를 추측하지 않는다. 정정 여부와 원공시 연결 여부는 독립적이다.

**공시 원문 형식**　ZIP 안의 파일 이름은 `.xml`이지만 내용은 DART XML이거나 HTML이다. 첫 요소로 판정한다. 저장한 ZIP은 바꾸지 않는다.

- **XML 문법 오류**　뜻이 분명한 문자만 메모리에서 이스케이프해 한 번 더 읽는다. 태그가 아닌 `<`(예: `<당분기말>`), 참조가 아닌 `&`, HTML 이름 실체(`&reg;`), `ENG` 속성 값 안의 따옴표다. 태그가 엇갈리거나 잘린 문서, DOCTYPE이 있는 문서, UTF-8이 아닌 인코딩 선언, 형식에 없는 요소는 `UNSUPPORTED_FORMAT`이다. 보정한 뒤 표나 절처럼 요소만 담는 자리에 글자가 남거나 행·셀이 표 밖에 놓여도 거부한다.
- **HTML**　`locator.xpath`는 원문에 적힌 태그를 소문자로 센다(`/html[1]/body[1]/table[1]`). 원문에 없는 `tbody` 같은 요소를 만들지 않는다. `display:none`·`hidden` 요소는 제외하고 `section_path`는 빈 배열이다. 표의 행은 브라우저처럼 첫 `thead`를 맨 위, 첫 `tfoot`을 맨 아래에 둔다. `rowspan`은 행 묶음 경계에서 끝나고, `colspan="0"`과 빈 병합 값은 1이며, 반복한 속성은 첫 값을 쓴다. 짝 없는 `</p>`는 단어만 나눈다. 닫히지 않은 표, 셀 밖의 글자, 다른 요소에 막혀 닫히지 못한 셀·행, `head`·`colgroup` 안의 본문, NUL 문자, W3C 표준이 아닌 외부·내부 DOCTYPE은 `UNSUPPORTED_FORMAT`이다.
- **표 안의 표**　안쪽 표는 바깥 표 다음에 별도 `table` 블록으로 내고 바깥 셀의 `text`에는 넣지 않는다. `xpath`는 바깥 표와 셀을 거친다(`…/TABLE[1]/TR[1]/TD[2]/TABLE[1]`). 단위는 셀 안에서 안쪽 표 바로 앞에 적힌 것만 적용하고 바깥 표의 단위를 물려주지 않는다. 바깥 셀의 글자를 안쪽 표의 제목으로 쓰지 않는다. 글자·제목·단위가 없는 틀 표는 내지 않는다. 셀·문단·제목 안의 표에 셀 밖 글자가 있거나 제목·캡션이 둘 이상이면 `UNSUPPORTED_FORMAT`이다.
- **셀 안 문단**　XML 셀의 `<P>`, HTML의 블록 요소·`br`, 취소선(`del`·`s`·`strike`·`line-through`)은 단어를 나눈다(`100`과 `200`을 `100200`으로 붙이지 않는다). `span`·`ins`·`wbr`·`o:p` 같은 인라인 요소는 글자를 이어 쓴다.
- **갈라진 숫자**　DART XML은 `<SPAN`마다 앞에 서식용 줄바꿈을 써서, 숫자 일부만 강조하면 `4,96 0`처럼 갈라진다. 서로 다른 두 값의 줄 사이도 같은 마크업이므로 쉼표 자릿수가 한 숫자임을 보일 때만 잇는다. 이은 값이 세 자리 묶음 숫자이고, 갈라진 자리마다 한쪽이 쉼표로 시작하거나 끝나거나 묶음이 맞지 않아야 한다(`4,96`, `0,293`). 한 자리라도 확정되지 않으면 그 숫자는 모두 그대로 둔다. `(주`·`*`·`※` 뒤의 각주 번호도 잇지 않는다. 연도(`202 7년`), 소수(`10.0 0`), 날짜, 쉼표 없는 숫자는 판정하지 못해 공백이 남으며, 이 공백은 DART 화면에 없는 것일 수 있다.
- **원접수번호**　라벨과 같은 문단 또는 같은 표 행에서 바로 뒤따르는 번호만 잇는다. 다음 행의 번호로 채우지 않고, 같은 블록(그 안쪽 표 포함)의 라벨 뒤에 다른 14자리 번호가 있으면 비운다.
- **표 단위**　표 바로 앞의 단위 표기만 `unit`이 된다. HTML은 괄호로 묶은 표기만 인정한다. 50자를 넘는 값은 산문으로 보고 문단에 남긴다. 셀 안의 단위는 셀 `text`에 두고 `unit`은 null이다.

**해시 계산**　광고·바이라인·저작권 안내를 제거하고 텍스트를 NFC로 통일한다. 문단·셀 내부의 연속 공백류는 공백 하나로 줄이고 양 끝을 자른다. 금액·단위·부호·날짜·부정 표현은 유지한다. 문단은 `text`를 쓴다. 표는 제목, 단위(null은 빈 문자열), 각 행을 LF로 잇는다. 행 안에서는 열을 탭으로 구분하고 병합된 나머지 칸은 빈 문자열로 둔다. 블록 사이는 LF 두 개로 이어 마지막에 구분자를 붙이지 않는다. 이 UTF-8 바이트의 SHA-256이 `body_hash`다. 동일 정제 버전의 본문 기반 연산만 재사용하며 출처, 근거 위치와 표 구조는 문서별로 유지한다.

### 종목 대조 · AI 워커 → 종목 사전

1. 뉴스는 후보를 찾기 위해 항상 사전을 연다. 공시는 `company_candidates`가 비면 사전을 열지 않는다. 후보가 없으면 대조 행 저장을 생략한다.
2. 워커는 문서마다 [종목 사전](../stock-dictionary.md)의 활성 버전 하나를 열어 후보를 찾고 모든 후보를 대조한다. 문서를 처리하는 동안 백엔드를 부르지 않는다. 사전은 별도의 갱신 작업이 기존 [종목 검색 API](https://github.com/jungle4team/backend/blob/develop/docs/stocks.md)와 검수한 별칭으로 만든다. 백엔드 DB는 직접 조회하지 않는다.
3. 기준일은 문서를 발행한 한국 날짜다. `published_at`이 null인 공시는 `receipt_date`를 쓴다. 처리한 날짜를 쓰지 않는다.
4. `stock_code`가 있는 후보(공시)는 코드로 찾는다. `corp_name`은 법인명이라 종목명과 다를 수 있으므로(`현대자동차`와 `현대차`) 이름이 다르다는 이유만으로 보류하지 않는다. 그 이름이 다른 종목을 가리키면 보류한다. 이때 기준일에 확인된 이름을 먼저 비교하므로, 시점을 확인하지 못한 별칭은 확인된 이름과의 충돌을 지우지 못한다. DART의 8자리 `corp_code`는 기업 고유번호로 보존한다.
5. `stock_code`가 없으면 `name`을 정식명과 검수한 별칭에서 찾는다. 공백과 영문 대소문자를 무시하고 이름 전체가 같아야 한다.

| 조건 | 저장할 상태 | 종목 식별자 |
| --- | --- | --- |
| 기준일에 확인되는 종목이 하나 | `MATCHED` | 사전의 `stock_id`, `symbol`, `market` |
| 후보가 둘 이상, 기준일의 근거가 부족, 코드의 종목과 이름이 가리키는 종목이 다름 | `AMBIGUOUS` | 세 필드 모두 null |
| 해당하는 종목 없음. 이름의 일부만 같은 경우 포함 | `NOT_FOUND` | 세 필드 모두 null |

코드는 종목별 첫 확인일 전에도 기간 제한 없이 인정한다. 이름은 사전 전체의 첫 확인일에 관측한 종목의 첫 정식명만 최대 365일 전까지 인정한다. 같은 종목에 검색 키가 다른 검수 옛 사명이 있으면 그 종료일부터 인정하며, 종료일을 모르면 소급하지 않는다. 별칭 자체는 [종목 사전](../stock-dictionary.md)에 기록한 유효 기간을 따른다. 미확정 후보도 원문·근거와 함께 남기고 정상 문서 처리를 계속한다.

[종목 대조 예시 14건](stock-lookup.examples.json)은 각 사례의 `listings`와 `reviewed_aliases`로 2026-12-30에 처음 만든 사전에 `company_candidates`를 `on` 날짜로 대조한다. `listings=null`은 사전을 만들지 않은 상태다. `expected.retry`는 재시도 여부, `expected.matches`는 저장할 대조 행의 주요 필드다. 이 파일은 워커 테스트 전용이며 Kafka·정규화 v1 스키마의 대상에 포함되지 않는다.

## 5. PostgreSQL 저장과 재처리

아래는 논리 스키마다. 수집기는 원문과 수집 Outbox를 관리한다. 세션 C는 AI 레포에서 정제 DB 네 테이블의 마이그레이션과 쓰기를 맡는다. Spring의 마이그레이션과 분리한다. 정제 DB 네 테이블은 백엔드와 같은 `stock` DB의 `ai` 스키마에 두고, 백엔드의 `public` 테이블과는 외래 키나 JOIN으로 묶지 않는다. `raw_ref`의 네 필드는 DB에서 같은 이름의 개별 컬럼으로 저장한다. 두 모드는 모든 고유 키에서 제외한다.

| 소유자 · 테이블 | 주요 컬럼 | 고유성 |
| --- | --- | --- |
| 수집기 · `pipeline.outbox` | `event_id uuid PK`, 원문 키, `event_type text`, 두 모드, `payload jsonb`, `created_at timestamptz`, `published_at timestamptz null` | `(source, document_id, document_version, event_type)` |
| AI · `normalized_documents` | `normalized_id uuid PK`, 원문 키, 두 모드, `normalizer_version text`, `body_hash char(64)`, `result jsonb`(B의 전체 정제 결과), `title text`, `publisher text`, `original_url text`, `published_date date`, `published_at timestamptz null`, `body_text text`, `dictionary_version text null`, `match_rule text null`, `created_at timestamptz` | `(source, document_id, document_version, normalizer_version)` |
| AI · `document_company_matches` | `normalized_id uuid FK`, `candidate_index integer`, `status text`, `checked_at timestamptz`, `stock_id bigint null`, `symbol text null`, `market text null` | `(normalized_id, candidate_index)` |
| AI · `document_work` | 원문 키, `stage text`, `processor_version text`, `completed_at timestamptz` | `(source, document_id, document_version, stage, processor_version)` |
| AI · `document_outbox` | 수집기 Outbox와 같은 전송 필드, `normalized_id uuid FK` | `(normalized_id, event_type)` |

`title`부터 `body_text`까지는 백엔드가 목록과 상세에 보이는 값이며 정제본과 한 트랜잭션에 저장한다. 뉴스는 원문의 `title`, `publisher`, `url`, `published_at`을 쓰고, 제목은 HTML 문자 참조를 풀고 공백을 하나로 줄인다. 공시의 제목은 `corp_name`과 `report_name`을 이어 공백을 줄인 값, 매체는 `OpenDART`, 주소는 `https://dart.fss.or.kr/dsaf001/main.do?rcpNo={document_id}`다. `published_date`는 발행 시각의 한국 날짜이며 시각이 없는 공시는 접수일이다. `body_text`는 `body_hash`를 계산한 문자열과 같다. `dictionary_version`과 `match_rule`은 뉴스의 기업 후보를 찾은 사전 버전과 탐색 규칙이며 공시는 null이다.

백엔드는 테이블 대신 View `ai.briefing_documents_v1`을 읽는다. 컬럼은 `normalized_id`, `source`, `document_id`, `document_version`, `document_type`, `publisher`, `title`, `original_url`, `published_date`, `published_at`, `body_text`, `original_filing_id`, `symbols text[]`다. 문서(`source`, `document_id`)마다 최신 원문 버전의 가장 최근 정제본 한 행이며, 그 행에 제목이 없으면(위 컬럼이 생기기 전 저장) 문서를 뺀다. `original_filing_id`는 정정 공시가 가리키는 원 접수번호다(접두어 없음). `symbols`는 `MATCHED` 종목 코드를 중복 없이 담고 없으면 빈 배열이다. 직접 관련성 판정([ai#50](https://github.com/jungle4team/ai/issues/50)) 전이라 언급만 된 종목도 들어간다. 컬럼을 바꾸거나 빼야 하면 `v2`를 만든다.

`source`, `document_id`, `document_type`, 두 모드는 text, `document_version`은 양의 integer다. 수집 이력과 발행 완료 시각은 null을 허용한다. `candidate_index`는 정제 결과의 `company_candidates` 배열에서 0부터 센 순번이다. 종목 식별자 세 필드는 `MATCHED`일 때만 채운다. `stock_id`에는 외부 DB를 향한 외래 키를 두지 않는다. `payload`는 실제 Kafka 값이다. 정규화 작업의 `processor_version`은 `normalizer_version`이다. 후속 작업은 정제 버전과 해당 처리기 버전을 함께 식별한다.

1. **수집기**　원문 버전과 수집 Outbox를 함께 커밋한다. 동시 등록 충돌 시 먼저 등록한 이벤트 ID와 처리 경로를 보존한다. 전송 성공(`acks=all`) 뒤에만 발행 완료 시각을 채운다. 응답 유실 시 같은 이벤트를 다시 전송한다.
2. **AI 워커**　자동 커밋을 끈다. 이미 완료된 키는 재호출·재등록을 생략한다. 원문 조회, B 함수 호출, 종목 대조는 모두 쓰기 트랜잭션 밖에서 한다. 이후 한 트랜잭션에서 완료 키를 선점하고 정제본 한 건, 후보별 대조 결과 0개 이상, 정규화 완료 Outbox 한 행을 함께 저장한다. 경합에서 진 경우 기존 결과를 재사용한다.
3. **오프셋**　DB 커밋 뒤에만 그룹·파티션별로 연속 완료한 마지막 레코드의 다음 오프셋을 커밋한다. AI Outbox 발행기도 `acks=all` 확인 후 발행 완료를 기록한다. 두 후속 그룹은 각자의 완료 키와 오프셋을 관리한다. DB 중복 방지는 외부 호출 비용까지 한 번으로 보장하지 않는다.

### 초기 백필용 완료 키 · 세션 C → 세션 A

C가 정제 DB에서 완료된 원문 버전 전체를 UTF-8 CSV로 내보낸다. 헤더는 `source,document_id,document_version`이며 문서 ID의 앞자리 0을 보존한다. 여러 정제 버전은 원문 버전 하나로 합친다. 범위와 기준 시각을 함께 전달하고 실제 완료가 0건일 때만 헤더만 있는 목록을 사용한다.

```sql
COPY (SELECT DISTINCT source, document_id, document_version
      FROM ai.normalized_documents) TO STDOUT WITH (FORMAT csv, HEADER true, ENCODING 'UTF8');
```

### 실패 처리

| 상황 | 판정과 처리 |
| --- | --- |
| 정제 입력 검증 실패·`EMPTY_BODY`·`INVALID_ARCHIVE`·`UNSUPPORTED_FORMAT`·`INVALID_INPUT`(호환 HTTP 422) | 재시도 불가. 정상 결과를 저장하지 않고 실패 토픽으로 격리한다. |
| 정제 함수의 `TEMPORARY_UNAVAILABLE`, 종목 사전 미준비·손상 | 재시도 가능. 첫 시도 뒤 1·2·4초 대기로 최대 3회 추가 시도하는 로컬 기준을 쓴다. 사전을 열지 못한 것은 `NOT_FOUND`로 처리하지 않는다. |
| 원문·파일 접근 지연 | 일시 불가로 재시도한다. 해시 불일치나 손상은 영구 오류로 구분한다. |

AI 워커는 정제와 종목 대조의 영구 오류·재시도 소진 건을 `dlt.normalize.{mode}`에 기록한다. 종목 사전을 열 수 없으면 `TEMPORARY_UNAVAILABLE`로 기록한다. 실패 토픽 값은 [샘플의 `failure.dlt`](examples.json) 형식이다. `stage`, `original_topic`, `partition`, `offset`(10진 문자열), `attempts`(최초 포함), `failed_at`, `error`, `original_event`, `schema_version`을 남긴다. `error.request_id`는 실패한 입력 이벤트 ID다. 원래 이벤트 안의 두 모드와 키를 유지한다. 전송 성공 확인 전에는 원본 오프셋을 넘기지 않는다. 원인 수정 뒤 실패한 단계만 복구한다. 분석 실패를 공통 정규화 완료 토픽에 재발행하면 청킹까지 재실행될 수 있다.

## 6. 병합 전 대조표

- [ ] 네 사례 각각에서 원문 참조가 수집 이벤트 → 요청 → 응답 → 정규화 이벤트까지 같고, 두 이벤트의 모드가 일치한다.
- [ ] FastAPI 서버 없이 B의 실제 함수를 호출한다. 종목 대조 12건의 판정·재시도를 확인한다. 후보별 대조 행이 중복되지 않고 종목 사전을 열 수 없을 때 정상 완료를 남기지 않는다.
- [ ] C의 완료 키 CSV를 A의 등록기에 적용한다. 초기 백필과 신규 실시간 등록이 경합해도 원문 버전별 수집 Outbox는 한 행이다. 백필은 수집 이력이 실시간이거나 null이어도 실시간 알림을 보내지 않는다.
- [ ] 같은 이벤트 10회 전달, DB 커밋 직전과 직후 강제 종료 후에도 정제본·완료 기록·정규화 Outbox가 버전별 한 건이다. 새 원문 버전은 별도로 처리한다.
- [ ] 원공시와 정정공시에서 표의 부호·단위·행·열과 원문 근거를 찾는다. 합성 ZIP을 변조하거나 파일을 누락시켜 실패 경로도 확인한다.
- [ ] 분석 그룹을 중지해도 청킹은 진행된다. 과거 작업이 쌓여도 실시간 처리 용량을 유지하며, 분석 실패만 재처리했을 때 청크 수가 늘지 않는다.

**병행 작업**　[거시지표 #2](https://github.com/jungle4team/stock-news-crawler/issues/2)는 관측 기준일·발표 시각·수집 시각·수정 이력을 구분한다. [시세 #46](https://github.com/jungle4team/backend/issues/46)은 한국 거래일·휴장·결측과 원주가·수정주가 구분을 검증한다. 두 작업은 이 문서 이벤트를 발행하지 않는다.

**변경 관리**　공통 작업 폴더의 `PIPELINE.md`와 함께 관리하는 `docs/document-pipeline-v1/`가 원본이다. 네 레포에서는 같은 경로에 둔 배포본을 사용한다. 계약 변경 시 원본에서 문서·스키마·예시를 함께 수정하고 네 배포본과 작업 중인 별도 작업 트리의 계약을 동기화한다. 본문 정제 규칙 변경은 `normalizer_version`, 실제 원문 변경은 `document_version`, 필드·타입·필수 여부 변경은 `schema_version`으로 구분한다. 호환되지 않는 변경은 소비자에 새 형식 지원을 먼저 배포하고 발행기를 전환한다.
