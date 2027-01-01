"""Measure the rules against confirmed answers, one sample at a time.

Rates use only documents whose review is complete (missing companies checked, every candidate
confirmed). Counts cover the whole sample. DIRECT is the positive class.
"""

from collections import Counter

from . import sampling
from .state import Candidate, Document
from .store import Store


def ratio(numerator: int, denominator: int) -> dict:
    value = round(numerator / denominator, 4) if denominator else "계산 불가"
    return {"numerator": numerator, "denominator": denominator, "value": value}


def _key(candidate: Candidate):
    """The company a confirmed answer is about."""
    stock = candidate.review["stock"]
    return stock["stock_id"] if stock else candidate.key


def _truth(document: Document) -> tuple[dict, set]:
    labels = {}
    for candidate in document.candidates:
        labels.setdefault(_key(candidate), set()).add(candidate.review["label"])
    conflicting = {key for key, found in labels.items() if len(found) > 1}
    return {key: next(iter(found)) for key, found in labels.items() if key not in conflicting}, conflicting


def measure(store: Store, sample_id: str) -> dict:
    sample = sampling.describe(store, sample_id)
    documents = sampling.documents(store, sample_id)
    complete = [d for d in documents if d.complete]
    candidates = [c for d in documents for c in d.candidates]
    reviews = [c.review for c in candidates if c.review]

    counts = {
        "documents": len(documents),
        "complete_documents": len(complete),
        "documents_without_candidates": sum(
            not any(c.index is not None for c in d.candidates) for d in documents
        ),
        "automatic_candidates": sum(c.index is not None for c in candidates),
        "manual_additions": sum(c.index is None for c in candidates),
        "unreviewed_candidates": sum(c.review is None for c in candidates),
        "deferred": sum(r["decision"] == "DEFERRED" for r in reviews),
        "labels": dict(Counter(r["label"] for r in reviews if r["decision"] == "CONFIRMED")),
    }

    stage, identification, conflicts = Counter(), Counter(), 0
    truths = []
    for document in complete:
        truth, conflicting = _truth(document)
        conflicts += len(conflicting)
        truths.append((document, truth, conflicting))
        automatic = [c for c in document.candidates if c.index is not None]
        found = {_key(c) for c in automatic}
        direct = {key for key, label in truth.items() if label == "DIRECT"}
        stage.update(direct=len(direct), found=len(direct & found))
        for candidate in automatic:
            if candidate.stock:
                correct = (
                    candidate.stock["stock_id"] == _key(candidate)
                    and candidate.review["label"] != "UNRELATED"
                )
                identification.update(checked=1, correct=int(correct))

    rules = {}
    for version in sorted({v for c in candidates for v in c.predictions}):
        same, feed = Counter(), Counter()
        for document, truth, conflicting in truths:
            exposed = set()
            for candidate in document.candidates:
                if candidate.index is None:
                    continue
                if version not in candidate.predictions:
                    same["no_prediction"] += 1
                    continue
                predicted, label = candidate.predictions[version], candidate.review["label"]
                if predicted is None:
                    same["conflicting"] += 1
                    continue
                same["held"] += predicted == "DEFERRED"
                same["corrected"] += predicted not in ("DEFERRED", label)
                same["tp"] += predicted == label == "DIRECT"
                same["fp"] += predicted == "DIRECT" and label != "DIRECT"
                same["fn"] += predicted != "DIRECT" and label == "DIRECT"
                if predicted == "DIRECT" and candidate.stock:
                    exposed.add(candidate.stock["stock_id"])
            direct = {key for key, label in truth.items() if label == "DIRECT"}
            shown = exposed - conflicting
            feed.update(shown=len(shown), correct=len(shown & direct), direct=len(direct))
        rules[version] = {
            "no_prediction": same["no_prediction"],
            "conflicting_predictions": same["conflicting"],
            "held_predictions": same["held"],
            "corrected_predictions": same["corrected"],
            "same_candidates": {
                "precision": ratio(same["tp"], same["tp"] + same["fp"]),
                "recall": ratio(same["tp"], same["tp"] + same["fn"]),
            },
            "final_feed": {
                "precision": ratio(feed["correct"], feed["shown"]),
                "recall": ratio(feed["correct"], feed["direct"]),
            },
        }

    notes = []
    if sample["kind"] == "TARGETED":
        notes.append("오류를 찾으려고 고른 표본이라 전체 성능 추정에 쓰지 않는다")
    if len(complete) < len(documents):
        notes.append(f"검수를 마치지 않은 문서 {len(documents) - len(complete)}건은 비율에서 뺐다")
    return {
        "sample_id": sample_id,
        "kind": sample["kind"],
        "population": sample["population"],
        "counts": counts,
        "conflicting_answers": conflicts,
        "candidate_stage": {
            "missed_direct_pairs": stage["direct"] - stage["found"],
            "recall": ratio(stage["found"], stage["direct"]),
        },
        "identification_precision": ratio(identification["correct"], identification["checked"]),
        "rules": rules,
        "notes": notes,
    }
