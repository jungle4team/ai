# 뉴스 기업 탐색용 종목 사전 (#48)

기사에 쓰인 이름을 **가능한 종목 목록**으로 바꾸는 읽기 전용 사전이다. 종목 마스터의 주인은 백엔드이고, 이 사전은 `GET /api/stocks`와 검수한 별칭으로 만든 사본이다. 어느 회사인지, 기사와 관련 있는지는 판정하지 않는다.

```text
[갱신] 기사 처리와 따로 실행
  GET /api/stocks (두 시장, 두 번) ─┐
  검수 별칭 JSON                  ─┼─ 검증 ─ versions/dict-<해시>.json ─ active.json 교체
  직전 버전의 이름 이력           ─┘   └ 실패: active.json 그대로, last_refresh.json에 원인

[조회] API를 부르지 않는다
  store.open() ─ 버전 고정 ─ terms() / fold() / lookup(이름, on=날짜) / lookup_symbol(코드, on=날짜)
```

## 실행

저장 폴더는 `--store`나 `STOCK_DICTIONARY_DIR`로 지정한다. 저장소 밖의 폴더를 쓴다.

### 합성 데이터 (백엔드 불필요)

```sh
export STOCK_DICTIONARY_DIR=/tmp/jay-stock-dictionary
F=tests/stock_dictionary/synthetic.json
uv run python -m app.stock_dictionary refresh --pages $F --aliases $F --min-per-market 1 --observed-at 2026-12-30T00:00:00Z
uv run python -m app.stock_dictionary lookup 별빛 --on 2026-12-30      # MULTIPLE 102, 103
uv run python -m app.stock_dictionary lookup 가상운수 --on 2024-06-01  # SINGLE 103
uv run python -m app.stock_dictionary terms
uv run python -m app.stock_dictionary versions
uv run python -m app.stock_dictionary lookup 가상엔솔 --on 2026-12-30 --version <버전>
```

### 실패와 복구 재현

```sh
# 최소 건수 기본값(500)에 걸려 실패한다. 조회는 직전 버전으로 계속된다.
uv run python -m app.stock_dictionary refresh --pages $F --aliases $F
uv run python -m app.stock_dictionary status     # last_refresh.code = TOO_FEW_STOCKS
uv run python -m app.stock_dictionary rollback   # 직전 버전이 있을 때
uv run python -m app.stock_dictionary rollback --to <버전>
```

### 실제 백엔드

```sh
uv run python -m app.stock_dictionary --store <폴더> refresh --base-url http://localhost:8080 --aliases <별칭.json>
```

- 별칭이 없어도 `{"reviewed_aliases": []}` 파일을 넘긴다. 파일을 빠뜨려 별칭이 통째로 사라지는 것을 막는다.
- 예약 실행은 넣지 않았다. 백엔드 마스터 갱신(매일 07:00 KST, 재시도 08:30까지) 뒤에 돌리면 된다.
- 컨테이너에서는 저장 폴더를 볼륨에 둔다. 컨테이너 안에만 두면 재시작할 때 이력이 사라진다.

## 별칭 파일

```json
{"reviewed_aliases": [
  {"alias": "가상엔솔", "stock_id": 101, "symbol": "0001A0", "market": "KOSPI", "kind": "ALIAS",
   "valid_from": "2026-01-01", "valid_until": null, "source": "검수 근거", "reviewed": true}
]}
```

| 필드 | 규칙 |
| --- | --- |
| `kind` | `ALIAS` 또는 `FORMER_NAME` |
| `valid_from`, `valid_until` | KST 날짜. 시작 포함, 종료 제외. 모르면 `null`을 직접 적는다 |
| `reviewed` | `false`면 사전에 넣지 않는다 |
| `symbol`, `market` | 선택. **실제 자료에는 적는다.** `stock_id`는 백엔드 DB가 만든 값이라 환경마다 다를 수 있다. 적어 두면 다른 회사를 가리킬 때 갱신이 거부된다 |

형식 오류, 모르는 필드, 뒤집힌 기간, 한 글자 별칭, `symbol`·`market` 불일치는 갱신 전체를 보류한다. 목록에서 한 번도 본 적 없는 `stock_id`는 건너뛰고 보고서의 `unresolved_aliases`에 남긴다.

## 조회 규약

### 이름 정규화 (`name-key-1`)

공백을 모두 빼고 영문을 대문자로 맞춘다. 숫자, 선행 0, 기호(`&` `-` `.` 괄호)는 그대로다. 입력은 NFC여야 한다(정제 문단은 이미 NFC).

`fold(text)`는 키와 함께 원문 위치를 돌려주므로 #49는 같은 규칙으로 찾고 원문 범위를 복원할 수 있다.

