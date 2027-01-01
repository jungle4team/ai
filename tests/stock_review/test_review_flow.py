"""Collection, review history and recovery."""

import json
import stat
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from review_samples import FIXTURES, STOCKS, answer, article, doc_id, save

from app.stock_review import __main__ as cli
from app.stock_review import dataset, files
from app.stock_review.schemas import Bundle, Review
from app.stock_review.store import ReviewError, Store

TABLES = ("documents", "candidates", "candidate_details", "predictions", "reviews", "document_reviews")


def counts(store) -> dict:
    return {table: store.one(f"SELECT count(*) AS n FROM {table}")["n"] for table in TABLES}


def labels(rows) -> dict:
    return {row["meta"]["stock_id"]: row["target"] for row in rows}


def rows_of(store) -> list[dict]:
    return dataset.build(store.load(), dataset.SplitSpec(allow_unconfirmed_events=True))[0]


def test_command_line_flow_matches_the_expected_review(review_dsn, tmp_path, capsys, fixtures):
    def run(*args):
        assert cli.main([str(arg) for arg in args]) == 0
        return json.loads(capsys.readouterr().out)

    collected = run("ingest", FIXTURES, "--parts", "documents")
    assert collected["documents_added"] == 2
    before = run("export-dataset", "--version", "before", "--out", tmp_path / "before")
    assert before["written"] is False and sum(before["rows"].values()) == 0
    predicted = run("ingest", FIXTURES, "--parts", "predictions")
    run("sample", "--id", "random-1", "--kind", "random", "--size", "10", "--seed", "1")
    run("export-review", "--sample", "random-1", "--out", tmp_path / "review.json")
    assert run("import-reviews", FIXTURES)["reviews_added"] == 3
    measured = run("metrics", "--sample", "random-1")
    built = run("export-dataset", "--version", "v1", "--out", tmp_path / "v1")

    expected = fixtures["expected_review"]
    rule = measured["rules"]["rule-test-01"]
    assert {
        "document_count": measured["counts"]["documents"],
        "automatic_candidates": measured["counts"]["automatic_candidates"],
        "originally_empty_documents": measured["counts"]["documents_without_candidates"],
        "manual_additions": measured["counts"]["manual_additions"],
        "rule_predictions": predicted["predictions_added"],
        "corrected_predictions": rule["corrected_predictions"],
        "export_before_review": sum(before["rows"].values()),
        "approved_pairs": sum(built["rows"].values()),
        "labels": built["total_labels"],
    } == {key: value for key, value in expected.items() if key != "approved_pairs_after_ten_replays"}
    # The missed company counts against recall, the corrected comparison against precision.
    assert measured["candidate_stage"]["recall"]["value"] == 0.5
    assert rule["final_feed"]["precision"]["value"] == 0.5
    assert rule["final_feed"]["recall"]["value"] == 0.5


def test_ten_replays_give_the_same_rows_and_files(store, tmp_path, fixtures):
    bundle = Bundle.model_validate(fixtures)
    for attempt in range(10):
        store.ingest(bundle)
        store.import_reviews(bundle.reviews, bundle.document_reviews)
        dataset.export(store, "v1", tmp_path / "out", dataset.SplitSpec())
        if attempt == 0:
            first, written = counts(store), (tmp_path / "out" / "train.jsonl").read_bytes()
    assert counts(store) == first
    assert (tmp_path / "out" / "train.jsonl").read_bytes() == written
    assert len(rows_of(store)) == fixtures["expected_review"]["approved_pairs_after_ten_replays"]


