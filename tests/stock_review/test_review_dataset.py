"""Splits, leakage, sampling and metrics."""

import json

import pytest
from review_samples import SCENARIO, STOCKS, answer, article, doc_id, save

from app.stock_review import dataset, metrics, sampling
from app.stock_review.schemas import Bundle
from app.stock_review.store import ReviewError

CUTS = {"train_until": "2026-02-01T00:00:00Z", "valid_until": "2026-03-01T00:00:00Z"}


def load_scenario(store):
    bundle = Bundle.model_validate(json.loads(SCENARIO.read_text(encoding="utf-8")))
    store.ingest(bundle)
    store.import_reviews(bundle.reviews, [])


def where(rows) -> dict:
    return {int(row["meta"]["normalized_id"][-12:]): row["meta"]["split"] for row in rows}


def test_reprints_events_and_boundaries_never_cross_splits(store):
    load_scenario(store)
    rows, manifest = dataset.build(store.load(), dataset.SplitSpec(**CUTS))
    # 2 is a reprint of 1. 8 and 9 are one lawsuit on both sides of a cut. 10 has no event ID.
    assert where(rows) == {
        1: "train",
        3: "train",
        4: "validation",
        5: "validation",
        6: "test",
        7: "test",
    }
    assert manifest["excluded"] == {"duplicate_reprint": 1, "straddles_boundary": 2, "unconfirmed_event": 1}
    assert manifest["leaks"] == {"article": 0, "body_hash": 0, "event_group": 0}


def test_unconfirmed_events_need_an_explicit_choice_and_are_reported(store):
    load_scenario(store)
    rows, manifest = dataset.build(store.load(), dataset.SplitSpec(**CUTS, allow_unconfirmed_events=True))
    assert where(rows)[10] == "test"
    assert any("사건 ID를 확인하지 않은" in note for note in manifest["limitations"])


def test_a_reprint_or_new_version_joins_its_group_even_without_a_row(store):
    text = "예시전자가 증설을 발표했다."
    save(
        store,
        [
            article(1, text, day="2026-01-05", event="e1"),
            article(2, text, day="2026-03-05"),  # reprint, never reviewed
            article(3, "예시전자 채용 소식.", day="2026-01-07", event="e2", article_id=30),
            article(4, "예시전자 채용 소식 수정.", day="2026-03-07", event="e3", article_id=30, version=2),
        ],
        reviews=[answer(1), answer(3)],
    )
    rows, manifest = dataset.build(store.load(), dataset.SplitSpec(**CUTS))
    assert rows == []
    assert manifest["excluded"]["straddles_boundary"] == 2


def test_ratio_cuts_never_separate_equal_times(store):
    save(
        store,
        [article(n, f"예시전자 소식 {n}.", event=f"e{n}") for n in range(1, 11)],
        reviews=[answer(n) for n in range(1, 11)],
    )
    _, manifest = dataset.build(store.load(), dataset.SplitSpec(ratios=(0.5, 0.25, 0.25)))
    assert manifest["rows"] == {"train": 10, "validation": 0, "test": 0}


def test_ratio_cuts_follow_time_order(store):
    documents = [
        article(n, f"예시전자 소식 {n}.", day=f"2026-01-{n:02d}", event=f"e{n}") for n in range(1, 21)
    ]
    save(store, documents, reviews=[answer(n) for n in range(1, 21)])
    rows, manifest = dataset.build(store.load(), dataset.SplitSpec())
    assert manifest["rows"] == {"train": 14, "validation": 3, "test": 3}
    days = {s: [r["meta"]["published_at"] for r in rows if r["meta"]["split"] == s] for s in manifest["rows"]}
    assert max(days["train"]) < min(days["validation"]) <= max(days["validation"]) < min(days["test"])


def test_one_row_per_article_and_stock(store):
    twice = article(1, "예시전자와 예시전자 노조가 합의했다.", (("예시전자", 102), ("예시전자", 102)))
    disagreeing = article(2, "예시전자 협력사와 예시전자.", (("예시전자", 102), ("예시전자", 102)))
    updated_old = article(3, "예시전자 전망.", article_id=30)
    updated_new = article(4, "예시전자 전망 수정.", article_id=30, version=2)
    save(
        store,
        [twice, disagreeing, updated_old, updated_new],
        reviews=[
            answer(1),
            answer(1, index=1),
            answer(2),
            answer(2, "MENTION", index=1),
            answer(3),
            answer(4, "MENTION"),
        ],
    )
    rows, manifest = dataset.build(store.load(), dataset.SplitSpec(allow_unconfirmed_events=True))
    assert sorted((where([r]).popitem()[0], r["target"]) for r in rows) == [(1, "DIRECT"), (4, "MENTION")]
    assert manifest["excluded"] == {
        "conflicting_labels": 2,
        "duplicate_mention": 1,
        "superseded_article_version": 1,
    }


def test_reprints_with_different_answers_are_held(store):
    text = "예시전자가 증설을 발표했다."
    save(store, [article(1, text), article(2, text)], reviews=[answer(1), answer(2, "MENTION")])
    rows, manifest = dataset.build(store.load(), dataset.SplitSpec(allow_unconfirmed_events=True))
    assert rows == [] and manifest["excluded"] == {"conflicting_labels": 2}


