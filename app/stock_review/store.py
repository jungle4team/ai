"""Write side of the review store: the stock_review schema of a PostgreSQL database."""

import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from app.news.common import block_text, body_hash

from . import state
from .schemas import (
    Bundle,
    CandidateDetail,
    Document,
    DocumentReview,
    Prediction,
    Review,
    Span,
)

SCHEMA = Path(__file__).with_name("001_review.sql")
PARTS = frozenset({"documents", "candidate_details", "predictions"})
WRITE_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('stock_review', 0))"


class ReviewError(Exception):
    """Messages name records by ID and never quote article text."""

    def __init__(self, problems: list[str] | str):
        self.problems = [problems] if isinstance(problems, str) else problems
        super().__init__("\n".join(self.problems))


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value) -> str:
    return sha256(canonical(value).encode()).hexdigest()


def now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def private_dir(path: Path) -> None:
    """Article text lives here: owner-only, and ignored by Git when this tool made the folder."""
    if not path.exists():
        path.mkdir(parents=True, mode=0o700)
        (path / ".gitignore").write_text("*\n")


def write_private(path: Path, text: str) -> None:
    """Never replace a different file, so that a reviewer's edits cannot be overwritten."""
    private_dir(path.parent)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if path.read_text(encoding="utf-8") == text:
            return
        raise ReviewError(f"다른 내용의 파일이 이미 있습니다. 새 경로를 지정하세요: {path}") from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)


def migrate(dsn: str) -> None:
    """Create what is missing. Only this needs the right to create objects."""
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(WRITE_LOCK)
        conn.execute(SCHEMA.read_text(encoding="utf-8"))


