"""Join the append-only records into the current picture of each document.

Every other step (review files, sampling, metrics, datasets) reads this and never the tables.
"""

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

import psycopg

from .schemas import CandidateDetail, Span


@dataclass
class Candidate:
    key: str
    index: int | None  # None for a company the reviewer added
    surface: str
    block_index: int
    start: int | None = None
    end: int | None = None
    status: str | None = None
    stock: dict | None = None  # automatic identification, only for MATCHED
    conflicting_detail: bool = False
    predictions: dict = field(default_factory=dict)  # rule_version -> value, None if conflicting
    review: dict | None = None  # latest entry of the review history


@dataclass
class Document:
    normalized_id: str
    source: str
    document_id: str
    document_version: int
    normalizer_version: str
    body_hash: str
    dictionary_version: str | None
    publisher: str
    title: str
    published_at: datetime
    published_text: str
    collected_at: datetime
    blocks: list[str]
    event_group: str | None
    permitted: bool | None
    permission_basis: str | None
    document_review: dict | None
    candidates: list[Candidate]

    def candidate(self, key: str) -> Candidate | None:
        return next((item for item in self.candidates if item.key == key), None)

    @property
    def complete(self) -> bool:
        """Missing companies were checked and every candidate still has a confirmed answer."""
        return bool(
            self.document_review
            and self.document_review["complete"]
            and all(c.review and c.review["decision"] == "CONFIRMED" for c in self.candidates)
        )


def locate(text: str, surface: str) -> tuple[int | None, int | None]:
    """The position of a mention, only when it cannot be confused with another one."""
    start = text.find(surface)
    if start < 0 or text.find(surface, start + 1) >= 0:
        return None, None
    return start, start + len(surface)


def span_matches(span: Span, surface: str, block_index: int, text: str) -> bool:
    """Evidence of an automatic candidate must be that candidate's own name at that place."""
    return (span.surface, span.block_index) == (surface, block_index) and (
        span.start is None or text[span.start : span.end] == surface
    )


def _apply_details(candidate: Candidate, details: list[CandidateDetail], text: str) -> None:
    values = defaultdict(set)
    for detail in details:
        span = detail.evidence
        if span is not None:
            if not span_matches(span, candidate.surface, candidate.block_index, text):
                candidate.conflicting_detail = True
                continue
            if span.start is not None:
                values["span"].add((span.start, span.end))
        for name in ("status", "stock_id", "symbol", "market", "canonical_name"):
            if (value := getattr(detail, name)) is not None:
                values[name].add(value)
    # Fields are merged so that #49 positions and #37 matches may arrive separately and in any order.
    candidate.conflicting_detail |= any(len(found) > 1 for found in values.values())
    merged = {name: next(iter(found)) for name, found in values.items() if len(found) == 1}
    candidate.start, candidate.end = merged.get("span") or locate(text, candidate.surface)
    if candidate.conflicting_detail:
        return
    candidate.status = merged.get("status")
    if candidate.status == "MATCHED":
        names = ("stock_id", "symbol", "market", "canonical_name")
        candidate.stock = {name: merged.get(name) for name in names}


def _heads(rows) -> dict:
    """The entry of each history that no later entry replaced."""
    rows = list(rows)
    replaced = {row["supersedes"] for row in rows}
    return {
        (row["normalized_id"], row["target"] if "target" in row.keys() else None): dict(row)
        for row in rows
        if row["review_id"] not in replaced
    }


def load(db: psycopg.Connection, normalized_ids: list[str] | None = None) -> list[Document]:
    where, args = "", ()
    if normalized_ids is not None:
        where = "WHERE normalized_id = ANY(%s::text[])"
        args = (list(normalized_ids),)

    def rows(table: str, order: str):
        return db.execute(f"SELECT * FROM {table} {where} ORDER BY {order}", args)

    candidates, details = defaultdict(list), defaultdict(list)
    predictions = defaultdict(lambda: defaultdict(set))  # candidate -> rule_version -> values
    for row in rows("candidates", "normalized_id, candidate_index"):
        candidates[row["normalized_id"]].append(row)
    for row in rows("candidate_details", "normalized_id, candidate_index, digest"):
        key = (row["normalized_id"], row["candidate_index"])
        details[key].append(CandidateDetail.model_validate_json(json.dumps(row["detail"])))
    for row in rows("predictions", "normalized_id, candidate_index, rule_version"):
        key = (row["normalized_id"], row["candidate_index"])
        predictions[key][row["rule_version"]].add(row["predicted"])

    reviews = _heads(rows("reviews", "seq"))
    document_reviews = _heads(rows("document_reviews", "seq"))
    added = defaultdict(list)  # companies the reviewers added, per document
    for (identifier, target), review in sorted(reviews.items()):
        if target.startswith("manual:") and review["decision"] != "RETRACTED":
            added[identifier].append((target, review))

    latest = {}
    for row in db.execute("SELECT * FROM permissions ORDER BY seq"):
        latest[row["scope"], row["value"]] = row
    # A statement about one normalization is about the article, so it covers the others too.
    articles = defaultdict(list)
    refused = set()
    # Only the articles asked for: one review must not cost a read of every document.
    related = where and f"WHERE (source, document_id) IN (SELECT source, document_id FROM documents {where})"
    for row in db.execute(
        f"SELECT normalized_id, source, document_id, permitted FROM documents {related}", args
    ):
        key = (row["source"], row["document_id"])
        if record := latest.get(("document", row["normalized_id"])):
            articles[key].append(record)
        if row["permitted"] is False:
            refused.add(key)

    documents = []
    for row in rows("documents", 'published_at COLLATE "C", normalized_id COLLATE "C"'):
        identifier = row["normalized_id"]
        blocks = row["blocks"]

        items = []
        for found in candidates[identifier]:
            index = found["candidate_index"]
            item = Candidate(f"auto:{index}", index, found["surface"], found["block_index"])
            _apply_details(item, details[identifier, index], blocks[item.block_index])
            for rule_version, values in predictions.get((identifier, index), {}).items():
                item.predictions[rule_version] = next(iter(values)) if len(values) == 1 else None
            item.review = reviews.get((identifier, item.key))
            items.append(item)
        for target, review in added[identifier]:
            span = review["evidence"]
            position = span["block_index"], span["start"], span["end"]
            items.append(Candidate(target, None, span["surface"], *position, review=review))

        article = (row["source"], row["document_id"])
        scopes = ("publisher", row["publisher"]), ("source", row["source"])
        records = [*articles.get(article, []), *(latest[scope] for scope in scopes if scope in latest)]
        # Any refusal wins. No statement at all means unknown, which is not permission.
        if article in refused or any(not record["allowed"] for record in records):
            permitted, basis = False, None
        elif records:
            permitted, basis = True, records[0]["basis"]
        elif row["permitted"]:
            permitted, basis = True, "permitted_for_training input"
        else:
            permitted, basis = None, None

        document_review = document_reviews.get((identifier, None))
        documents.append(
            Document(
                identifier,
                row["source"],
                row["document_id"],
                row["document_version"],
                row["normalizer_version"],
                row["body_hash"],
                row["dictionary_version"],
                row["publisher"],
                row["title"],
                datetime.fromisoformat(row["published_at"]),
                row["published_at"],
                row["collected_at"],
                blocks,
                (document_review or {}).get("event_group") or row["event_group"],
                permitted,
                basis,
                document_review,
                items,
            )
        )
    return documents
