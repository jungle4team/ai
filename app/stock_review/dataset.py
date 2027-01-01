"""Turn confirmed answers into train, validation and test files.

Only a confirmed human label of an identified stock, in a document permitted for training,
becomes a row. Everything else is counted by reason and never turned into a negative.
"""

import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from .schemas import UNIQUE_EVENT
from .state import Candidate, Document
from .store import ReviewError, Store, canonical, digest, now, write_private

SPLITS = ("train", "validation", "test")


@dataclass(frozen=True)
class SplitSpec:
    """Cut by publication time. Give both cutoffs, or let the ratios choose them."""

    train_until: str | None = None
    valid_until: str | None = None
    ratios: tuple[float, float, float] = (0.7, 0.15, 0.15)
    seed: int = 0  # only orders rows inside a split
    allow_unconfirmed_events: bool = False

    def __post_init__(self):
        if (self.train_until is None) != (self.valid_until is None):
            raise ReviewError("train-until과 valid-until은 함께 지정해야 합니다")
        if self.train_until is not None:
            try:
                ordered = _instant(self.train_until) <= _instant(self.valid_until)
            except (ValueError, TypeError):
                raise ReviewError("분할 시각은 2026-01-01T00:00:00Z 형식이어야 합니다") from None
            if not ordered:
                raise ReviewError("train-until은 valid-until보다 늦을 수 없습니다")
        if len(self.ratios) != 3 or min(self.ratios) < 0 or abs(sum(self.ratios) - 1) > 1e-9:
            raise ReviewError("ratios는 합이 1인 세 값이어야 합니다")