def test_restart_after_an_interrupted_ingest_has_no_gaps_or_duplicates(review_dsn, monkeypatch, fixtures):
    bundle = Bundle.model_validate(fixtures)
    broken = Store(review_dsn)
    monkeypatch.setattr(broken, "add_prediction", lambda _: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        broken.ingest(bundle)
    broken.close()

    resumed = Store(review_dsn)
    assert counts(resumed)["documents"] == 0
    assert resumed.ingest(bundle)["documents_added"] == 2
    assert counts(resumed)["predictions"] == 2
    resumed.close()


def test_late_predictions_and_new_rules_keep_answers_and_old_predictions(store, fixtures):
    bundle = Bundle.model_validate(fixtures)
    # The second prediction arrives before its document, the reviews before any prediction.
    early = Bundle(predictions=bundle.predictions[1:])
    store.ingest(early)
    assert store.pending()["unmatched"]["predictions"] == [{"normalized_id": doc_id(1), "candidate_index": 1}]
    store.ingest(bundle, {"documents"})
    store.import_reviews(bundle.reviews, bundle.document_reviews)
    answers = [c.review for d in store.load() for c in d.candidates]

    store.ingest(bundle)
    changed = [
        p.model_copy(update={"rule_version": "rule-test-02", "predicted": "MENTION"})
        for p in bundle.predictions
    ]
    store.ingest(Bundle(predictions=changed))

    documents = store.load()
    assert documents[0].candidates[1].predictions == {"rule-test-01": "DIRECT", "rule-test-02": "MENTION"}
    assert [c.review for d in documents for c in d.candidates] == answers
    assert not store.pending()["unmatched"]["predictions"]


def test_two_values_for_one_rule_version_are_reported_not_chosen(store, fixtures):
    bundle = Bundle.model_validate(fixtures)
    store.ingest(bundle)
    store.ingest(Bundle(predictions=[bundle.predictions[0].model_copy(update={"predicted": "MENTION"})]))
    assert store.load()[0].candidates[0].predictions == {"rule-test-01": None}


def test_corrections_keep_history_and_released_datasets(store, tmp_path, fixtures):
    bundle = Bundle.model_validate(fixtures)
    store.ingest(bundle)
    store.import_reviews(bundle.reviews, bundle.document_reviews)
    dataset.export(store, "v1", tmp_path / "v1", dataset.SplitSpec())

    correction = answer(1, "INDIRECT", index=1, review_id="rv-2b", supersedes="rv-2")
    save(store, reviews=[correction])
    stale = answer(1, "DIRECT", index=1, review_id="rv-2c", supersedes="rv-2")
    second = answer(1, "DIRECT", index=1, review_id="rv-2d")
    for rejected in (stale, second):
        with pytest.raises(ReviewError, match="현재: rv-2b"):
            save(store, reviews=[rejected])
    # Replaying the original file does not undo the correction.
    store.import_reviews(bundle.reviews, bundle.document_reviews)

    history = store.db.execute("SELECT label FROM reviews WHERE target = 'auto:1' ORDER BY seq").fetchall()
    assert [row["label"] for row in history] == ["MENTION", "INDIRECT"]
    assert labels(rows_of(store))[102] == "INDIRECT"
    old = dataset.export(store, "v1", tmp_path / "again", dataset.SplitSpec())
    assert old["total_labels"] == {"DIRECT": 2, "MENTION": 1}
    assert (tmp_path / "again" / "train.jsonl").read_bytes() == (tmp_path / "v1" / "train.jsonl").read_bytes()


@pytest.mark.parametrize(
    "review",
    [
        answer(1, index=9, review_id="bad"),
        answer(7, review_id="bad"),
        answer(1, review_id="rv-1"),
        answer(1, review_id="bad", evidence={"surface": "예시전자", "block_index": 0}),
        answer(1, review_id="bad", evidence={"surface": "가상엔솔", "block_index": 0, "start": 1, "end": 5}),
        answer(1, review_id="bad", supersedes="nothing"),
    ],
    ids=["candidate", "document", "reused-id", "surface", "offset", "unknown-supersedes"],
)
def test_a_wrong_reference_rejects_the_whole_file(store, fixtures, review):
    store.ingest(Bundle.model_validate(fixtures))
    good = [fixtures["reviews"][0], {**review}]
    bundle = Bundle.model_validate({"reviews": good})
    with pytest.raises(ReviewError):
        store.import_reviews(bundle.reviews, [])
    assert counts(store)["reviews"] == 0


def test_wrong_documents_and_predictions_save_nothing(store):
    tampered = article(1)
    tampered["result"]["blocks"][0]["text"] = "예시전자가 계약을 해지했다."
    missing = article(2, candidates=(("없는회사", 102),))
    for bad in (tampered, missing):
        with pytest.raises(ReviewError):
            save(store, [article(3), bad])
    with pytest.raises(ReviewError, match="없는 후보 순번"):
        save(
            store,
            [article(3)],
            [{"normalized_id": doc_id(3), "candidate_index": 4, "rule_version": "r", "predicted": "DIRECT"}],
        )
    assert counts(store)["documents"] == 0


def test_the_same_id_cannot_carry_different_candidates(store):
    first = article(1, "예시전자와 모형모빌리티가 계약했다.", (("예시전자", 102), ("모형모빌리티", 103)))
    swapped = article(1, "예시전자와 모형모빌리티가 계약했다.", (("모형모빌리티", 103), ("예시전자", 102)))
    save(store, [first])
    with pytest.raises(ReviewError, match="다른 내용"):
        save(store, [swapped])


def test_reindexed_candidates_do_not_move_answers(store):
    text = "예시전자가 모형모빌리티의 과거 사례를 언급했다."
    old = article(1, text, (("예시전자", 102), ("모형모빌리티", 103)), article_id=7)
    new = article(
        2, text, (("모형모빌리티", 103), ("예시전자", 102)), article_id=7, normalizer="norm-test-03"
    )
    save(store, [old], reviews=[answer(1, "DIRECT", index=0), answer(1, "MENTION", index=1)])
    save(store, [new])

    renumbered = {d.normalized_id: d for d in store.load()}[doc_id(2)]
    assert [c.review for c in renumbered.candidates] == [None, None]
    assert labels(rows_of(store)) == {102: "DIRECT", 103: "MENTION"}


def test_a_later_identification_does_not_move_an_answer(store):
    unknown = article(1, candidates=(("예시전자", "NOT_FOUND"),))
    save(store, [unknown], reviews=[answer(1)])
    matched = article(1)
    save(store, [matched])  # #50 identifies the candidate after the review
    assert rows_of(store) == []
    save(store, reviews=[answer(1, review_id="fix", supersedes="rv-1-0", verified_stock=STOCKS[102])])
    assert labels(rows_of(store)) == {102: "DIRECT"}


def test_positions_and_identification_arrive_separately(store):
    document = article(1, candidates=(("예시전자", 102),))
    identification = document["candidate_details"]
    document["candidate_details"] = [
        {"candidate_index": 0, "evidence": {"surface": "예시전자", "block_index": 0, "start": 0, "end": 4}}
    ]
    save(store, [document])
    assert store.load()[0].candidates[0].stock is None
    save(store, [{**document, "candidate_details": identification}])
    candidate = store.load()[0].candidates[0]
    assert (candidate.start, candidate.end, candidate.stock["stock_id"]) == (0, 4, 102)

    conflicting = [{"candidate_index": 0, "status": "MATCHED", **STOCKS[103]}]
    save(store, [{**document, "candidate_details": conflicting}])
    candidate = store.load()[0].candidates[0]
    assert candidate.conflicting_detail and candidate.stock is None


def test_only_confirmed_identified_and_permitted_answers_are_exported(store):
    documents = [
        article(1, "예시전자 기사 일."),
        article(2, "예시전자 기사 이."),
        article(3, "예시전자 기사 삼.", (("예시전자", "NOT_FOUND"),)),
        article(4, "예시전자 기사 사.", (("예시전자", "AMBIGUOUS"),)),
        article(5, "예시전자 기사 오.", (("예시전자", "LOOKUP_FAILED"),)),
        article(6, "예시전자 기사 육.", permitted=None),
        article(7, "예시전자 기사 칠.", permitted=False),
    ]
    predictions = [
        {"normalized_id": doc_id(n), "candidate_index": 0, "rule_version": "r", "predicted": "DIRECT"}
        for n in range(1, 8)
    ]
    reviews = [answer(2, None), answer(3), answer(4), answer(6), answer(7)]
    save(store, documents, predictions, reviews)

    rows, manifest = dataset.build(store.load(), dataset.SplitSpec(allow_unconfirmed_events=True))
    assert rows == []
    assert manifest["excluded"] == {
        "deferred": 1,
        "lookup_failed": 1,
        "not_permitted": 1,
        "permission_unknown": 1,
        "unidentified": 2,
        "unreviewed": 1,
    }


def test_permission_needs_a_basis_and_any_refusal_wins(store):
    save(store, [article(1, permitted=None)], reviews=[answer(1)])
    assert store.load()[0].permitted is None
    with pytest.raises(ReviewError):
        store.permit("publisher", "가상일보", True, " ")
    store.permit("publisher", "가상일보", True, "합성 이용 허락")
    assert store.load()[0].permitted is True
    store.permit("source", "PUBLISHER", False, "출처 이용 중단")
    assert store.load()[0].permitted is False
    assert store.matching("publisher", "오타일보") == 0


@pytest.mark.parametrize("first_input", [True, False], ids=["refused-by-command", "refused-by-input"])
def test_a_refusal_covers_every_normalization_of_the_article(store, first_input):
    old = article(1, article_id=7, permitted=None if first_input else False)
    new = article(2, article_id=7, normalizer="norm-test-03", permitted=True)
    save(store, [old, new], reviews=[answer(2)])
    if first_input:
        store.permit("document", doc_id(1), False, "기사 삭제 요청")
    assert [d.permitted for d in store.load()] == [False, False]
    assert rows_of(store) == []
    assert store.load([doc_id(2)])[0].permitted is False


def test_confirming_again_after_identification_takes_the_current_stock(store):
    save(store, [article(1, candidates=(("예시전자", "NOT_FOUND"),))], reviews=[answer(1)])
    save(store, [], details=[{"normalized_id": doc_id(1), "candidate_index": 0, "status": "NOT_FOUND"}])
    document = article(2)
    save(store, [document], reviews=[answer(2, None)])
    again = answer(2, review_id="confirmed", supersedes="rv-2-0")
    save(store, reviews=[again])
    assert labels(rows_of(store)) == {102: "DIRECT"}

    unknown = article(3, "예시전자가 증설했다.", (("예시전자", None),))
    unknown["candidate_details"] = []
    save(store, [unknown], reviews=[answer(3)])
    save(
        store,
        details=[{"normalized_id": doc_id(3), "candidate_index": 0, "status": "MATCHED", **STOCKS[102]}],
    )
    save(store, reviews=[answer(3, review_id="after", supersedes="rv-3-0")])
    assert len(rows_of(store)) == 2


def test_history_cannot_be_edited_in_place(store):
    save(
        store,
        [article(1)],
        [{"normalized_id": doc_id(1), "candidate_index": 0, "rule_version": "r", "predicted": "DIRECT"}],
        [answer(1)],
        [{"review_id": "d1", "normalized_id": doc_id(1), "complete": True}],
    )
    # Even the owner of the tables is stopped by the triggers.
    for statement in (
        "UPDATE reviews SET label = 'MENTION'",
        "DELETE FROM reviews",
        "TRUNCATE reviews",
        "UPDATE document_reviews SET complete = false",
        "DELETE FROM predictions",
    ):
        with pytest.raises(psycopg.errors.RestrictViolation, match="append-only"):
            store.db.execute(statement)


def test_writers_take_turns_so_the_second_one_sees_the_first(store, review_dsn):
    save(store, [article(1)], reviews=[answer(1)])
    mine, theirs = (
        Review.model_validate(answer(1, "MENTION", review_id=name, supersedes="rv-1-0"))
        for name in ("first", "second")
    )
    other = Store(review_dsn)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with store.transaction():
                store._add_review(mine)
                waiting = pool.submit(other.import_reviews, [theirs], [])
                with pytest.raises(TimeoutError):
                    waiting.result(timeout=0.5)
            # It checked the history only after the first commit, so it is refused as stale.
            with pytest.raises(ReviewError, match="현재: first"):
                waiting.result(timeout=10)
    finally:
        other.close()


def test_review_file_round_trip(store, tmp_path):
    text = "예시전자가 모형모빌리티와 공급 계약을 맺었다."
    save(
        store,
        [article(1, text)],
        [{"normalized_id": doc_id(1), "candidate_index": 0, "rule_version": "r", "predicted": "MENTION"}],
    )
    exported = files.export_review(store.load())
    entry = exported["documents"][0]
    assert "predictions" not in entry["candidates"][0]  # hidden so that they do not steer the answer
    assert (
        "predictions"
        in files.export_review(store.load(), show_predictions=True)["documents"][0]["candidates"][0]
    )

    path = tmp_path / "review.json"

    def submit():
        path.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
        return store.import_reviews(*files.load_reviews(path))

    entry["candidates"][0]["review"]["label"] = "DIRECT"  # forgot to change PENDING
    with pytest.raises(ReviewError, match="decision"):
        submit()
    entry["candidates"][0]["review"].update(decision="CONFIRMED", reason="계약 당사자")
    entry["manual_additions"] = [
        {
            "manual_candidate_id": "manual-1",
            "surface": "모형모빌리티",
            "block_index": 0,
            "verified_stock": STOCKS[103],
            "decision": "CONFIRMED",
            "label": "DIRECT",
            "reason": "추출 누락",
        }
    ]
    entry["document_review"].update(complete=True, event_group="contract")
    assert submit() == {"reviews_added": 2, "document_reviews_added": 1, "duplicates_ignored": 0}
    assert submit() == {"reviews_added": 0, "document_reviews_added": 0, "duplicates_ignored": 3}

    document = store.load()[0]
    assert document.complete and document.event_group == "contract"
    assert [(c.key, c.index) for c in document.candidates] == [("auto:0", 0), ("manual:manual-1", None)]
    assert (document.candidates[1].start, document.candidates[1].end) == (6, 12)

    # A correction of the added company keeps its evidence and stock from the history.
    exported = files.export_review(store.load())
    added = exported["documents"][0]["candidates"][1]
    added["review"].update(decision="CONFIRMED", label="MENTION", reason="정정")
    assert submit()["reviews_added"] == 1
    corrected = store.load()[0].candidates[1].review
    assert (corrected["label"], corrected["stock"]["stock_id"]) == ("MENTION", 103)


def test_a_document_with_open_candidates_cannot_be_completed(store):
    save(store, [article(1)])
    with pytest.raises(ReviewError, match="완료할 수 없습니다"):
        save(store, document_reviews=[{"review_id": "d1", "normalized_id": doc_id(1), "complete": True}])


def test_written_files_are_owner_only_ignored_and_never_overwritten(store, tmp_path):
    save(store, [article(1)])
    out = tmp_path / "out" / "review.json"
    command = ["export-review", "--document", doc_id(1), "--out", str(out)]
    assert cli.main(command) == 0
    assert (out.parent / ".gitignore").read_text() == "*\n"
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    out.write_text("검수자가 작성 중", encoding="utf-8")
    assert cli.main(command) == 1
    assert out.read_text(encoding="utf-8") == "검수자가 작성 중"


def test_input_errors_do_not_print_article_text(review_dsn, tmp_path, capsys, fixtures):
    fixtures["documents"][0]["raw_input"]["published_at"] = "어제"
    fixtures["documents"][0]["raw_input"]["content"] = 12345
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(fixtures, ensure_ascii=False), encoding="utf-8")
    assert cli.main(["ingest", str(bad)]) == 1
    message = capsys.readouterr().err
    assert "raw_input.content" in message
    assert "어제" not in message and "12345" not in message


