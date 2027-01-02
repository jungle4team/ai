# 기사–종목 검수 데이터 (#51)

규칙 예측, 사람 정답, 학습 데이터를 쌓는 별도 실행 도구다. API 서버와 문서 워커는 이 코드를 import하지 않는다. 검수 기록은 PostgreSQL의 `stock_review` 스키마에 쌓는다. Kafka를 쓰지 않고, 원본 DB는 읽기 전용 연결로만 읽는다. BERT 다운로드·학습·서빙은 범위 밖이다.

## 1. 흐름

```mermaid
flowchart TB
  subgraph in["입력"]
    DB["정제 DB #38 + 수집기 뷰<br/>(collect · 읽기 전용)"]
    F["JSON 파일<br/>문서 · 후보 정보(#49·#50) · 예측(#50)"]
  end
  subgraph store["검수 저장소 (PostgreSQL stock_review 스키마)"]
    O["관측: documents · candidates · candidate_details"]
    P["규칙: predictions"]
    H["사람: reviews · document_reviews · permissions"]
  end
  DB --> O
  F --> O
  F --> P
  O --> S["sample: 무작위 / 오류 집중"]
  S --> RF["export-review → 사람이 작성"]
  RF -->|import-reviews| H
  O & H --> E["export-dataset<br/>train · validation · test"]
  O & P & H --> M["metrics"]
```

저장소의 기록은 세 종류로 나뉜다. **관측 사실**, **규칙 예측**, **사람 정답**은 서로 덮어쓰지 않는다. 화면·표본·지표·데이터셋은 이 기록을 매번 합쳐서 만든다(`state.py`).

## 2. 합성 데이터로 처음부터 끝까지

저장소 루트에서 실행한다. 운영 DB 대신 **임시 PostgreSQL 서버**를 띄우고 끝나면 내린다. `initdb`·`pg_ctl`(PostgreSQL 14 이상)이 PATH에 있어야 한다. `uv`가 없으면 `uv run python`을 `pydantic`과 `psycopg`가 설치된 가상환경의 `python`으로 바꾼다.

```sh
export LC_ALL=en_US.UTF-8
D=$(mktemp -d /tmp/stock-review.XXXXXX)
initdb -D "$D/data" -U worker -A trust --no-locale -E UTF8
pg_ctl -D "$D/data" -w -l "$D/server.log" -o "-k $D -c listen_addresses=''" start
createdb -h "$D" -U worker demo
createdb -h "$D" -U worker split
```

```sh
review() { uv run python -m app.stock_review "$@"; }
export STOCK_REVIEW_DATABASE_URL="host=$D user=worker dbname=demo"
F=tests/stock_review/fixtures.json
OUT=$D/out

review migrate
review ingest $F --parts documents
review export-dataset --version before --out $OUT/before
review ingest $F --parts predictions
review sample --id random-1 --kind random --size 10 --seed 1
review export-review --sample random-1 --out $OUT/review.json
review import-reviews $F
review metrics --sample random-1
review export-dataset --version demo-1 --out $OUT/demo-1
```

| 순서 | 확인할 값 |
| --- | --- |
| 문서 수집 | 문서 2, 그중 하나는 후보 0건 |
| 검수 전 출력 | 0쌍, `unreviewed` 2 |
| 예측 수집 | 2건 (문서보다 늦게 도착한 예측) |
| 검수 파일 | `review.json`. 실제 검수에서는 이 파일을 사람이 작성한다 |
| 예시 검수 가져오기 | 검수 3(수정 1, 누락 추가 1), 문서 완료 2 |
| 지표 | 수정 1, 후보 재현율 1/2, 최종 피드 정밀도 1/2·재현율 1/2 |
| 데이터셋 | 3쌍 (`DIRECT` 2, `MENTION` 1). 발행 시각이 같아 모두 학습 분할 |

분할과 누출 방지는 날짜·전재·동일 사건이 섞인 두 번째 합성 자료로 확인한다.

```sh
export STOCK_REVIEW_DATABASE_URL="host=$D user=worker dbname=split"
review migrate
review ingest tests/stock_review/split_scenario.json
review import-reviews tests/stock_review/split_scenario.json
review export-dataset --version split-1 --out $OUT/split-1 \
  --train-until 2026-02-01T00:00:00Z --valid-until 2026-03-01T00:00:00Z
```

학습 2, 검증 2, 시험 2가 나오고 전재 1건, 경계에 걸친 사건 2건, 사건 미확인 1건이 제외된다. `leaks`는 모두 0이다.

결과 파일을 확인한 뒤 임시 서버를 내린다.