```python
folded = fold("가상 에너지 솔루션이")
folded.key  # "가상에너지솔루션이"
folded.span(0, 8)  # (0, 10) → "가상 에너지 솔루션"
```

**#49가 정해야 할 것**

- 겹치는 이름: `예시전자`와 `예시전자우`는 둘 다 검색어다. `예시전자우가`에서 둘 다 걸리므로 긴 것 우선 여부를 탐색기가 정한다.
- 공백을 빼므로 단어를 건너 걸릴 수 있다. 원문 범위에 공백이 있는지 `span`으로 확인할 수 있다.
- 일반 명사와 같은 종목명은 거르지 않는다. ETF·리츠도 들어 있으니 필요하면 `stock_type`으로 거른다.

### #49: 버전 고정, 검색어 순회, 후보 조회

```python
from app.stock_dictionary import DictionaryStore, business_date, fold

store = DictionaryStore(directory)  # 워커에 하나
dictionary = store.open()  # 문서마다 한 번. 끝까지 이 객체만 쓴다
terms = dictionary.terms()  # 탐색기는 dictionary.version별로 만들어 재사용
folded = fold(block.text)
# 탐색기가 folded.key의 [i, j)를 찾았다면
start, end = folded.span(i, j)
result = dictionary.lookup(block.text[start:end], on=business_date(published_at))
```

`store.open()`은 같은 버전을 메모리에 두므로 문서마다 불러도 파일을 다시 읽지 않는다. 사전이 한 번도 만들어지지 않았으면 `NotReady`가 난다. 빈 결과로 처리하지 말고 재시도 대상으로 둔다.

### 워커: 기업 후보 대조

`app/document_worker/stocks.py`의 `StockLookup`이 사전으로 후보를 `MATCHED`·`AMBIGUOUS`·`NOT_FOUND`로 나눈다. 판정 기준은 [공통 계약](document-pipeline-v1/README.md)에 있다. 공시처럼 코드가 있으면 `lookup_symbol(code, on=날짜)`로 찾는다. 코드는 종목별 첫 이름을 확인하기 전에도 기간 제한 없이 인정한다. 그날부터는 기존 이름 구간의 관측일과 공백을 따른다. 코드와 이름이 서로 다른 종목을 가리키면 워커는 `AMBIGUOUS`로 보류한다.

- 갱신이 멈추면 새로 상장한 종목은 `NOT_FOUND`가 되고, 그 사이 사라진 종목은 계속 확정된다. 워커를 띄우기 전에 한 번 갱신하고 매일 갱신한다.

### #50: 결과 해석

| `result.outcome` | 뜻 |
| --- | --- |
| `EMPTY` | 그 날짜에 해당하는 종목 없음 |
| `SINGLE` | 확정 후보 하나 |
| `MULTIPLE` | 후보가 둘 이상. 미확정 후보가 섞여도 여기다. 먼저 나온 것을 고르지 않는다 |
| `UNVERIFIED` | 이름은 맞지만 그 날짜의 근거가 부족 |

`result.candidates`는 근거가 확인된 종목, `result.unverified`는 근거가 부족한 종목이다. 둘 다 `stock_id` 순서다. 후보의 `listed=False`는 이 버전을 만들 때 활성 목록에 없었다는 뜻이다.

| 근거 | 확정 | 미확정 | 제외 |
| --- | --- | --- | --- |
| 별칭 | 시작 ≤ d < 종료 (`ALIAS`의 종료 `null`은 열린 기간) | 시작이 `null`, 또는 `FORMER_NAME`의 종료가 `null` | 기간 밖 |
| 현재 정식명 | 아래 규칙에 따른 시작일부터 | 시작일 전 | 없음 |
| 바뀌었거나 사라진 정식명 | 아래 규칙에 따른 시작일 ~ 마지막 확인한 날 | 시작일 전, 마지막 확인과 없어진 것을 본 날 사이 | 없어진 것을 본 날부터 |
| 사라진 종목의 별칭 | 마지막 확인한 날까지 별칭 규칙 | 그 뒤부터 없어진 것을 본 날 전 | 없어진 것을 본 날부터 |

