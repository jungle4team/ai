# 뉴스·공시 정규화 워커 이슈와 PR

[이슈 #26](https://github.com/jungle4team/ai/issues/26)은 Kafka 워커 조립과 통합 검증을 담당한다. 선행 작업 다섯 개를 하위 이슈로 분리하고 각 이슈에 PR 하나를 연결했다.

| 순서 | 범위 | 담당 이슈 | PR | 작업 브랜치 | 선행 PR | 최초 분기점 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 원문 조회·정제 | [#31](https://github.com/jungle4team/ai/issues/31) | [#36](https://github.com/jungle4team/ai/pull/36) | `feat/document-version-input` | #28 이후 #29와 #30 모두 | `1c6226e` |
| 2 | 종목 대조 | [#32](https://github.com/jungle4team/ai/issues/32) | [#37](https://github.com/jungle4team/ai/pull/37) | `feat/document-stock-lookup` | #36 | `1e090f1` |
| 3 | DB 저장·백필 CSV | [#33](https://github.com/jungle4team/ai/issues/33) | [#38](https://github.com/jungle4team/ai/pull/38) | `feat/document-normalization-store` | #37 | `70a437e` |
| 4 | Outbox 발행 | [#34](https://github.com/jungle4team/ai/issues/34) | [#39](https://github.com/jungle4team/ai/pull/39) | `feat/document-outbox-publisher` | #38 | `8eef32c` |
| 5 | 재시도·DLT 복구 | [#35](https://github.com/jungle4team/ai/issues/35) | [#40](https://github.com/jungle4team/ai/pull/40) | `feat/document-failure-recovery` | #39 | `6e5fcc1` |
| 6 | Kafka 워커·통합 검증 | [#26](https://github.com/jungle4team/ai/issues/26) | [#41](https://github.com/jungle4team/ai/pull/41) | `feat/26-document-kafka-worker` | #40 | `6b436e1` |

**처음 설정한 base는 리뷰용이다.** #36은 `feat/15-16-document-normalization`을 기준으로 하고, #37~#41은 각각 직전 PR의 작업 브랜치를 기준으로 한다. 실제 병합 대상은 모두 `develop`이다.

## 단계별 범위와 검증 결과

### 1. [feat] 수집 이벤트가 가리키는 원문 버전을 읽고 뉴스·공시 정제 함수 호출

- **이슈 목표** 수집기 뷰에서 지정 버전과 수집 이력을 대조하고 같은 프로세스에서 정제한다. 공시 ZIP은 읽기 전용으로 연다.
- **완료 조건** 네 정상 사례의 전체 응답과 정규화 이벤트 필드가 계약과 일치한다. 누락된 버전으로 다른 버전을 읽지 않고 손상·지연을 구분한다.
- **PR 작업** `events.py`와 `source.py`에서 B의 DTO와 함수를 재사용한다. FastAPI 호환 경로는 유지한다.
- **검증** 원문 뷰와 합성 ZIP을 포함한 워커 테스트 8건 통과. [#28](https://github.com/jungle4team/ai/pull/28) 이후 [#29](https://github.com/jungle4team/ai/pull/29)와 [#30](https://github.com/jungle4team/ai/pull/30)이 모두 필요하다.

### 2. [feat] 뉴스·공시의 기업 후보를 백엔드 활성 종목과 대조

- **이슈 목표** 후보가 있으면 종목 코드 우선으로 검색하고 정확한 일치와 부분 일치, 상충과 통신 오류를 구분한다.
- **완료 조건** 코드의 선행 0과 기업 고유번호를 보존한다. 모호한 매핑에 식별자를 넣지 않고 장애를 미검색으로 저장하지 않는다.
- **PR 작업** `stocks.py`에 조회 페이지 경계, 응답 검증, 호출 상한과 지연 기록을 구현한다. 공통 종목 예시 파일은 #28과 동일하다.
- **검증** 공통 예시 8건을 포함한 종목 검색 테스트 21건 통과. 실제 종목 API는 HTTP 대역으로 대체했다.

### 3. [feat] 문서 버전별 정제본·대조 결과·완료 키·Outbox 저장과 CSV 추출

- **이슈 목표** 중복·동시 수신과 프로세스 중단에도 네 테이블의 결과를 일치시킨다. 수집기에 모든 완료 키를 제공한다.
- **완료 조건** 모드에 관계없이 정제 버전별 한 번만 기록한다. DB 커밋 전후 종료 후 재수신해도 누락이 없고 CSV에서 ID와 스냅샷 시점을 확인할 수 있다.
- **PR 작업** `001_documents.sql`, `store.py`, CLI의 `migrate`·`export`를 추가한다. 쓰기 트랜잭션은 정제와 API 응답 이후 시작한다.
- **검증** 격리 PostgreSQL에서 경합, 롤백, 프로세스 종료, 신규 버전, CSV를 포함한 저장 테스트 7건 통과.

### 4. [feat] 정규화 완료 Outbox를 모드별 Kafka 토픽에 발행

- **이슈 목표** 미발행 행을 읽어 수집 이벤트의 인과관계를 유지하고 Kafka 전송을 확인한다.
- **완료 조건** 전송 실패 시 미발행 상태로 남고 다음 시도에서 이벤트 ID가 바뀌지 않는다. 실시간과 과거 발행이 서로의 용량을 사용하지 않는다.
- **PR 작업** `publisher.py`와 `publish` 명령을 추가한다. 처리 경로별 세션 잠금, `acks=all` 전달 확인, 적체 건수 기록을 적용한다.
- **검증** Kafka 전달 오류와 확인 유실 후 재발행 테스트 2건 통과. 실제 브로커 검증은 6번에 포함한다.

### 5. [feat] 정규화 오류 재시도와 실패 토픽 격리·재처리

- **이슈 목표** 정제와 종목 대조를 연결하고 일시 장애만 재시도한다. 재시도 소진 후 원인과 원본 이벤트를 보존한다.
- **완료 조건** 1·2·4초 간격, 최대 4회 시도 및 더 긴 서버 대기 안내를 준수한다. 재처리 실패가 다시 같은 실패 토픽으로 돌아가지 않는다.
- **PR 작업** `processor.py`에서 완료 키 확인, 본문 근거 확인 결과 재사용, 과거 시점 판정과 v1 DLT 생성·검증을 구현한다.
- **검증** 합성 기사 100건과 공시 2건, 실패 예시 재처리, 백필 적체 중 실시간 용량 등 처리 테스트 11건 통과.

### 6. [feat] Kafka 정규화 워커 실행과 파티션별 커밋 및 후속 그룹 검증

- **이슈 목표** 기존 #26의 전체 완료 조건을 유지하고 앞선 다섯 구현을 독립 실행 프로세스로 연결한다.
- **완료 조건** 저장 또는 실패 토픽 확인 후에만 오프셋을 넘긴다. 청킹과 분석이 같은 이벤트를 독립 수신하고 초기 백필이 완료 키를 제외한다.
- **PR 작업** `consumer.py`와 `consume`·`replay` 명령, 설정 예시, [운영 절차와 통합 시험](document-worker.md)을 추가한다.
- **검증** 실제 격리 Kafka·PostgreSQL, 수집기의 읽기 뷰와 초기 등록기, 로컬 종목 API 대역으로 전체 207건 통과. 유료 모델 12건 제외. 기존 음성 API의 OpenAPI 작업 ID 중복 경고 한 건이 있다.

## 병합 절차

1. 기존 [#24](https://github.com/jungle4team/ai/pull/24)는 병합 없이 종료됐다. 기존 통합 브랜치의 `1c6226e`는 C 작업의 최초 분기점으로만 쓴다. #28 → (#29, #30) 순으로 두 파서까지 `develop`에 반영한다.
2. 이후 1번부터 한 단계씩 최신 `origin/develop`에 올린다. 리뷰 기준 브랜치에 바로 병합하지 않는다. 스쿼시 병합과 기준 변경 시 직전 브랜치의 **기존 커밋** 이후만 옮긴다. 예를 들어 1번은 `git rebase --onto origin/develop 1c6226e feat/document-version-input`, 1번 병합 후 2번은 `git rebase --onto origin/develop 1e090f1 feat/document-stock-lookup`이다. 각 단계마다 먼저 원격을 갱신하고 C 전용 작업 트리에서 실행한다.
3. 다음 PR의 base가 `develop`인지 확인하고 `git diff --stat origin/develop...HEAD`에서 해당 이슈 변경만 남았는지 확인한다. #28과 같은 종목 예시는 중복 추가하지 않는다. 공통 계약과 HTTP 서버는 선행 PR의 내용을 유지한다.
4. 각 단계에서 Ruff와 pytest를 통과한 뒤 순서대로 병합한다. 수집기는 기존 [#14](https://github.com/jungle4team/stock-news-crawler/pull/14) 대신 #18·#19·#20·#21을 기준으로 세션 D에서 연결한다.