```sh
pg_ctl -D "$D/data" -m fast -w stop
```

`fixtures.json`은 이슈 공통 합성 예시에서 문서·예측·검수만 가져온 것이고, `document_reviews`는 이번에 추가한 확장이다(5절).

## 3. 저장 구조

| 테이블 | 식별 기준 | 담는 것 | 바뀔 때 |
| --- | --- | --- | --- |
| `documents` | `normalized_id` (원문 키+정제 버전도 고유) | 원문 키, 정제·사전 버전, 본문 해시, 제목, 매체, 발행 시각, 정제 블록 텍스트 | 같은 ID에 다른 내용이면 거부 |
| `candidates` | `normalized_id + candidate_index` | 실제 표기, 근거 문단 | 고정 |
| `candidate_details` | 후보 키 + 내용 해시 | 위치(#49), 식별 상태·종목(#37·#50) | 행 추가. 값이 상충하면 식별을 쓰지 않음 |
| `predictions` | 후보 키 + `rule_version` + 값 | 예측, 이유, 시각 | 행 추가. 같은 버전에 두 값이면 상충 |
| `reviews` | `review_id`, 대상(`auto:N`·`manual:ID`) | 결정, 라벨, 사유, **판정 당시의 종목·근거 사본** | 정정은 `supersedes`로 새 행 |
| `document_reviews` | `review_id`, 문서 | 누락까지 확인했는지, 사건 ID | 위와 같음 |
| `permissions` | 범위(문서·매체·출처) | 허용·거부와 근거 | 행 추가, 같은 값의 최신 기록 |
| `checkpoints`·`retries` | 입력원·문서 | 증분 수집 위치, 다시 읽을 문서 | 배치와 같은 트랜잭션 |
| `samples`·`sample_members` | 표본 ID | 종류, 시드, 모집단 크기, 뽑힌 문서 | 생성 후 고정 |
| `datasets`·`dataset_rows` | 버전 | 분할 조건, 집계, 행 사본 | 생성 후 고정 |

- 원문 `content`와 URL은 저장하지 않는다. 검수와 학습에 필요한 제목·정제 문단만 둔다.
- 검수에는 판정 당시의 종목과 근거를 함께 저장한다. 나중의 재식별·새 규칙·후보 순번 변경이 정답을 다른 회사에 붙이지 못한다.

### PostgreSQL

- **접속**: `STOCK_REVIEW_DATABASE_URL`. 정제 DB(#38)와 같은 DB를 써도 되고 따로 둬도 된다. 모든 테이블은 `stock_review` 스키마에만 만든다. 어느 쪽이든 실행 전에 운영 담당자와 정한다.
- **테이블 생성**: `python -m app.stock_review migrate`. 없는 것만 만들며 다시 실행해도 된다. 다른 명령은 테이블을 만들지 않는다.
- **동시 실행**: 쓰는 트랜잭션은 advisory lock 하나를 잡아 차례로 실행한다. 두 사람이 같은 검수를 정정하면 나중 것은 "현재 검수와 다릅니다"로 거절된다. 읽기만 하는 명령은 한 시점의 스냅샷을 본다.
- **수정 금지**: `reviews`, `document_reviews`, `predictions`는 트리거가 UPDATE·DELETE·TRUNCATE를 막는다.

실행 계정은 테이블을 만든 계정과 나눈다. `migrate` 후 다음 권한만 준다. 이 계정은 트리거가 없어도 정답을 고치거나 지울 수 없다.

```sql
GRANT USAGE ON SCHEMA stock_review TO review_app;
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA stock_review TO review_app;
GRANT UPDATE ON stock_review.checkpoints, stock_review.retries TO review_app;
GRANT DELETE ON stock_review.retries TO review_app;
```

## 4. 수집과 복구

### 실제 DB에서 (`collect`)

`STOCK_REVIEW_DATABASE_URL`(검수 저장소)에 더해, `STOCK_REVIEW_SOURCE_DSN`에는 정제 DB(#38), `STOCK_REVIEW_CRAWLER_DSN`에는 수집기 DB(`pipeline.document_versions`)의 접속 문자열을 넣는다. 원본 DB를 읽지 못하면 종료 코드 2, 검수 저장소 오류는 1이다.

| 명령 | 하는 일 |
| --- | --- |
| `uv run python -m app.stock_review collect` | 지난 지점부터 수집 |
| `uv run python -m app.stock_review collect --backfill` | 처음부터 다시 읽기. 이미 있는 문서는 그대로 |
| `uv run python -m app.stock_review reconcile --source` | 원본에 있고 여기에 없는 ID |
| `uv run python -m app.stock_review reconcile --source --fix` | 빠진 문서만 수집 |

읽기 권한만 있는 계정을 쓴다.

```sql
GRANT USAGE ON SCHEMA ai TO stock_review_reader;  -- 정제 DB
GRANT SELECT ON ai.normalized_documents, ai.document_company_matches TO stock_review_reader;
GRANT USAGE ON SCHEMA pipeline TO stock_review_reader;                                  -- 수집기 DB
GRANT SELECT ON pipeline.document_versions TO stock_review_reader;
```

- **지난 지점보다 조금 앞에서 다시 읽는다.** `created_at DEFAULT now()`는 트랜잭션 시작 시각이라, 먼저 찍힌 행이 나중에 보일 수 있다. 기본 10분을 겹쳐 읽고(`--overlap-seconds`), 그보다 늦은 것은 `reconcile --fix`로 채운다. 정기적으로 둘 다 실행한다.
- 한 배치의 문서와 진행 위치는 한 트랜잭션이다. 중간에 멈추면 그 배치부터 다시 읽는다.
- 지정한 원문 버전이 없으면 최신 버전으로 대신하지 않고 `retries`에 남긴다.
- 뉴스만 수집한다. 공시는 `corp_code`와 접수번호로 식별하므로 제외했다.

### 파일에서 (`ingest`)

한 파일은 전부 저장되거나 전부 거부된다. 문서가 아직 없는 후보 정보·예측은 원래 키로 보관했다가 문서가 오면 합친다. `reconcile`이 대기 항목을 보여 준다.

```json
{
  "candidate_details": [
    {"normalized_id": "...", "candidate_index": 0,
     "evidence": {"surface": "가상엔솔", "block_index": 0, "start": 0, "end": 4},
     "status": "MATCHED", "stock_id": 101, "symbol": "0001A0", "market": "KOSPI",
     "canonical_name": "가상에너지솔루션"}
  ],
  "predictions": [
    {"normalized_id": "...", "candidate_index": 0, "rule_version": "rule-2",
     "predicted": "DIRECT", "reason": "...", "predicted_at": "2026-01-01T00:00:00Z"}
  ]
}
```

`status`는 `MATCHED`·`AMBIGUOUS`·`NOT_FOUND`·`LOOKUP_FAILED`, `predicted`는 네 라벨 또는 `DEFERRED`다. `MATCHED`는 종목 식별 결과일 뿐 관련성 정답이 아니다.

### 이용 허용

학습에는 허용이 기록된 문서만 쓴다. #38에는 이 정보가 없으므로 DB에서 모은 문서는 허용 전까지 모두 `permission_unknown`이다.

```sh
uv run python -m app.stock_review permit --publisher 가상일보 --allow --basis "이용 허락 문서 번호"
uv run python -m app.stock_review permit --document <normalized_id> --deny --basis "삭제 요청"
```

거부가 하나라도 있으면 제외한다. 문서 단위 기록은 같은 기사의 다른 정제본·버전에도 적용한다. `matching_documents`가 0이면 이름을 잘못 적었을 수 있다.

## 5. 검수

### 판정 기준

단위는 **기사 하나와 종목 하나**다. 같은 종목이 여러 번 나오면 기사 전체를 보고 같은 라벨을 준다.

| 라벨·상태 | 기준 | 예 |
| --- | --- | --- |
| `DIRECT` | 이 사건의 주체·당사자. 양사 계약이면 둘 다 | "가상엔솔이 새 공장을 착공했다" |
| `INDIRECT` | 당사자는 아니지만 본문에 구체적 영향·관계가 있음 | "납품사인 A사의 주문도 늘 전망이다" |
| `MENTION` | 과거 사례 비교, 인용, 단순 나열 | "투자액은 예시전자의 지난해 사례와 비슷하다" |
| `UNRELATED` | 동음이의어 등으로 그 상장사 이야기가 아님을 확인 | 일반 명사를 회사명으로 잡은 경우 |
| `DEFERRED` | 보류. 라벨 없음 | 본문만으로 판단 불가 |
| `RETRACTED` | 잘못 추가한 기업의 취소 | |

### 파일 작성

1. 표본을 만들고 검수 파일을 내보낸다.

```sh
uv run python -m app.stock_review sample --id t-1 --kind targeted --size 50 --seed 1
uv run python -m app.stock_review export-review --sample t-1 --out var/stock_review/t-1.json
```

2. 파일을 작성한 뒤 가져온다.

```sh
uv run python -m app.stock_review import-reviews var/stock_review/t-1.json
```

3. 이미 검수한 문서를 정정할 때는 `export-review --document <normalized_id> --out var/stock_review/fix.json`으로 새 파일을 만든다.

판정한 항목만 `review.decision`을 바꾼다. `current_review`와 `identification`은 읽기용이다.

```json
{
  "candidates": [
    {"candidate_index": 0, "surface": "예시전자",
     "review": {"decision": "CONFIRMED", "label": "DIRECT", "reason": "계약 당사자",
                "verified_stock": null, "evidence": null, "supersedes": null}}
  ],
  "manual_additions": [
    {"manual_candidate_id": "manual-1", "surface": "모형모빌리티", "block_index": 0,
     "verified_stock": {"stock_id": 103, "symbol": "000903", "market": "KOSDAQ", "canonical_name": "모형모빌리티"},
     "decision": "CONFIRMED", "label": "DIRECT", "reason": "추출 누락"}
  ],
  "document_review": {"complete": true, "event_group": "contract-2026-01", "note": "", "supersedes": null}
}
```

- `verified_stock`: 식별이 틀렸거나 비었거나 정식명이 없을 때(DB 수집분) 채운다.
- `evidence`: 표기나 위치가 틀렸을 때 `surface`, `block_index`, 여러 번 나오면 `start`·`end`.
- `document_review.complete`: **빠진 회사까지 확인했을 때만** `true`. 모든 후보가 `CONFIRMED`여야 한다.
- `event_group`: 같은 사건이면 같은 ID, 다른 기사와 겹치지 않으면 `UNIQUE`.
- 같은 파일을 다시 가져와도 늘지 않는다. 정정은 새로 내보낸 파일로 한다(`supersedes`가 채워져 있다). 오래된 파일로 정정하면 거부한다.
- 규칙 예측은 검수자를 끌어가지 않도록 기본으로 뺀다. 오류 분석에만 `--show-predictions`를 쓴다.

**왜 `document_review`가 있나.** 후보 0건 문서에 아무것도 추가하지 않은 상태는 "빠진 회사가 없다"일 수도, "아직 안 봤다"일 수도 있다. 둘을 구분해야 재현율을 계산할 수 있다.

### 두 표본

| 표본 | 뽑는 법 | 용도 |
| --- | --- | --- |
| `random` | 모든 기사(최신 정제본 하나씩)에서 시드 순서. 검수 여부·후보 수 무관 | 전체 재현율·정밀도 추정 |
| `targeted` | 완료 전 문서를 후보 0건, 식별 미확정, 예측 보류·상충, 별칭, 비교(`MENTION` 예측), 직접 관련 예측(오탐 확인)에서 돌아가며 | 규칙 개선. 전체 성능으로 해석 금지 |

표본은 만들 때 고정된다. 새 문서는 새 표본 ID로 뽑는다.

## 6. 학습 데이터

```sh
uv run python -m app.stock_review export-dataset --version v1 --out var/stock_review/v1 --seed 1
```

`train.jsonl`·`validation.jsonl`·`test.jsonl`·`manifest.json`이 생긴다. 학습 코드는 `input`과 `target`만 읽는다.

```json
{"id": "p-...",
 "input": {"company_name": "예시전자", "title": "...", "context": "앞 문단\n근거 문단\n뒤 문단",
           "mention": {"text": "예시전자", "start": 23, "end": 27}},
 "target": "MENTION",
 "meta": {"split": "train", "group_id": "g-...", "review_id": "rv-2", "permission_basis": "..."}}
```

**행이 되는 조건.** 사람이 `CONFIRMED`한 라벨, 확인된 종목과 정식명, 이용 허용. 나머지는 `manifest.excluded`에 사유별로 센다. 정답이 없는 후보를 `UNRELATED`로 채우지 않는다.

`unreviewed`, `deferred`, `unidentified`, `lookup_failed`, `missing_company_name`, `permission_unknown`, `not_permitted`, `conflicting_labels`, `superseded_article_version`, `duplicate_mention`, `duplicate_reprint`, `unconfirmed_event`, `straddles_boundary`

**중복.** 기사(`source+document_id`)와 종목마다 최신 원문 버전의 한 행. 본문 해시가 같은 전재도 한 행. 라벨이 상충하면 모두 보류한다.

**분할.**

1. 같은 기사의 버전들, 본문 해시가 같은 전재, 같은 `event_group`을 한 묶음으로 만든다. 행이 없는 문서도 묶음을 잇는다.
2. 묶음의 발행 시각 전체가 `train-until` 이전이면 학습, 두 경계 사이면 검증, `valid-until` 이후면 시험. 경계에 걸치면 뺀다.
3. 경계를 주지 않으면 `--ratios`(기본 0.7/0.15/0.15)에 가깝게 서로 다른 시각 사이에서 정한다. 시각이 몇 개뿐이면 비율과 달라지거나 분할이 빌 수 있고 `limitations`에 남는다.
4. 사건 ID를 확인하지 않은 묶음은 뺀다. `--allow-unconfirmed-events`로 넣으면 한계가 기록된다.
5. `--seed`는 분할 안의 행 순서만 바꾼다.

**버전.** 처음 만든 결과를 저장한다. 같은 버전을 다시 출력하면 이후 정정과 무관하게 같은 바이트다. 조건을 바꾸면 새 버전 이름을 쓴다. 이후 이용이 거부된 문서가 들어 있으면 다시 출력하지 않는다.

## 7. 지표

`metrics --sample <id>`. 표본별로만 계산한다. 건수는 표본 전체, **비율은 검수를 완료한 문서만** 쓴다. 양성은 `DIRECT`다. 분모가 0이면 `계산 불가`다.

| 항목 | 뜻 |
| --- | --- |
| `candidate_stage.recall` | 사람이 확인한 직접 관련 쌍 중 자동 후보에 있던 비율 (#49 누락) |
| `identification_precision` | `MATCHED` 후보 중 검수자가 같은 종목으로 확인한 비율. `UNRELATED`는 틀린 것 |
| `rules.*.same_candidates` | 같은 후보에서 규칙의 직접 관련 정밀도·재현율. BERT 비교 기준 |
| `rules.*.final_feed` | 식별 성공 + `DIRECT` 예측으로 노출됐을 쌍의 정밀도·재현율. 후보 누락·식별 실패 포함 |

## 8. 다음 작업과 연결

| 상대 | 보내는 것 | 남은 일 |
| --- | --- | --- |
| #38 저장 | 테이블을 직접 읽음 (`source.py`) | 병합 후 실제 DB에서 `collect`·`reconcile` 확인. 열이 바뀌면 `COLUMNS`와 질의 수정 |
| #48 사전 | `documents[].dictionary_version` | DB 수집분은 #38에 저장 위치가 없어 비어 있음 |
| #49 탐색 | `candidate_details[].evidence`와 식별 | 결과를 위 JSON으로 내보내는 쪽 구현. 후보 순번은 정제본의 `company_candidates` 순서 |
| #50 판정 | `predictions`, `candidate_details[].canonical_name` | `rule_version`을 규칙이 바뀔 때마다 올릴 것. 예측 저장 테이블이 생기면 `source.py`에 읽기 추가 |

## 9. 운영과 한계

- **접근 제한**: DB에는 제목과 정제 문단이 있으므로 접속 계정을 제한한다. 도구가 만든 출력 폴더는 소유자 전용(0700)이고 `.gitignore`가 생기며 파일은 0600이다. 기존 폴더를 지정하면 폴더 권한과 Git 제외는 직접 확인한다. 감사 로그는 없다.
- **오류 메시지**: DB 오류는 종류만 출력한다. 서버 메시지에는 행 전체(기사 문단)나 접속 정보가 들어갈 수 있다.
- **백업**: 사람 정답은 다시 만들 수 없다. `pg_dump -d "$STOCK_REVIEW_DATABASE_URL" -n stock_review -Fc -f backup.dump`를 정기적으로 실행한다.
- 스키마를 바꿀 때의 마이그레이션 장치는 아직 없다. `migrate`는 이미 있는 테이블을 고치지 않는다.
- **테스트**: 저장소를 쓰는 테스트는 `TEST_DOCUMENT_POSTGRES=1`일 때만 임시 서버에서 실행된다. 현재 CI는 이 값을 켜지 않아 대부분 건너뛴다.
- 전재는 본문 해시가 같은 경우만 자동으로 묶는다. 조금 고친 전재와 같은 사건은 사람이 `event_group`으로 묶어야 한다.
- 검수자 간 일치도는 측정하지 않는다. 같은 대상의 두 번째 독립 답은 거부한다.
- 입력 전체를 메모리에 올려 계산한다. 로컬 서버의 합성 5,000문서에서 수집 7초, 검수 10,000건 가져오기 30초, 나머지 명령은 2초 안팎이었다. 가져오기는 검수마다 DB를 여러 번 오가므로 원격 DB에서는 더 걸린다. 훨씬 큰 규모는 확인하지 않았다.