def test_model_input_carries_no_answer_or_rule_information(store, fixtures):
    bundle = Bundle.model_validate(fixtures)
    store.ingest(bundle)
    store.import_reviews(bundle.reviews, [])
    rows, _ = dataset.build(store.load(), dataset.SplitSpec())
    assert len(rows) == 3
    for row in rows:
        assert set(row) == {"id", "input", "target", "meta"}
        assert set(row["input"]) == {"company_name", "title", "context", "mention"}
        mention = row["input"]["mention"]
        assert row["input"]["context"][mention["start"] : mention["end"]] == mention["text"]
        text = json.dumps(row, ensure_ascii=False)
        for forbidden in (
            "synthetic-signal",
            "rule-test-01",
            "predicted",
            "과거 사례와 비교",
            "공급 계약 당사자",
        ):
            assert forbidden not in text


def test_dataset_versions_are_frozen_and_revoked_text_is_not_written_again(store, tmp_path):
    save(store, [article(1)], reviews=[answer(1)])
    spec = dataset.SplitSpec(allow_unconfirmed_events=True)
    first = dataset.export(store, "v1", tmp_path / "v1", spec)
    save(store, [article(2, "예시전자 새 소식.")], reviews=[answer(2)])
    again = dataset.export(store, "v1", tmp_path / "again", spec)
    assert first["files"] == again["files"] and again["rows"]["train"] == 1
    assert dataset.export(store, "v2", tmp_path / "v2", spec)["rows"]["train"] == 2
    with pytest.raises(ReviewError, match="분할 조건"):
        dataset.export(store, "v1", tmp_path / "x", dataset.SplitSpec())
    store.permit("document", doc_id(1), False, "이용 허락 철회")
    with pytest.raises(ReviewError, match="이용이 거부"):
        dataset.export(store, "v1", tmp_path / "revoked", spec)


@pytest.mark.parametrize(
    "options",
    [
        {"train_until": "2026-01-01T00:00:00Z"},
        {"train_until": "어제", "valid_until": "내일"},
        {"train_until": "2026-01-01", "valid_until": "2026-02-01"},
        {"train_until": "2026-03-01T00:00:00Z", "valid_until": "2026-02-01T00:00:00Z"},
        {"ratios": (0.5, 0.5, 0.5)},
    ],
)
def test_invalid_split_conditions_are_refused(options):
    with pytest.raises(ReviewError):
        dataset.SplitSpec(**options)


def sample_set(store):
    save(
        store,
        [
            article(1, "예시전자 소식."),
            article(2, "회사 소식 없음.", ()),
            article(3, "가상엔솔 소식.", (("가상엔솔", 101),)),
            article(4, "예시전자 동명 소식.", (("예시전자", "AMBIGUOUS"),)),
            article(5, "예시전자 비교 소식."),
        ],
        [{"normalized_id": doc_id(5), "candidate_index": 0, "rule_version": "r", "predicted": "MENTION"}],
    )


def test_targeted_sample_covers_each_kind_and_is_fixed(store):
    sample_set(store)
    made = sampling.create(store, "t1", "TARGETED", 4, 3)
    assert {m["stratum"] for m in made["members"]} == {
        "no_candidates",
        "unresolved_identification",
        "alias",
        "predicted_mention",
    }
    save(store, [article(6, "새 소식.", ())])
    assert sampling.create(store, "t1", "TARGETED", 4, 3) == made
    with pytest.raises(ReviewError, match="다른 조건"):
        sampling.create(store, "t1", "TARGETED", 5, 3)


def test_random_sample_draws_from_every_article_once(store):
    sample_set(store)
    # A second normalization of article 1 must not give it a second chance to be drawn.
    save(store, [article(9, "예시전자 소식.", article_id=1, normalizer="norm-test-03")], reviews=[answer(9)])
    made = sampling.create(store, "r1", "RANDOM", 100, 7)
    members = {m["normalized_id"] for m in made["members"]}
    assert made["population"] == 5 and len(members) == 5
    assert doc_id(2) in members  # no candidates, still measurable
    order = [m["normalized_id"] for m in sampling.create(store, "r2", "RANDOM", 100, 7)["members"]]
    assert order == [m["normalized_id"] for m in made["members"]]


def test_unfinished_reviews_are_not_counted_as_negatives(store):
    sample_set(store)
    sampling.create(store, "r1", "RANDOM", 100, 1)
    report = metrics.measure(store, "r1")
    assert report["candidate_stage"]["recall"]["value"] == "계산 불가"
    assert report["identification_precision"]["value"] == "계산 불가"
    assert report["rules"]["r"]["final_feed"]["precision"]["value"] == "계산 불가"
    assert report["counts"]["unreviewed_candidates"] == 4
    assert any("비율에서 뺐다" in note for note in report["notes"])


def test_metrics_count_missed_companies_and_wrong_identification(store):
    text = "가상에너지솔루션과 모형모빌리티, 예시전자."
    save(
        store,
        [article(1, text, (("가상에너지솔루션", 103), ("예시전자", 102)))],
        [
            {"normalized_id": doc_id(1), "candidate_index": i, "rule_version": "r", "predicted": "DIRECT"}
            for i in range(2)
        ],
        [answer(1, verified_stock=STOCKS[101]), answer(1, "UNRELATED", index=1)],
        [{"review_id": "d1", "normalized_id": doc_id(1), "complete": True}],
    )
    assert store.load()[0].complete
    sampling.create(store, "r1", "RANDOM", 1, 0)
    report = metrics.measure(store, "r1")
    assert report["identification_precision"] == {"numerator": 0, "denominator": 2, "value": 0.0}
    rule = report["rules"]["r"]
    assert rule["same_candidates"]["precision"]["value"] == 0.5
    assert rule["final_feed"]["precision"] == {"numerator": 0, "denominator": 2, "value": 0.0}
    assert rule["final_feed"]["recall"]["value"] == 0.0