- 날짜는 사전이 **직접 본 날**이며 상장·개명 효력일이 아니다.
- 사전의 모든 이름 구간에서 가장 이른 `first_seen_on`을 B로 둔다. 정식명 시작일은 각 구간의 첫 확인일이다. 단, B에 처음 본 종목의 첫 이름은 B−365일부터 인정한다. B−366일은 미확정이다. 이후에 관측한 새 이름과 신규 상장 종목의 이름은 소급하지 않는다.
- 같은 종목에 검색 키가 다른 검수 `FORMER_NAME`이 있으면 해당 종료일(`valid_until`)부터만 소급할 수 있다. 여러 건이면 가장 늦은 종료일을 따르고, 하나라도 종료일이 없으면 소급하지 않는다. 코드 조회에는 이 제한이 없다.
- 사전 구축 전에 개명했거나 다른 회사가 코드를 재사용했다면 과거 문서에 잘못된 종목이 연결될 수 있다.
- 관측한 옛 이름과 같은 검수 `FORMER_NAME`이 있으면 검수 기록의 기간을 따른다.

### #51: 남길 값

```json
{"dictionary_version": "dict-a5050468c05fae6e", "stock_id": 101, "symbol": "0001A0",
 "market": "KOSPI", "canonical_name": "가상에너지솔루션"}
```

`dictionary_version`은 `dictionary.version`이다. `DictionaryStore.open(version)`으로 당시 사전을 다시 열 수 있다. 원문 표기와 위치는 #49의 근거에서 가져온다. DART 기업 고유번호는 이 사전에 없다.

## 갱신, 버전, 복구

```text
<store>/versions/dict-<해시>.json   한 번 쓰면 바꾸지 않는다. 지우지 않는다
<store>/active.json                 활성 버전과 직전 버전
<store>/last_refresh.json           마지막 갱신 결과
```

- 버전은 **내용의 해시**다. 종목, 이름 이력, 별칭, 정규화 규칙이 같으면 같은 버전이고 목록을 다시 확인한 시각은 `active.json`의 `checked_at`에만 남는다.
- 파일은 임시 파일에 다 쓴 뒤 이름을 바꾼다. 읽는 쪽은 옛 것이나 새 것 중 하나만 본다.
- 갱신과 복구는 잠금으로 한 번에 하나만 실행한다. 조회는 잠그지 않는다.

| 실패 코드 | 원인과 대응 |
| --- | --- |
| `UPSTREAM_UNAVAILABLE`, `UPSTREAM_ERROR`, `RATE_LIMITED` | 연결 실패, 5xx, 429. 페이지당 3번까지 시도한다. `Retry-After`가 10초를 넘으면 바로 포기한다 |
| `UPSTREAM_REJECTED`, `INVALID_RESPONSE` | 4xx, 형식이 다른 응답. API 계약을 확인한다 |
| `EMPTY_MARKET`, `TOO_FEW_STOCKS` | 한 시장이 비었거나 `--min-per-market`(기본 500)보다 적다 |
| `SUSPICIOUS_DROP` | 100개 이상이던 시장에서 10% 넘게 사라졌다. 실제 변화라면 `--max-drop-ratio`를 높인다 |
| `DUPLICATE_ROWS`, `UNSTABLE_SNAPSHOT` | 페이지 반복, 두 번 읽은 목록이 다름. 잠시 뒤 다시 실행한다 |
| `CONFLICTING_IDENTITY` | 같은 `stock_id`의 시장·코드가 달라졌다. 백엔드 DB를 새로 만들었다면 새 저장 폴더로 시작한다 |
| `INVALID_ALIASES`, `ALIAS_IDENTITY_MISMATCH` | 별칭 파일을 고친다 |
| `STALE_SNAPSHOT`, `REFRESH_IN_PROGRESS` | 활성 버전보다 과거 시각, 또는 다른 갱신이 실행 중 |

- **잘못된 내용이 공개됨**: `rollback`. 원인이 남아 있으면 다음 갱신이 다시 공개하므로 원본이나 별칭부터 고친다.
- **활성 파일 손상**: 조회는 직전 버전으로 대신하고 경고를 남긴다(사람이 되돌린 상태에서는 대신하지 않고 `CORRUPTED`). 갱신은 이력을 잃지 않도록 멈춘다. `rollback --to <정상 버전>` 뒤에 갱신하면 같은 내용은 파일이 다시 써진다.

## 한계

- API에 전체 건수와 스냅샷 토큰이 없다. 두 번 모두 똑같이 잘린 응답은 최소 건수와 급감 검사로만 걸러진다.
- 이름 이력은 저장 폴더에 쌓인다. 폴더가 다르면 처음 확인한 날이 달라 버전도 달라진다. 여러 워커는 같은 폴더를 공유한다.
- 코스닥→코스피 이전상장은 새 `stock_id`가 된다. 옛 ID의 별칭은 보고서 `aliases_on_delisted`에 나타나므로 새 ID로 옮긴다.
- 같은 코드를 다른 회사가 다시 쓰면 개명으로 보인다. 보고서의 `renamed`를 검토한다.
- 잠금과 파일 교체는 macOS·Linux의 로컬 파일 시스템을 전제한다.