class Store:
    def __init__(self, dsn: str):
        self.db = psycopg.connect(dsn, autocommit=True, connect_timeout=5, row_factory=dict_row)
        self.db.execute("SET search_path TO stock_review")
        self.db.execute("SET default_transaction_isolation TO 'read committed'")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self):
        """One writer at a time, because the checks below read before they write."""
        with self.db.transaction():
            # Each later statement sees what the previous writer committed.
            self.db.execute(WRITE_LOCK)
            yield

    @contextmanager
    def snapshot(self):
        """Several reads of the same moment. A write transaction already gives that."""
        if self.db.info.transaction_status != TransactionStatus.IDLE:
            yield
            return
        with self.db.transaction():
            self.db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield

    def one(self, sql: str, *args) -> dict | None:
        return self.db.execute(sql, args).fetchone()

    def all(self, sql: str, *args) -> list[dict]:
        return self.db.execute(sql, args).fetchall()

    def many(self, sql: str, rows: list[tuple]) -> None:
        with self.db.cursor() as cursor:
            cursor.executemany(sql, rows)

    def load(self, normalized_ids: list[str] | None = None) -> list[state.Document]:
        with self.snapshot():
            return state.load(self.db, normalized_ids)

    # File inputs: everything in one call is saved, or nothing is.

    def ingest(self, bundle: Bundle, parts: set[str] | None = None) -> dict:
        wanted = PARTS if parts is None else parts
        report = {"documents_added": 0, "documents_unchanged": 0, "details_added": 0, "predictions_added": 0}
        with self.transaction():
            problems = []
            for document in bundle.documents if "documents" in wanted else []:
                added, problem = self.add_document(document)
                if problem:
                    problems.append(problem)
                else:
                    report["documents_added" if added else "documents_unchanged"] += 1
            for records, add, part, counter in (
                (bundle.candidate_details, self.add_detail, "candidate_details", "details_added"),
                (bundle.predictions, self.add_prediction, "predictions", "predictions_added"),
            ):
                for record in records if part in wanted else []:
                    added, problem = add(record)
                    report[counter] += added
                    if problem:
                        problems.append(problem)
            if problems:
                raise ReviewError(problems)
        return report

    def import_reviews(self, reviews: list[Review], document_reviews: list[DocumentReview]) -> dict:
        report = {"reviews_added": 0, "document_reviews_added": 0, "duplicates_ignored": 0}
        with self.transaction():
            problems = []
            # Candidate answers first: "complete" depends on them.
            for records, add, counter in (
                (reviews, self._add_review, "reviews_added"),
                (document_reviews, self._add_document_review, "document_reviews_added"),
            ):
                for record in records:
                    try:
                        report[counter if add(record) else "duplicates_ignored"] += 1
                    except ReviewError as exc:
                        problems += exc.problems
            if problems:
                raise ReviewError(problems)
        return report

    # Single records. The caller holds the transaction.

    def add_document(self, document: Document) -> tuple[bool, str | None]:
        """Check the whole document first, so that a rejected one leaves nothing behind."""
        identifier, result = document.normalized_id, document.result
        texts = [block_text(block) for block in result.blocks]

        def rejected(why: str):
            return False, f"문서 {identifier}: {why}"

        if body_hash(result.blocks) != result.body_hash:
            return rejected("body_hash가 블록 본문과 다릅니다")
        for candidate in result.company_candidates:
            if candidate.block_index >= len(texts) or candidate.name not in texts[candidate.block_index]:
                return rejected("후보 표기를 근거 문단에서 찾을 수 없습니다")
        for detail in document.candidate_details:
            if detail.candidate_index >= len(result.company_candidates):
                return rejected(f"없는 후보 순번 {detail.candidate_index}")
            candidate = result.company_candidates[detail.candidate_index]
            if detail.evidence and not state.span_matches(
                detail.evidence, candidate.name, candidate.block_index, texts[candidate.block_index]
            ):
                return rejected(f"후보 {detail.candidate_index}의 근거 위치가 후보와 다릅니다")

        raw = document.raw_input
        content = {
            "source": result.raw_ref.source,
            "document_id": result.raw_ref.document_id,
            "document_version": result.raw_ref.document_version,
            "normalizer_version": result.normalizer_version,
            "body_hash": result.body_hash,
            "dictionary_version": document.dictionary_version,
            "event_group": document.event_group,
            "permitted": document.permitted_for_training,
            "publisher": raw.publisher,
            "title": raw.title,
            "published_at": raw.published_at,
            "blocks": canonical(texts),
        }
        fingerprint = digest(
            {**content, "candidates": [[c.name, c.block_index] for c in result.company_candidates]}
        )
        stored = self.one("SELECT digest FROM documents WHERE normalized_id = %s", identifier)
        if stored and stored["digest"] != fingerprint:
            return rejected("같은 normalized_id에 다른 내용이 있습니다")
        if not stored:
            key = [content[name] for name in ("source", "document_id", "document_version")]
            if self.one(
                "SELECT 1 FROM documents WHERE source = %s AND document_id = %s AND document_version = %s "
                "AND normalizer_version = %s",
                *key,
                result.normalizer_version,
            ):
                return rejected("같은 원문·정제 버전이 다른 normalized_id로 저장돼 있습니다")
            content |= {"normalized_id": identifier, "digest": fingerprint, "collected_at": now()}
            self.db.execute(
                f"INSERT INTO documents ({', '.join(content)}) VALUES ({', '.join(['%s'] * len(content))})",
                tuple(content.values()),
            )
            self.many(
                "INSERT INTO candidates VALUES (%s, %s, %s, %s)",
                [(identifier, i, c.name, c.block_index) for i, c in enumerate(result.company_candidates)],
            )
        for detail in document.candidate_details:
            self._insert_detail(identifier, detail)
        return not stored, None

    def _insert_detail(self, identifier: str, detail: CandidateDetail) -> int:
        data = detail.model_dump(mode="json", exclude={"normalized_id"})
        return self.db.execute(
            "INSERT INTO candidate_details VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (identifier, detail.candidate_index, digest(data), canonical(data), now()),
        ).rowcount

    def add_detail(self, detail) -> tuple[int, str | None]:
        identifier, index = detail.normalized_id, detail.candidate_index
        document = self.one("SELECT blocks FROM documents WHERE normalized_id = %s", identifier)
        if document:
            candidate = self.one(
                "SELECT surface, block_index FROM candidates "
                "WHERE normalized_id = %s AND candidate_index = %s",
                identifier,
                index,
            )
            if not candidate:
                return 0, f"후보 정보 {identifier}: 없는 후보 순번 {index}"
            text = document["blocks"][candidate["block_index"]]
            if detail.evidence and not state.span_matches(
                detail.evidence, candidate["surface"], candidate["block_index"], text
            ):
                return 0, f"후보 정보 {identifier}: 후보 {index}의 근거 위치가 후보와 다릅니다"
        return self._insert_detail(identifier, detail), None

    def add_prediction(self, prediction: Prediction) -> tuple[int, str | None]:
        identifier, index = prediction.normalized_id, prediction.candidate_index
        if self.one("SELECT 1 FROM documents WHERE normalized_id = %s", identifier) and not self.one(
            "SELECT 1 FROM candidates WHERE normalized_id = %s AND candidate_index = %s", identifier, index
        ):
            return 0, f"예측 {identifier}: 없는 후보 순번 {index}"
        # A prediction for a document not collected yet is kept under its key and joins it later.
        cursor = self.db.execute(
            "INSERT INTO predictions VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (
                identifier,
                index,
                prediction.rule_version,
                prediction.predicted,
                prediction.reason,
                prediction.predicted_at,
                now(),
            ),
        )
        return cursor.rowcount, None

    def _check_history(self, table: str, record, where: str, args: tuple) -> dict | None:
        """Return the entry being replaced. A stale or second answer is rejected, never merged."""
        head = self.one(
            f"SELECT * FROM {table} AS r WHERE {where} AND NOT EXISTS "
            f"(SELECT 1 FROM {table} AS n WHERE n.supersedes = r.review_id)",
            *args,
        )
        current = head["review_id"] if head else None
        if record.supersedes != current:
            raise ReviewError(
                f"검수 {record.review_id}: supersedes가 현재 검수와 다릅니다 (현재: {current or '없음'})"
            )
        return head

    def _duplicate(self, table: str, record_id: str, fingerprint: str) -> bool:
        stored = self.one(f"SELECT digest FROM {table} WHERE review_id = %s", record_id)
        if stored and stored["digest"] != fingerprint:
            raise ReviewError(f"검수 {record_id}: 같은 review_id를 다른 내용에 다시 쓸 수 없습니다")
        return bool(stored)

    def _add_review(self, review: Review) -> bool:
        fingerprint = digest(review.model_dump(mode="json", exclude={"review_id"}))
        if self._duplicate("reviews", review.review_id, fingerprint):
            return False
        found = self.load([review.normalized_id])
        if not found:
            raise ReviewError(f"검수 {review.review_id}: 수집되지 않은 문서 {review.normalized_id}")
        document = found[0]
        manual = review.candidate_index is None
        target = f"manual:{review.manual_candidate_id}" if manual else f"auto:{review.candidate_index}"
        candidate = document.candidate(target)
        if not manual and candidate is None:
            raise ReviewError(f"검수 {review.review_id}: 없는 후보 순번 {review.candidate_index}")
        head = self._check_history(
            "reviews", review, "normalized_id = %s AND target = %s", (review.normalized_id, target)
        )

        # Store a full snapshot of what was judged. Later re-identification or a new rule
        # cannot move this answer to another company.
        if review.decision == "RETRACTED" and head is None:
            raise ReviewError(f"검수 {review.review_id}: 취소할 추가 기업이 없습니다")
        if review.evidence:
            evidence = self._check_evidence(document, review.review_id, review.evidence)
        elif head:
            evidence = head["evidence"]
        elif manual:
            raise ReviewError(f"검수 {review.review_id}: 추가한 기업에는 근거(evidence)가 필요합니다")
        else:
            evidence = {
                "surface": candidate.surface,
                "block_index": candidate.block_index,
                "start": candidate.start,
                "end": candidate.end,
            }
        if review.verified_stock:
            stock = review.verified_stock.model_dump(mode="json")
        elif head and head["stock"]:
            stock = head["stock"]
        else:
            # Nothing was judged yet, so take the identification the reviewer sees now.
            stock = candidate.stock if candidate else None
        if manual and review.decision == "CONFIRMED" and stock is None:
            raise ReviewError(f"검수 {review.review_id}: 추가한 기업의 확정에는 verified_stock이 필요합니다")

        self.db.execute(
            "INSERT INTO reviews (review_id, normalized_id, target, decision, label, reason, reviewer, "
            "stock, evidence, supersedes, digest, recorded_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                review.review_id,
                review.normalized_id,
                target,
                review.decision,
                review.label,
                review.reason,
                review.reviewer,
                canonical(stock) if stock else None,
                canonical(evidence),
                review.supersedes,
                fingerprint,
                now(),
            ),
        )
        return True

    def _check_evidence(self, document: state.Document, review_id: str, span: Span) -> dict:
        if span.block_index >= len(document.blocks):
            raise ReviewError(f"검수 {review_id}: 없는 문단 {span.block_index}")
        text, start, end = document.blocks[span.block_index], span.start, span.end
        if start is None:
            start, end = state.locate(text, span.surface)
        if start is None or text[start:end] != span.surface:
            raise ReviewError(
                f"검수 {review_id}: 근거 표기를 문단에서 특정할 수 없습니다 (여러 번 나오면 start/end 지정)"
            )
        return {"surface": span.surface, "block_index": span.block_index, "start": start, "end": end}

    def _add_document_review(self, review: DocumentReview) -> bool:
        fingerprint = digest(review.model_dump(mode="json", exclude={"review_id"}))
        if self._duplicate("document_reviews", review.review_id, fingerprint):
            return False
        found = self.load([review.normalized_id])
        if not found:
            raise ReviewError(f"검수 {review.review_id}: 수집되지 않은 문서 {review.normalized_id}")
        head = self._check_history("document_reviews", review, "normalized_id = %s", (review.normalized_id,))
        complete = review.complete if review.complete is not None else bool(head and head["complete"])
        if review.complete and any(
            not c.review or c.review["decision"] != "CONFIRMED" for c in found[0].candidates
        ):
            raise ReviewError(f"검수 {review.review_id}: 확정하지 않은 후보가 있어 완료할 수 없습니다")
        self.db.execute(
            "INSERT INTO document_reviews (review_id, normalized_id, complete, event_group, note, reviewer, "
            "supersedes, digest, recorded_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                review.review_id,
                review.normalized_id,
                complete,
                review.event_group or (head["event_group"] if head else None),
                review.note,
                review.reviewer,
                review.supersedes,
                fingerprint,
                now(),
            ),
        )
        return True

    def matching(self, scope: str, value: str) -> int:
        """How many collected documents a permission applies to. Zero often means a typo."""
        column = {"document": "normalized_id", "publisher": "publisher", "source": "source"}[scope]
        return self.one(f"SELECT count(*) AS n FROM documents WHERE {column} = %s", value)["n"]

    def permit(self, scope: str, value: str, allowed: bool, basis: str) -> bool:
        if not basis.strip():
            raise ReviewError("이용 허용·거부에는 근거(basis)가 필요합니다")
        with self.transaction():
            last = self.one(
                "SELECT allowed, basis FROM permissions WHERE scope = %s AND value = %s "
                "ORDER BY seq DESC LIMIT 1",
                scope,
                value,
            )
            if last and (last["allowed"], last["basis"]) == (allowed, basis):
                return False
            self.db.execute(
                "INSERT INTO permissions (scope, value, allowed, basis, recorded_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (scope, value, allowed, basis, now()),
            )
        return True

    def pending(self) -> dict:
        """Records still waiting for a document, and collections to retry."""
        orphans = {}
        with self.snapshot():
            for table in ("predictions", "candidate_details"):
                orphans[table] = self.all(
                    f"""SELECT DISTINCT p.normalized_id, p.candidate_index FROM {table} AS p
                        LEFT JOIN candidates AS c USING (normalized_id, candidate_index)
                        WHERE c.normalized_id IS NULL ORDER BY 1, 2"""
                )
            retries = [
                {**row, "recorded_at": row["recorded_at"].isoformat()}
                for row in self.all("SELECT * FROM retries ORDER BY normalized_id")
            ]
        return {"unmatched": orphans, "retries": retries}
