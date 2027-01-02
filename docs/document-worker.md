# 뉴스·공시 정규화 워커

수집기가 Kafka에 보낸 문서 **한 버전**을 정제하고 종목과 대조한다. 청킹과 분석은 각각 `documents.normalized.{mode}`를 구독한다. FastAPI나 모델 서버를 시작할 필요가 없다. 이 저장소에서는 두 후속 소비자의 수신까지만 시험한다.

## 실행

프로젝트 루트에서 `uv sync --locked`를 실행한다. 프로세스 환경변수 또는 루트의 `.env`를 사용한다. 비밀값을 커밋하지 않는다.

| 변수 | 용도 |
| --- | --- |
| `AI_DATABASE_URL` | AI 정제 PostgreSQL. 백엔드와 같은 `stock` DB를 쓴다. 워커는 테이블을 `ai.`로 부르며 접속 설정을 바꾸지 않는다. 최초 마이그레이션은 DB의 CREATE 권한, `public` 스키마의 USAGE, DDL 권한(옮길 테이블이 있으면 그 소유 권한)이 있는 계정, 운영은 `ai` 스키마의 USAGE와 지정한 테이블 권한만 가진 계정으로 실행 |
| `CRAWLER_DATABASE_URL` | 수집기 PostgreSQL 전용 읽기 연결. `pipeline`의 USAGE, `pipeline.document_versions`의 SELECT만 부여 |
| `DART_ARCHIVE_ROOT` | 수집기 `data/dart/`의 읽기 전용 마운트 경로. 합성 시험은 `$PWD/docs/document-pipeline-v1/dart` |
| `STOCK_DICTIONARY_DIR` | [종목 사전](stock-dictionary.md) 저장 폴더. 저장소 밖의 폴더를 쓴다. 워커는 읽기만 한다 |
| `KAFKA_BOOTSTRAP_SERVERS` | 브로커의 `host:port` 목록. 쉼표로 구분. 인프라에서 토픽을 미리 준비 |

```sh
uv run python -m app.document_worker migrate
```

`migrate`는 `ai` 스키마와 네 테이블, View `briefing_documents_v1`을 만들고, 이미 있는 테이블에는 빠진 컬럼을 더한다. 코드를 올릴 때는 워커를 멈추고 `migrate`를 먼저 실행한다. 백엔드 Flyway는 이력 테이블 없이 비어 있지 않은 `public`을 거절하므로 `public`에는 아무것도 만들지 않는다. 스키마를 지정하지 않던 때에 `public`에 만든 테이블은 자료째 `ai`로 옮긴다. 옮기기 전에 이전 버전의 워커와 발행기를 멈춘다. 양쪽에 같은 테이블이 있으면 실패하고 아무것도 바꾸지 않는다.