def _instant(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("time zone required")
    return moment


@dataclass
class Pair:
    document: Document
    candidate: Candidate
    stock: dict
    company_name: str

    @property
    def label(self) -> str:
        return self.candidate.review["label"]


def _pair(document: Document, candidate: Candidate) -> Pair | str:
    """A usable article-stock answer, or the reason it is not one."""
    review = candidate.review
    failed = candidate.status == "LOOKUP_FAILED"
    if review is None:
        return "lookup_failed" if failed else "unreviewed"
    if review["decision"] != "CONFIRMED":
        return "deferred"
    stock = review["stock"]
    if stock is None:
        return "lookup_failed" if failed else "unidentified"
    name = stock["canonical_name"]
    if not name and candidate.stock and candidate.stock["stock_id"] == stock["stock_id"]:
        name = candidate.stock["canonical_name"]  # arrived after the review was written
    if not name:
        return "missing_company_name"
    if document.permitted is None:
        return "permission_unknown"
    if not document.permitted:
        return "not_permitted"
    return Pair(document, candidate, stock, name)


def confirmed_pairs(documents: list[Document]) -> tuple[list[Pair], Counter]:
    """One pair per article and stock, and one per identical reprint."""
    excluded = Counter()
    articles = defaultdict(list)
    for document in documents:
        for candidate in document.candidates:
            found = _pair(document, candidate)
            if isinstance(found, str):
                excluded[found] += 1
            else:
                articles[document.source, document.document_id, found.stock["stock_id"]].append(found)

    unique, contested = [], set()
    for key in sorted(articles):
        newest = max(p.document.document_version for p in articles[key])
        current = [p for p in articles[key] if p.document.document_version == newest]
        excluded["superseded_article_version"] += len(articles[key]) - len(current)
        if len({p.label for p in current}) > 1:
            excluded["conflicting_labels"] += len(current)
            contested |= {(p.document.body_hash, key[2]) for p in current}
            continue
        unique.append(max(current, key=lambda p: p.candidate.review["seq"]))
        excluded["duplicate_mention"] += len(current) - 1

    reprints = defaultdict(list)
    for pair in unique:
        reprints[pair.document.body_hash, pair.stock["stock_id"]].append(pair)
    result = []
    for key, same in sorted(reprints.items()):
        if key in contested or len({p.label for p in same}) > 1:
            excluded["conflicting_labels"] += len(same)
            continue
        result.append(min(same, key=lambda p: (p.document.published_at, p.document.normalized_id)))
        excluded["duplicate_reprint"] += len(same) - 1
    return result, +excluded


def group_documents(documents: list[Document]) -> dict[str, str]:
    """Versions of one article, identical bodies and one event are inseparable."""
    parent = {}

    def find(node):
        while parent.setdefault(node, node) != node:
            parent[node] = node = parent[parent[node]]
        return node

    for document in documents:
        keys = [("series", document.source, document.document_id), ("body", document.body_hash)]
        if document.event_group and document.event_group != UNIQUE_EVENT:
            keys.append(("event", document.event_group))
        for key in keys:
            parent[find(key)] = find(("document", document.normalized_id))

    members = defaultdict(list)
    for document in documents:
        members[find(("document", document.normalized_id))].append(document.normalized_id)
    return {i: f"g-{digest(sorted(ids))[:12]}" for ids in members.values() for i in ids}


def _cutoffs(groups: list[str], starts: dict, weights: Counter, ratios) -> tuple:
    """Cut only between different start times, at about the requested share of rows."""
    train_until = valid_until = previous = None
    seen, total = 0, sum(weights.values())
    for group in sorted(groups, key=lambda g: (starts[g], g)):
        start = starts[group]
        if previous is not None and start > previous:
            if train_until is None:
                if seen >= total * ratios[0] - 1e-9:
                    train_until = start
            elif valid_until is None and seen >= total * (ratios[0] + ratios[1]) - 1e-9:
                valid_until = start
        seen, previous = seen + weights[group], start
    return train_until, valid_until


def build(documents: list[Document], spec: SplitSpec) -> tuple[list[dict], dict]:
    pairs, excluded = confirmed_pairs(documents)
    group_of = group_documents(documents)
    starts, ends, confirmed = {}, {}, set()
    # The whole group counts, including members that give no row.
    for document in documents:
        group, moment = group_of[document.normalized_id], document.published_at
        starts[group] = min(starts.get(group, moment), moment)
        ends[group] = max(ends.get(group, moment), moment)
        if document.event_group:
            confirmed.add(group)

    weights = Counter(group_of[p.document.normalized_id] for p in pairs)
    eligible = [g for g in weights if spec.allow_unconfirmed_events or g in confirmed]
    if spec.train_until:
        train_until, valid_until = _instant(spec.train_until), _instant(spec.valid_until)
    else:
        counted = Counter({g: weights[g] for g in eligible})
        train_until, valid_until = _cutoffs(eligible, starts, counted, spec.ratios)

    split_of = {}
    for group in weights:
        if group not in eligible:
            split_of[group] = "unconfirmed_event"
        elif train_until is None or ends[group] < train_until:
            split_of[group] = "train"
        elif starts[group] >= train_until and (valid_until is None or ends[group] < valid_until):
            split_of[group] = "validation"
        elif valid_until is not None and starts[group] >= valid_until:
            split_of[group] = "test"
        else:
            split_of[group] = "straddles_boundary"

    rows = []
    for pair in pairs:
        document = pair.document
        group = group_of[document.normalized_id]
        if split_of[group] not in SPLITS:
            excluded[split_of[group]] += 1
            continue
        rows.append(_row(pair, split_of[group], group))
    rows.sort(key=lambda r: (SPLITS.index(r["meta"]["split"]), digest([spec.seed, r["id"]])))

    limitations = []
    empty = [s for s in SPLITS if not any(r["meta"]["split"] == s for r in rows)]
    if empty:
        limitations.append(f"비어 있는 분할: {', '.join(empty)}. 이 버전으로는 일반화 성능을 말할 수 없다")
    if spec.allow_unconfirmed_events:
        limitations.append("사건 ID를 확인하지 않은 문서도 분할했다. 같은 사건이 세트에 걸칠 수 있다")
    if excluded["unconfirmed_event"]:
        limitations.append("사건을 확인하지 않은 쌍은 제외했다. 검수 파일의 event_group을 채우면 포함된다")
    limitations.append("전재는 본문 해시가 같은 경우만 묶는다. 조금 고친 전재는 event_group으로 묶어야 한다")

    manifest = {
        "format_version": 1,
        "split": {
            **asdict(spec),
            "method": "published_at",
            "train_until": train_until and train_until.isoformat(),
            "valid_until": valid_until and valid_until.isoformat(),
        },
        "rows": {s: sum(r["meta"]["split"] == s for r in rows) for s in SPLITS},
        "labels": {s: dict(Counter(r["target"] for r in rows if r["meta"]["split"] == s)) for s in SPLITS},
        "total_labels": dict(Counter(r["target"] for r in rows)),
        "excluded": dict(sorted(excluded.items())),
        "groups": {s: len({r["meta"]["group_id"] for r in rows if r["meta"]["split"] == s}) for s in SPLITS},
        "leaks": _leaks(rows, documents),
        "limitations": limitations,
    }
    if any(manifest["leaks"].values()):
        raise ReviewError(f"분할 간 누출을 발견해 중단합니다: {manifest['leaks']}")
    return rows, manifest


def _leaks(rows: list[dict], documents: list[Document]) -> dict:
    """An independent check of the result, not relying on the grouping above."""
    by_id = {d.normalized_id: d for d in documents}
    keys = {
        "article": lambda d: (d.source, d.document_id),
        "body_hash": lambda d: d.body_hash,
        "event_group": lambda d: d.event_group if d.event_group != UNIQUE_EVENT else None,
    }
    leaks = {}
    for name, key in keys.items():
        seen = defaultdict(set)
        for row in rows:
            if (value := key(by_id[row["meta"]["normalized_id"]])) is not None:
                seen[value].add(row["meta"]["split"])
        leaks[name] = sum(len(splits) > 1 for splits in seen.values())
    return leaks


def _row(pair: Pair, split: str, group: str) -> dict:
    document, evidence = pair.document, pair.candidate.review["evidence"]
    index = evidence["block_index"]
    before = document.blocks[index - 1 : index] if index else []
    context = "\n".join([*before, *document.blocks[index : index + 2]])
    shift = len(before[0]) + 1 if before else 0
    start, end = evidence["start"], evidence["end"]
    return {
        "id": "p-"
        + digest([document.source, document.document_id, document.document_version, pair.stock["stock_id"]])[
            :16
        ],
        # Nothing about the rule, the reviewer or the reason may appear here.
        "input": {
            "company_name": pair.company_name,
            "title": document.title,
            "context": context,
            "mention": {
                "text": evidence["surface"],
                "start": None if start is None else start + shift,
                "end": None if end is None else end + shift,
            },
        },
        "target": pair.label,
        "meta": {
            "split": split,
            "group_id": group,
            "source": document.source,
            "document_id": document.document_id,
            "document_version": document.document_version,
            "normalized_id": document.normalized_id,
            "normalizer_version": document.normalizer_version,
            "dictionary_version": document.dictionary_version,
            "published_at": document.published_text,
            "stock_id": pair.stock["stock_id"],
            "symbol": pair.stock["symbol"],
            "market": pair.stock["market"],
            "review_id": pair.candidate.review["review_id"],
            "permission_basis": document.permission_basis,
        },
    }


def export(store: Store, version: str, output: Path, spec: SplitSpec) -> dict:
    """The first export of a version freezes it. Later exports write the same bytes."""
    params = canonical(asdict(spec))
    with store.transaction():
        existing = store.one("SELECT * FROM datasets WHERE version = %s", version)
        if existing:
            if canonical(existing["params"]) != params:
                raise ReviewError(f"데이터셋 {version}: 다른 분할 조건입니다. 새 버전 이름을 쓰세요")
            manifest = existing["manifest"]
            stored = store.all(
                "SELECT * FROM dataset_rows WHERE version = %s ORDER BY split, position", version
            )
            allowed = {d.normalized_id for d in store.load() if d.permitted}
            revoked = sorted({r["normalized_id"] for r in stored} - allowed)
            if revoked:
                raise ReviewError(
                    f"데이터셋 {version}: 이후 이용이 거부된 문서가 있어 다시 출력하지 않습니다: {revoked}"
                )
            rows = [r["record"] for r in stored]
        else:
            rows, manifest = build(store.load(), spec)
            manifest["dataset_version"] = version
            if not rows:
                # An empty version is not frozen, so the name stays free until there are answers.
                return {**manifest, "written": False}
            manifest["files"] = {
                f"{split}.jsonl": sha256(_lines(rows, split).encode()).hexdigest() for split in SPLITS
            }
            store.db.execute(
                "INSERT INTO datasets VALUES (%s, %s, %s, %s)", (version, params, canonical(manifest), now())
            )
            store.many(
                "INSERT INTO dataset_rows VALUES (%s, %s, %s, %s, %s)",
                [
                    (version, r["meta"]["split"], i, r["meta"]["normalized_id"], canonical(r))
                    for i, r in enumerate(rows)
                ],
            )
    for split in SPLITS:
        write_private(output / f"{split}.jsonl", _lines(rows, split))
    write_private(
        output / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
    )
    return {**manifest, "written": True}


def _lines(rows: list[dict], split: str) -> str:
    return "".join(canonical(r) + "\n" for r in rows if r["meta"]["split"] == split)
