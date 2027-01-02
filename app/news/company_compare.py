"""같은 정제 결과에서 기존 접미사 규칙과 사전 탐색을 대조한다. 읽기만 하며 아무것도 저장하지 않는다.

python -m app.news.company_compare --store <사전 폴더> <요청.json>   기사 한 건
python -m app.news.company_compare --store <사전 폴더> --jsonl       stdin의 기사 여러 건을 집계
"""

import argparse
import json
import os
import resource
import sys
import tracemalloc
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from statistics import quantiles
from time import perf_counter

from app.stock_dictionary import DictionaryError, DictionaryStore, fold

from .article import COMPANY, normalize_news
from .common import NormalizationError
from .company_matcher import MATCH_RULE, CompanyMatcher, MatcherCache, match_news
from .schemas import NewsRequest

TOP = 30


def compare(request: NewsRequest, matchers: MatcherCache) -> dict:
    result, matches = match_news(request, matchers)
    mentions = [
        {
            "candidate_index": mention.candidate_index,
            "block_index": mention.block_index,
            "start": mention.start,
            "end": mention.end,
            "surface": mention.surface,
            "outcome": mention.lookup.outcome,
            "stocks": [_stock(s) for s in mention.lookup.candidates],
            "unverified": [_stock(s) for s in mention.lookup.unverified],
        }
        for mention in matches.mentions
    ]
    return {
        "dictionary_version": matches.dictionary_version,
        "match_rule": matches.match_rule,
        "body_hash": result.body_hash,
        "baseline_candidates": [c.model_dump() for c in result.company_candidates],
        "candidates": [c.model_dump() for c in matches.candidates],
        "mentions": mentions,
    }


def _stock(stock) -> dict:
    return {
        "stock_id": stock.stock_id,
        "symbol": stock.symbol,
        "market": stock.market,
        "canonical_name": stock.canonical_name,
        "evidence": [
            {
                "surface": e.surface,
                "kind": e.kind,
                "valid_from": e.valid_from and e.valid_from.isoformat(),
                "valid_until": e.valid_until and e.valid_until.isoformat(),
                "source": e.source,
            }
            for e in stock.evidence
        ],
    }


def benchmark(lines: Iterable[str], store: DictionaryStore) -> dict:
    """lines의 각 줄은 v1 뉴스 input 객체다. 원문은 결과에 남기지 않고 이름과 수치만 낸다."""
    started = perf_counter()
    dictionary = store.open()
    loaded = perf_counter()
    matcher = CompanyMatcher(dictionary)
    built = perf_counter()
    tracemalloc.start()
    traced = CompanyMatcher(dictionary)  # 추적이 시간을 늘리므로 메모리는 따로 잰다
    memory = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    del traced

    times: dict[str, list[float]] = {"normalize": [], "baseline": [], "matcher": []}
    counts, failed, outcomes = Counter(), Counter(), Counter()
    only_baseline, only_matcher = Counter(), Counter()
    for number, line in enumerate(lines, start=1):
        try:
            request = NewsRequest.model_validate(_request(number, json.loads(line)))
            began = perf_counter()
            result = normalize_news(request)
            normalized = perf_counter() - began
            began = perf_counter()
            matches = matcher.match(result.blocks, published_at=request.input.published_at)
            matched = perf_counter() - began
        except NormalizationError as exc:
            failed[exc.code] += 1
            continue
        except (ValueError, RecursionError):
            failed["INVALID_INPUT"] += 1
            continue
        times["normalize"].append(normalized)
        times["matcher"].append(matched)

        began = perf_counter()
        suffix_names = [name for block in result.blocks for name in COMPANY.findall(block.text)]
        times["baseline"].append(perf_counter() - began)

        before = {fold(name).key: name for name in suffix_names}
        after = {m.lookup.key: m.surface for m in matches.mentions}
        counts["baseline_candidates"] += len(result.company_candidates)
        counts["matcher_candidates"] += len(matches.candidates)
        counts["matcher_mentions"] += len(matches.mentions)
        counts["pairs_both"] += len(before.keys() & after.keys())
        counts["pairs_baseline_only"] += len(before.keys() - after.keys())
        counts["pairs_matcher_only"] += len(after.keys() - before.keys())
        counts["articles_without_baseline"] += not before
        counts["articles_without_matcher"] += not matches.candidates
        outcomes.update(m.lookup.outcome for m in matches.mentions)
        only_baseline.update(before[key] for key in before.keys() - after.keys())
        only_matcher.update(after[key] for key in after.keys() - before.keys())

    return {
        "dictionary_version": dictionary.version,
        "match_rule": MATCH_RULE,
        "terms": len(dictionary.terms()),
        "skipped_terms": matcher.skipped_terms,
        "articles": len(times["matcher"]),
        "failed": dict(failed),
        "build": {
            "dictionary_load_ms": round((loaded - started) * 1000, 1),
            "matcher_build_ms": round((built - loaded) * 1000, 1),
            "matcher_memory_mb": round(memory / 1e6, 2),
        },
        "latency": {stage: _latency(values) for stage, values in times.items()},
        "counts": dict(counts),
        "outcomes": dict(outcomes),
        "top_baseline_only": only_baseline.most_common(TOP),
        "top_matcher_only": only_matcher.most_common(TOP),
        "peak_rss_mb": _peak_rss_mb(),
    }


def _request(number: int, article: dict) -> dict:
    return {
        "schema_version": 1,
        "request_id": "00000000-0000-4000-8000-000000000000",
        "normalizer_version": "norm-1",
        "raw_ref": {
            "document_type": "NEWS",
            "source": "PUBLISHER",
            "document_id": str(number),
            "document_version": 1,
        },
        "input": article,
    }


def _latency(seconds: list[float]) -> dict:
    if len(seconds) < 2:
        return {}
    cuts = quantiles(seconds, n=100, method="inclusive")
    return {
        "p50_ms": round(cuts[49] * 1000, 3),
        "p95_ms": round(cuts[94] * 1000, 3),
        "articles_per_second": round(len(seconds) / sum(seconds)),
    }


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1e6 if sys.platform == "darwin" else 1e3), 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.news.company_compare")
    parser.add_argument("--store", default=os.getenv("STOCK_DICTIONARY_DIR"), help="사전 저장 폴더")
    parser.add_argument("--jsonl", action="store_true", help="stdin의 뉴스 input을 한 줄씩 읽어 집계")
    parser.add_argument("request", nargs="?", type=Path, help="v1 뉴스 정규화 요청 JSON")
    args = parser.parse_args(argv)
    if not args.store:
        parser.error("--store 또는 STOCK_DICTIONARY_DIR이 필요합니다.")
    if args.jsonl == bool(args.request):
        parser.error("요청 JSON 파일과 --jsonl 중 하나를 지정합니다.")

    store = DictionaryStore(args.store)
    try:
        if args.jsonl:
            output = benchmark(sys.stdin, store)
        else:
            request = NewsRequest.model_validate_json(args.request.read_bytes())
            output = compare(request, MatcherCache(store))
    except (DictionaryError, NormalizationError) as exc:
        # 사전 준비 실패는 "후보 없음"이 아니라 실패로 끝낸다.
        print(json.dumps({"error": exc.code}), file=sys.stderr)
        return 1
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