워커는 정제본과 함께 제목, 매체, 원문 주소, 발행일, 본문 텍스트를 저장한다([계약 5절](document-pipeline-v1/README.md#5-postgresql-저장과-재처리)). 이 컬럼이 생기기 전에 저장한 행은 비어 있다. 같은 버전을 다시 받아도 완료한 문서는 건너뛰므로 채워지지 않는다.

백엔드는 View `ai.briefing_documents_v1`만 읽는다([계약 5절](document-pipeline-v1/README.md#5-postgresql-저장과-재처리)). 배포 환경에서는 백엔드 계정을 워커 계정과 따로 두고, `migrate`를 실행한 계정(`ai` 스키마의 소유자)이나 관리자 계정으로 아래 세 줄을 순서대로 실행한다. DB 소유자라도 스키마 소유자가 아니면 줄 수 없다. 첫 줄은 남은 테이블 권한을 거둔다. 테이블을 `public`에서 옮기면 예전에 준 읽기 권한이 따라오기 때문이다. 실행한 뒤에는 백엔드 계정으로 View는 조회되고 `ai.normalized_documents`는 거절되는지 확인한다. 그래도 조회되면 다른 역할이나 `PUBLIC`에서 상속받은 권한을 확인한다. 다시 `migrate`해도 권한은 남는다.

```sql
REVOKE ALL ON ALL TABLES IN SCHEMA ai FROM <백엔드 계정>;
GRANT USAGE ON SCHEMA ai TO <백엔드 계정>;
GRANT SELECT ON ai.briefing_documents_v1 TO <백엔드 계정>;
```

정제 DB를 읽는 다른 도구는 테이블에 `ai.`를 붙인다. 접속 문자열의 `options='-c search_path=ai'`는 도구가 접속하면서 `options`를 따로 지정하면 사라진다. 도구의 코드를 바꾸지 않으려면 읽기 계정에 `ALTER ROLE <계정> SET search_path = ai`를 설정한다.

워커는 종목 사전을 만들지 않는다. 시작하기 전에 [종목 사전](stock-dictionary.md)을 만들고 `status`가 `"ready": true`인지 확인한다. 사전 없이 시작하면 뉴스와 기업 후보가 있는 공시가 재시도 뒤 실패 토픽으로 간다. 사전 명령은 `.env`를 읽지 않으므로 같은 폴더를 `--store`로 지정한다.

```sh
uv run python -m app.stock_dictionary --store <폴더> refresh --base-url http://127.0.0.1:8080 --aliases <별칭.json>
uv run python -m app.stock_dictionary --store <폴더> status
```

다음 네 명령은 각각 다른 프로세스에서 실행한다. 워커마다 문서 처리 스레드 수를 설정한다. 기본값은 3이다. 발행기는 처리 모드당 한 프로세스가 PostgreSQL 세션 잠금을 보유한다. 발행기에는 세션을 유지하는 DB 연결을 쓴다.

```sh
uv run python -m app.document_worker consume realtime --workers 3
uv run python -m app.document_worker consume backfill --workers 2
uv run python -m app.document_worker publish realtime
uv run python -m app.document_worker publish backfill
```

## 처리 순서와 저장 경계

1. [consumer.py](../app/document_worker/consumer.py)가 `normalize.{mode}` 그룹으로 `documents.collected.{mode}`를 읽는다. 토픽과 키는 `processing_mode` 및 `source:document_id`와 대조한다. 각 파티션은 한 건씩 처리하며 나머지 파티션은 계속 진행한다.
2. [processor.py](../app/document_worker/processor.py)는 완료 키가 있으면 재호출을 생략한다. [source.py](../app/document_worker/source.py)는 원문의 출처·ID·버전이 모두 일치하는 행만 읽고 유형과 수집 이력까지 확인한다. 최신 버전 대체는 없다. 이벤트 ID를 요청 ID로 넣고 `normalize_news` 또는 `normalize_dart`를 호출한다. 뉴스는 이어서 정제 문단에서 사전의 이름·별칭을 [탐색](company-matcher.md)해 `company_candidates`를 채운다.
3. 정제 버전, 본문 해시, 확인할 근거 블록과 텍스트가 같으면 프로세스 내 최근 512건의 본문 근거 대조 결과를 재사용한다. 매체마다 원문 참조·위치와 정제 응답을 따로 보존한다. 매체명·URL은 원문 뷰에서 해당 키로 찾는다. 원공시 연결에는 정정 근거가 있는 접수번호를 사용한다.
4. [stocks.py](../app/document_worker/stocks.py)는 문서마다 [종목 사전](stock-dictionary.md)의 활성 버전 하나를 열어 모든 후보를 대조한다. 뉴스의 후보 탐색과 대조는 같은 버전을 쓴다. 문서를 처리하는 동안 백엔드를 부르지 않는다. 기준일은 문서를 발행한 한국 날짜이며 발행 시각이 없는 공시는 `receipt_date`를 쓴다. 처리한 날짜는 쓰지 않는다. 6자리 코드가 있으면 코드로, 없으면 이름으로 찾는다. 8자리 기업 고유번호는 검색에 쓰지 않는다. 후보가 없으면 대조 행을 만들지 않고, 공시는 사전도 열지 않는다. 판정 기준은 [공통 계약](document-pipeline-v1/README.md)의 종목 대조를 따른다. 사전이 확인하기 전에 발행한 문서라도 코드로 찾으면 날짜 때문에 보류하지 않는다. 이름으로 찾으면 사전의 첫 확인일에 처음 본 이름만 최대 365일 전까지 인정하고, 그 밖에는 `AMBIGUOUS`다. 검수한 옛 사명이 있으면 범위가 더 좁아진다([종목 사전](stock-dictionary.md)). 갱신 작업이 새 버전을 활성화하면 워커를 다시 시작하지 않아도 다음 문서부터 쓴다.
5. [store.py](../app/document_worker/store.py)가 [네 테이블](../app/document_worker/001_documents.sql)을 한 번에 커밋한다. `document_work`의 (source, document_id, document_version, stage, processor_version) 키를 먼저 선점한다. `stage=normalize`, `processor_version`은 뉴스 `norm-3`·공시 `norm-1`이며 두 모드는 키에서 제외한다. 뉴스 정제본에는 후보를 찾은 `dictionary_version`과 `match_rule`도 저장한다. `normalized_documents`에 B의 전체 JSON, `document_company_matches`에 후보 순번별 결과, `document_outbox`에 발행할 JSON을 넣는다. 동시 경합에서 선점하지 못한 작업은 쓰기를 생략한다. 완료 기록은 트랜잭션 성공 시에만 보인다.
6. [publisher.py](../app/document_worker/publisher.py)가 동일한 키로 `documents.normalized.{mode}`에 보낸다. 새 이벤트 ID와 정제본 ID, 수집 이벤트를 가리키는 `causation_id`를 사용한다. 두 모드와 null, 원문 참조, 본문 해시, 정제 버전을 보존한다. Kafka가 `acks=all`로 확인한 이후에만 발행 시각을 기록한다. 확인 유실 시 같은 이벤트 ID가 재전달될 수 있다. 청킹·분석은 각자 멱등 처리해야 한다.

## 장애와 복구

- 원문 접근 지연, 일시적인 파일·연결 장애, 종목 사전 미준비·손상은 최초 시도 후 1·2·4초 간격으로 재시도한다. 영구 입력 오류는 즉시 격리한다. 활성 사전이 손상됐고 직전 버전이 있으면 그 버전으로 대조하고 `stock_dictionary_fallback`을 남긴다. 병렬 중복과 재시도 도중 같은 작업은 반복될 수 있다.
- 원문 레코드는 DB 커밋 또는 `dlt.normalize.{mode}` 발행 확인 후에만 다음 오프셋을 동기 커밋한다. 리밸런스 때 반환한 파티션의 늦은 결과는 오프셋에 반영하지 않는다. 커밋·DLT 발행 오류로 프로세스가 종료되면 원인을 해결하고 같은 명령으로 재시작한다.
- v1 DLT의 `original_event`는 유효한 수집 이벤트여야 한다. **JSON 자체가 깨졌거나 필수 필드가 없으면** 형식을 임의로 채우지 않고 토픽·파티션·오프셋만 로그에 남기고 중단한다. 해당 레코드를 보존하고 생산자와 형식 복구 방법을 합의한다. 강제로 오프셋을 넘기지 않는다.
- 장애 원인을 고친 뒤 아래 명령으로 정규화 실패 토픽만 읽는다. `replay.normalize.{mode}` 그룹은 재처리 성공 후 커밋하고, 재실패하면 위치를 유지한 채 종료한다. 계속 구독하므로 복구 후 지연이 0인지 확인하고 종료한다. 분석 실패는 분석 그룹만 처리하며 공통 정규화 토픽에 재발행하지 않는다.

```sh
uv run python -m app.document_worker replay backfill
uv run python -m app.document_worker replay realtime
```

로그의 `success`, `duplicate`, `failed`, `retry`, `dlt`를 처리 경로별로 합산한다. `in_flight`는 할당된 파티션의 미완료 건수다. 대조에 쓴 사전 버전은 `stock_dictionary_version`, 사전을 열지 못한 이유는 `stock_dictionary_unavailable`로 남는다. `lag`는 15초 주기로 정규화·재처리 그룹의 파티션별 지연이 확인될 때, `outbox_pending`은 30초마다 발행기가 기록한다. 청킹·분석 그룹의 지연은 인프라에서 해당 그룹의 커밋 위치로 확인한다.

## 초기 백필

```sh
uv run python -m app.document_worker export completed.csv
```

새 파일 이름을 지정한다. 표준 출력의 `scope=all_normalized_versions`, UTC 스냅샷 시각 `as_of`, 고유 키 수 `keys`를 CSV와 함께 전달한다. UTF-8 헤더는 `source,document_id,document_version`이다. 모든 정제 버전의 동일 원문 키는 한 줄로 합친다. ID를 숫자로 바꿔 저장하지 않는다. 0건일 때만 헤더 한 줄이 유효하다. 수집기에서는 범위와 시각을 확인한 뒤 `python -m pipeline.backfill --completed completed.csv`로 대조한다.

## 세션 D 검증

테스트에서 운영 연결을 사용하지 않는다. 아래 명령은 `initdb`·`pg_ctl`이 있는 일반 사용자 환경에서 임시 Unix 소켓 전용 PostgreSQL을 만든다. 수집기 경로는 초기 백필 코드와 SQL이 포함된 체크아웃으로 지정한다.

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
TEST_DOCUMENT_POSTGRES=1 TEST_CRAWLER_ROOT="$CRAWLER_ROOT" uv run pytest -q tests/test_worker_backfill.py
```

Kafka 검증에는 사용하지 않는 포트 39626과 새 전용 프로젝트가 필요하다. `INFRA_ROOT`는 인프라 체크아웃 위치다. 아래 테스트는 실제 그룹의 오프셋을 커밋하므로 전용 브로커에서만 실행한다.

```sh
export KAFKA_HOST_PORT=39626
export COMPOSE_PROJECT_NAME="worker-check-$$"
docker compose -f "$INFRA_ROOT/compose.yml" --profile kafka up -d --wait kafka
docker compose -f "$INFRA_ROOT/compose.yml" --profile kafka run --rm --no-deps kafka-init
TEST_DOCUMENT_KAFKA=127.0.0.1:39626 TEST_DOCUMENT_POSTGRES=1 TEST_CRAWLER_ROOT="$CRAWLER_ROOT" uv run pytest -q
docker compose -f "$INFRA_ROOT/compose.yml" --profile kafka down -v kafka
```

| 검증 | 관찰한 결과 |
| --- | --- |
| 실시간 동일 이벤트 10회와 버전 2 한 건 | 입력 11, 저장 2, 중복 9, 두 후속 그룹에서 같은 이벤트 각 2건 |
| 백필 공시와 종목 사전 미준비 | 최초 포함 4회 실패, DLT 1, 사전을 만든 뒤 저장 1, 두 그룹 각 1건 |
| 동시 저장 6개, DB 커밋 전후 프로세스 강제 종료 | 경합 후 1건. 종료 직전·직후 각각 재수신 후 버전별 1건 |
| 합성 뉴스 100건과 원공시·정정공시 | 정제본 및 후속 Outbox 각 102건. 문단 위치, 부정 표현, −3.2%, 표 단위 백만원, -1,200과 -1,250 및 정정 근거 대조 |
| 실제 수집기 뷰·등록기와 완료 키 CSV | 과거 원문 2건 중 완료 1건 제외, 최초 등록 1건, 반복 등록 0건 |

다음 통합 검증에서는 격리된 수집기 DB와 AI DB, 읽기 전용 ZIP, 활성 종목을 준비한 실제 백엔드로 만든 종목 사전을 연결한다. 수집기 발행기를 실행해 원문 키와 두 모드, 정제본과 대조 행, 발행 완료 시각, `chunk`·`analyze` 그룹의 이벤트 ID를 대조한다. 분석만 중단한 상태에서 백필 부하와 실시간 입력을 함께 넣고 파티션별 지연이 회복되는지 측정한다. 실제 모델 호출은 필요 없다.
