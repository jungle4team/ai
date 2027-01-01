"""JSON files: inputs, and the review file a person fills in and imports back."""

import json
from pathlib import Path

from pydantic import ValidationError

from .schemas import Bundle, DocumentReview, Review
from .state import Document
from .store import ReviewError, digest

FILE_TYPE = "stock-review"
GUIDELINE = {
    "단위": "기사 하나와 종목 하나. 같은 종목이 여러 번 나오면 기사 전체를 보고 같은 라벨을 준다.",
    "DIRECT": "이 사건의 주체·당사자. 두 회사의 계약이면 둘 다. 예: '가상엔솔이 새 공장을 착공했다'",
    "INDIRECT": "당사자는 아니지만 본문에 구체적 영향·관계가 있다. 예: '납품사인 A사의 매출도 늘 전망이다'",
    "MENTION": "과거 사례 비교, 인용, 단순 나열. 예: '투자액은 예시전자의 지난해 사례와 비슷하다'",
    "UNRELATED": "동음이의어 등으로 그 상장사 이야기가 아님을 확인했다. 예: 과일 '사과'를 회사명으로 잡음",
    "DEFERRED": "판단 보류. decision에 쓰고 label은 비운다. 학습 정답이 되지 않는다.",
    "RETRACTED": "잘못 추가한 기업을 취소할 때 decision에 쓴다 (추가한 기업에만)",
    "작성": "판정한 항목만 review.decision을 CONFIRMED 또는 DEFERRED로 바꾸고 reason을 적는다.",
    "예측": "규칙 예측은 일부러 뺐다. 본문만 보고 판정한다.",
    "종목 수정": "식별이 틀렸거나 비어 있으면 verified_stock에 stock_id, symbol, market, canonical_name",
    "근거 수정": "표기나 위치가 틀렸으면 evidence에 surface, block_index (여러 번 나오면 start, end)",
    "누락 추가": "manual_additions에 {manual_candidate_id, surface, block_index, verified_stock, decision, "
    "label, reason}",
    "문서 완료": "빠진 회사까지 확인했으면 document_review.complete를 true. "
    "event_group에는 같은 사건에 공통 ID, 다른 기사와 겹치지 않으면 UNIQUE",
}


def _validate(model, data, where: str):
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        # Locations only: the rejected values may be article text.
        raise ReviewError(
            [
                f"{where} {'.'.join(map(str, error['loc']))}: {error['msg']}"
                for error in exc.errors(include_input=False, include_url=False)
            ]
        ) from None


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ReviewError(f"JSON 형식 오류 {path}: {exc.lineno}행 {exc.colno}열") from None
    if not isinstance(data, dict):
        raise ReviewError(f"JSON 객체가 아닙니다: {path}")
    return data


def load_bundle(path: Path) -> Bundle:
    return _validate(Bundle, _read(path), str(path))


def load_reviews(path: Path) -> tuple[list[Review], list[DocumentReview]]:
    """Accept a filled review file, or flat reviews as in the shared fixtures."""
    data = _read(path)
    if data.get("file_type") != FILE_TYPE:
        bundle = _validate(Bundle, data, str(path))
        if not (bundle.reviews or bundle.document_reviews):
            raise ReviewError(f"검수 항목이 없는 파일입니다: {path}")
        return bundle.reviews, bundle.document_reviews
    try:
        return _parse_review_file(data, str(path))
    except (KeyError, TypeError, AttributeError):
        raise ReviewError(f"검수 파일 구조가 바뀌었습니다: {path}") from None


def _filled(values: dict) -> dict:
    return {key: value for key, value in values.items() if value not in (None, "")}


def _identified(record: dict, prefix: str) -> dict:
    # The same answer gets the same ID, so importing a file twice adds nothing.
    if not record.get("review_id"):
        record["review_id"] = f"{prefix}-{digest(record)[:20]}"
    return record


def _parse_review_file(data: dict, where: str) -> tuple[list[Review], list[DocumentReview]]:
    reviews, document_reviews = [], []
    reviewer = data.get("reviewer")
    for document in data["documents"]:
        identifier = document["normalized_id"]
        base = _filled({"normalized_id": identifier, "reviewer": reviewer})
        answers = []
        for entry in document["candidates"]:
            answer = dict(entry["review"])
            if answer.get("decision") in (None, "", "PENDING"):
                touched = _filled({k: v for k, v in answer.items() if k not in ("decision", "supersedes")})
                if touched:
                    raise ReviewError(
                        f"문서 {identifier}: 내용을 적었으면 decision을 CONFIRMED 또는 DEFERRED로 바꾸세요"
                    )
                continue
            target = {k: entry[k] for k in ("candidate_index", "manual_candidate_id") if k in entry}
            answers.append({**base, **target, **_filled(answer)})
        for added in document.get("manual_additions", []):
            answer = _filled(added)
            span = {k: answer.pop(k) for k in ("surface", "block_index", "start", "end") if k in answer}
            answers.append({**base, "evidence": span, **answer})
        reviews += [_validate(Review, _identified(a, "rv"), f"{where} {identifier}") for a in answers]

        answer = _filled(document.get("document_review", {}))
        if answer.keys() - {"supersedes"}:  # a note alone is rejected rather than dropped
            record = _identified({**base, **answer}, "dr")
            document_reviews.append(_validate(DocumentReview, record, f"{where} {identifier}"))
    return reviews, document_reviews


def _candidate_entry(candidate, show_predictions: bool) -> dict:
    target = (
        {"candidate_index": candidate.index}
        if candidate.index is not None
        else {"manual_candidate_id": candidate.key.removeprefix("manual:")}
    )
    current = candidate.review and {
        key: candidate.review[key]
        for key in ("review_id", "decision", "label", "reason", "stock", "evidence", "reviewer")
    }
    entry = {
        **target,
        "surface": candidate.surface,
        "block_index": candidate.block_index,
        "start": candidate.start,
        "end": candidate.end,
        "identification": {
            "status": candidate.status,
            **(candidate.stock or {}),
            **({"conflicting_inputs": True} if candidate.conflicting_detail else {}),
        },
        "current_review": current,
        "review": {
            "decision": "PENDING",
            "label": None,
            "reason": "",
            "verified_stock": None,
            "evidence": None,
            "supersedes": candidate.review and candidate.review["review_id"],
        },
    }
    if show_predictions:
        entry["predictions"] = candidate.predictions
    return entry


def export_review(
    documents: list[Document], *, sample_id: str | None = None, show_predictions: bool = False
) -> dict:
    """Rule predictions are left out by default so that they do not steer the reviewer."""
    return {
        "file_type": FILE_TYPE,
        "sample_id": sample_id,
        "reviewer": "",
        "guideline": GUIDELINE,
        "documents": [
            {
                "normalized_id": d.normalized_id,
                "source": d.source,
                "document_id": d.document_id,
                "document_version": d.document_version,
                "publisher": d.publisher,
                "title": d.title,
                "published_at": d.published_text,
                "blocks": [{"block_index": i, "text": text} for i, text in enumerate(d.blocks)],
                "candidates": [_candidate_entry(c, show_predictions) for c in d.candidates],
                "manual_additions": [],
                "current_document_review": d.document_review
                and {k: d.document_review[k] for k in ("review_id", "complete", "event_group", "note")},
                "document_review": {
                    "complete": None,
                    "event_group": None,
                    "note": "",
                    "supersedes": d.document_review and d.document_review["review_id"],
                },
            }
            for d in documents
        ],
    }
