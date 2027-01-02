# 뉴스·공시 분석

정제한 기사·공시를 한 건씩 분석해 `ai.document_analysis`에 남긴다. 정제 워커와 다른 프로세스라 분석이 늦거나 실패해도 원문 피드(`ai.briefing_documents_v1`)는 그대로다.

지금은 대상 선택, 선점, 저장 틀만 있고 분석기는 없다. 공시 분석기(#79)와 기사 분석기(#81)를 `app/analysis/__main__.py`의 `ANALYZERS`에 등록하면 `run`이 부른다.

## 실행

`AI_DATABASE_URL`은 [정제 워커](document-worker.md)와 같은 DB다. 워커의 `migrate`를 먼저 실행한다.

```sh
uv run python -m app.analysis migrate
uv run python -m app.analysis run --type DISCLOSURE --since 2027-01-01 --limit 100
```

`run`은 발행일이 `--since`부터인 최신 문서 중 아직 분석하지 않은 것을 새 글부터 `--limit`건까지 처리하고 `done`, `failed`, `skipped`(다른 실행이 맡음) 건수를 출력한다.

## 다시 실행할 때

| 그 문서의 상태 | 동작 |
| --- | --- |
| `DONE` | 다시 분석하지 않음 |
| `FAILED` | 다음 실행에서 다시 시도 |
| `RUNNING`, 5분 이내 | 다른 실행이 처리 중이라 건너뜀 |
| `RUNNING`, 5분 초과 | 멈춘 것으로 보고 다시 가져감. 뒤늦게 끝난 이전 실행의 결과는 버림 |
| 처음 포함 4번 시도함 | 더 하지 않음. 분석기 버전이 바뀌면 새로 분석 |
| 문서의 새 버전이 들어옴 | 새 버전을 분석 |
| 정제 규칙만 바뀌고 본문이 같음 | 다시 분석하지 않음 |

결과를 읽을 때는 `source`, `document_id`, `document_version`, `body_hash`로 정제본과 잇는다. `normalized_id`는 분석할 때 읽은 정제본이라 이후 정제본과 다를 수 있다. 실패 원인은 예외 종류만 `error_code`에 남긴다.

## 권한

`migrate`는 `ai` 스키마의 소유자가 실행한다. 분석을 다른 계정으로 실행하면 아래 권한을 준다. 백엔드 계정에는 이 표의 권한을 주지 않는다.

```sql
GRANT USAGE ON SCHEMA ai TO <분석 계정>;
GRANT SELECT ON ai.briefing_documents_v1, ai.normalized_documents TO <분석 계정>;
GRANT SELECT, INSERT, UPDATE ON ai.document_analysis TO <분석 계정>;
```