def test_tables_are_created_only_by_migrate_and_it_can_run_again(document_db, monkeypatch, capsys):
    monkeypatch.setenv("STOCK_REVIEW_DATABASE_URL", document_db)
    assert cli.main(["reconcile"]) == 1
    assert "migrate" in capsys.readouterr().err
    assert [cli.main(["migrate"]), cli.main(["migrate"]), cli.main(["reconcile"])] == [0, 0, 0]


@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        (None, "STOCK_REVIEW_DATABASE_URL"),
        ("host=/nonexistent dbname=x user=secretuser password=secretpassword", "OperationalError"),
    ],
    ids=["unset", "unreachable"],
)
def test_a_missing_review_database_is_reported_without_the_connection_string(
    monkeypatch, capsys, dsn, expected
):
    monkeypatch.delenv("STOCK_REVIEW_DATABASE_URL", raising=False)
    if dsn:
        monkeypatch.setenv("STOCK_REVIEW_DATABASE_URL", dsn)
    assert cli.main(["reconcile"]) == 1
    message = capsys.readouterr().err
    assert expected in message and "secret" not in message


def test_candidate_facts_arrive_on_their_own(store):
    """The DB path has no official name. #49 and #50 can add facts without resending documents."""
    document = article(1)
    document["candidate_details"] = [
        {"candidate_index": 0, "status": "MATCHED", "stock_id": 102, "symbol": "000205", "market": "KOSPI"}
    ]
    named = {"normalized_id": doc_id(1), "candidate_index": 0, "status": "MATCHED", **STOCKS[102]}
    save(store, [document], reviews=[answer(1)])
    built = dataset.build(store.load(), dataset.SplitSpec(allow_unconfirmed_events=True))
    assert built[1]["excluded"] == {"missing_company_name": 1}
    save(store, details=[named])
    assert rows_of(store)[0]["input"]["company_name"] == "예시전자"

    span = {"surface": "예시", "block_index": 0, "start": 0, "end": 2}
    for wrong in ({**named, "candidate_index": 3}, {**named, "evidence": span}):
        with pytest.raises(ReviewError):
            save(store, details=[wrong])
    save(store, details=[{**named, "normalized_id": doc_id(8)}])  # its document is not here yet
    assert store.pending()["unmatched"]["candidate_details"] == [
        {"normalized_id": doc_id(8), "candidate_index": 0}
    ]


