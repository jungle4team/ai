"""Choose documents to review. Documents, not candidates, so that missing companies can be found."""

from hashlib import sha256

from .state import Document
from .store import ReviewError, Store, now

KINDS = ("RANDOM", "TARGETED")
# Order of the round robin in a targeted sample.
STRATA = (
    "no_candidates",
    "unresolved_identification",
    "held_prediction",
    "alias",
    "predicted_mention",
    "predicted_direct",
)


def rank(seed: int, identifier: str) -> str:
    return sha256(f"{seed}:{identifier}".encode()).hexdigest()


def population(documents: list[Document]) -> list[Document]:
    """One entry per article: its newest version, then the latest collected normalization."""
    latest = {}
    for document in sorted(documents, key=lambda d: (d.document_version, d.collected_at, d.normalized_id)):
        latest[document.source, document.document_id] = document
    return list(latest.values())


def strata(document: Document) -> set[str]:
    found = set()
    if not any(c.index is not None for c in document.candidates):
        found.add("no_candidates")
    for candidate in document.candidates:
        values = candidate.predictions.values()
        if candidate.conflicting_detail or candidate.status in ("AMBIGUOUS", "NOT_FOUND", "LOOKUP_FAILED"):
            found.add("unresolved_identification")
        if None in values or "DEFERRED" in values:
            found.add("held_prediction")
        name = (candidate.stock or {}).get("canonical_name")
        if name and name != candidate.surface:
            found.add("alias")
        if "MENTION" in values:
            found.add("predicted_mention")
        if "DIRECT" in values:
            found.add("predicted_direct")
    return found


def select(documents: list[Document], kind: str, size: int, seed: int) -> list[tuple[str, str]]:
    pool = sorted(population(documents), key=lambda d: rank(seed, d.normalized_id))
    if kind == "RANDOM":
        # From everything, reviewed or not: leaving any out would bias the estimate.
        return [(d.normalized_id, "random") for d in pool[:size]]
    pool = [d for d in pool if not d.complete]
    queues = {name: [d.normalized_id for d in pool if name in strata(d)] for name in STRATA}
    chosen = {}
    while len(chosen) < size and any(queues.values()):
        for name, queue in queues.items():
            while queue and queue[0] in chosen:
                queue.pop(0)
            if queue and len(chosen) < size:
                chosen[queue.pop(0)] = name
    return list(chosen.items())


def create(store: Store, sample_id: str, kind: str, size: int, seed: int) -> dict:
    """A sample is fixed when created. The same request returns it unchanged."""
    if kind not in KINDS or size < 1:
        raise ReviewError("표본 종류는 random 또는 targeted, 크기는 1 이상이어야 합니다")
    with store.transaction():
        existing = store.one("SELECT * FROM samples WHERE sample_id = %s", sample_id)
        if existing:
            if (existing["kind"], existing["size"], existing["seed"]) != (kind, size, seed):
                raise ReviewError(f"표본 {sample_id}: 이미 다른 조건으로 만들었습니다")
        else:
            documents = store.load()
            members = select(documents, kind, size, seed)
            if not members:
                raise ReviewError("표본으로 뽑을 문서가 없습니다")
            store.db.execute(
                "INSERT INTO samples VALUES (%s, %s, %s, %s, %s, %s)",
                (sample_id, kind, size, seed, len(population(documents)), now()),
            )
            store.many(
                "INSERT INTO sample_members VALUES (%s, %s, %s, %s)",
                [(sample_id, i, identifier, stratum) for i, (identifier, stratum) in enumerate(members)],
            )
    return describe(store, sample_id)


def describe(store: Store, sample_id: str) -> dict:
    sample = store.one("SELECT * FROM samples WHERE sample_id = %s", sample_id)
    if not sample:
        raise ReviewError(f"없는 표본: {sample_id}")
    members = store.all(
        "SELECT normalized_id, stratum FROM sample_members WHERE sample_id = %s ORDER BY position",
        sample_id,
    )
    return {
        "sample_id": sample_id,
        "kind": sample["kind"],
        "seed": sample["seed"],
        "population": sample["population"],
        "size": len(members),
        "members": members,
    }


def documents(store: Store, sample_id: str) -> list[Document]:
    order = [m["normalized_id"] for m in describe(store, sample_id)["members"]]
    loaded = {d.normalized_id: d for d in store.load(order)}
    return [loaded[identifier] for identifier in order]
