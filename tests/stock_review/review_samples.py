"""Synthetic inputs only. Nothing here reads a real article or an application database."""

from pathlib import Path

from app.news.common import body_hash
from app.news.schemas import NewsParagraph
from app.stock_review.schemas import Bundle
from app.stock_review.store import Store

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures.json"
SCENARIO = HERE / "split_scenario.json"

STOCKS = {
    101: {"stock_id": 101, "symbol": "0001A0", "market": "KOSPI", "canonical_name": "가상에너지솔루션"},
    102: {"stock_id": 102, "symbol": "000205", "market": "KOSPI", "canonical_name": "예시전자"},
    103: {"stock_id": 103, "symbol": "000903", "market": "KOSDAQ", "canonical_name": "모형모빌리티"},
}


def doc_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def article(
    n: int,
    text: str = "예시전자가 실적을 발표했다.",
    candidates=(("예시전자", 102),),
    *,
    day: str = "2026-01-05",
    event: str | None = None,
    permitted: bool | None = True,
    article_id: int | None = None,
    version: int = 1,
    publisher: str = "가상일보",
    normalizer: str = "norm-test-02",
) -> dict:
    """One synthetic document. A candidate is (surface, stock_id or an identification status)."""
    block = {
        "kind": "paragraph",
        "section_path": [],
        "text": text,
        "locator": {"start": 0, "end": len(text)},
    }
    details = []
    for index, (_, found) in enumerate(candidates):
        identified = {"status": "MATCHED", **STOCKS[found]} if found in STOCKS else {"status": found}
        details.append({"candidate_index": index, **identified})
    return {
        "normalized_id": doc_id(n),
        "dictionary_version": "dict-test-01",
        "event_group": event,
        "permitted_for_training": permitted,
        "raw_input": {
            "title": f"합성 기사 {n}",
            "publisher": publisher,
            "url": f"https://example.invalid/{n}",
            "published_at": f"{day}T01:00:00Z",
            "content": text,
        },
        "result": {
            "schema_version": 1,
            "request_id": f"00000000-0000-4000-9000-{n:012d}",
            "normalizer_version": normalizer,
            "raw_ref": {
                "source": "PUBLISHER",
                "document_type": "NEWS",
                "document_id": str(article_id or n),
                "document_version": version,
            },
            "blocks": [block],
            "body_hash": body_hash([NewsParagraph.model_validate(block)]),
            "company_candidates": [
                {"name": name, "corp_code": None, "stock_code": None, "block_index": 0}
                for name, _ in candidates
            ],
            "disclosure": None,
        },
        "candidate_details": details,
    }


def answer(n: int, label: str | None = "DIRECT", *, index: int = 0, **extra) -> dict:
    return {
        "review_id": extra.pop("review_id", f"rv-{n}-{index}"),
        "normalized_id": doc_id(n),
        "candidate_index": index,
        "decision": "CONFIRMED" if label else "DEFERRED",
        "label": label,
        "reason": "합성 검수",
        **extra,
    }


def save(store: Store, documents=(), predictions=(), reviews=(), document_reviews=(), details=()) -> None:
    bundle = Bundle.model_validate(
        {
            "documents": list(documents),
            "candidate_details": list(details),
            "predictions": list(predictions),
            "reviews": list(reviews),
            "document_reviews": list(document_reviews),
        }
    )
    store.ingest(bundle)
    if bundle.reviews or bundle.document_reviews:
        store.import_reviews(bundle.reviews, bundle.document_reviews)