def test_wrong_surface_and_mistaken_additions_are_corrected_with_history(store):
    text = "예시전자가 모형모빌리티에 납품한다."
    save(store, [article(1, text, (("예시", 102),))])
    evidence = {"surface": "예시전자", "block_index": 0}
    added = {
        "review_id": "m1",
        "normalized_id": doc_id(1),
        "manual_candidate_id": "manual-1",
        "decision": "CONFIRMED",
        "label": "DIRECT",
        "reason": "누락 추가",
        "evidence": {"surface": "모형모빌리티", "block_index": 0},
        "verified_stock": STOCKS[103],
    }
    save(store, reviews=[answer(1, evidence=evidence), added])
    assert {r["input"]["mention"]["text"] for r in rows_of(store)} == {"예시전자", "모형모빌리티"}

    withdrawn = {
        "review_id": "m2",
        "normalized_id": doc_id(1),
        "manual_candidate_id": "manual-1",
        "decision": "RETRACTED",
        "reason": "잘못 추가",
        "supersedes": "m1",
    }
    save(
        store,
        reviews=[withdrawn],
        document_reviews=[{"review_id": "d", "normalized_id": doc_id(1), "complete": True}],
    )
    assert [c.key for c in store.load()[0].candidates] == ["auto:0"]
    assert store.load()[0].complete
    assert store.one("SELECT count(*) AS n FROM reviews WHERE target = 'manual:manual-1'")["n"] == 2
    with pytest.raises(ReviewError, match="취소할"):
        save(
            store,
            reviews=[{**withdrawn, "review_id": "m3", "manual_candidate_id": "manual-9", "supersedes": None}],
        )
