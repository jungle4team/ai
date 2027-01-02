"""python -m app.stock_review — see docs/stock-review.md."""

import argparse
import json
import os
import sys
from pathlib import Path

import psycopg

from . import dataset, files, metrics, sampling, source
from .store import PARTS, ReviewError, Store, migrate, write_private

# Connection strings come from the environment so that passwords stay out of shell history.
STORE_DSN = "STOCK_REVIEW_DATABASE_URL"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.stock_review", description="기사–종목 검수 데이터")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("migrate", help="검수 DB에 stock_review 스키마와 테이블 생성")

    ingest = commands.add_parser("ingest", help="JSON 파일의 문서·후보·예측 수집")
    ingest.add_argument("file", type=Path)
    ingest.add_argument("--parts", default=",".join(sorted(PARTS)))

    collect = commands.add_parser("collect", help="정제 DB에서 증분 수집 (읽기 전용)")
    collect.add_argument("--backfill", action="store_true", help="처음부터 다시 읽기")
    collect.add_argument("--batch", type=int, default=200)
    collect.add_argument("--overlap-seconds", type=int, default=600)

    reconcile = commands.add_parser("reconcile", help="누락·대기 항목 확인")
    reconcile.add_argument("--source", action="store_true", help="정제 DB의 ID와 대조")
    reconcile.add_argument("--fix", action="store_true", help="--source에서 빠진 문서 수집")

    permit = commands.add_parser("permit", help="학습 이용 허용·거부 기록")
    scope = permit.add_mutually_exclusive_group(required=True)
    for name in ("document", "publisher", "source"):
        scope.add_argument(f"--{name}")
    answer = permit.add_mutually_exclusive_group(required=True)
    answer.add_argument("--allow", action="store_true")
    answer.add_argument("--deny", action="store_true")
    permit.add_argument("--basis", required=True)

    sample = commands.add_parser("sample", help="검수 표본 만들기")
    sample.add_argument("--id", required=True)
    sample.add_argument("--kind", required=True, choices=["random", "targeted"])
    sample.add_argument("--size", required=True, type=int)
    sample.add_argument("--seed", type=int, default=0)

    export = commands.add_parser("export-review", help="검수 파일 내보내기")
    chosen = export.add_mutually_exclusive_group(required=True)
    chosen.add_argument("--sample")
    chosen.add_argument("--document", action="append", help="normalized_id (정정할 때)")
    export.add_argument("--out", required=True, type=Path)
    export.add_argument("--show-predictions", action="store_true")

    load = commands.add_parser("import-reviews", help="검수 결과 가져오기")
    load.add_argument("file", type=Path)

    measure = commands.add_parser("metrics", help="표본별 지표")
    measure.add_argument("--sample", required=True)

    data = commands.add_parser("export-dataset", help="학습·검증·시험 파일 만들기")
    data.add_argument("--version", required=True)
    data.add_argument("--out", required=True, type=Path)
    data.add_argument("--train-until")
    data.add_argument("--valid-until")
    data.add_argument("--ratios", default="0.7,0.15,0.15")
    data.add_argument("--seed", type=int, default=0)
    data.add_argument("--allow-unconfirmed-events", action="store_true")
    return parser


def _environment(*names: str) -> list[str]:
    if missing := [name for name in names if not os.getenv(name)]:
        raise ReviewError(f"환경 변수가 필요합니다: {', '.join(missing)}")
    return [os.environ[name] for name in names]


def _from_source(args: argparse.Namespace, store: Store) -> dict:
    crawler = args.command == "collect" or args.fix
    names = ["STOCK_REVIEW_SOURCE_DSN", *(["STOCK_REVIEW_CRAWLER_DSN"] if crawler else [])]
    reader = source.PostgresSource(*_environment(*names))
    if args.command == "collect":
        return source.collect(
            store,
            reader,
            backfill=args.backfill,
            batch=args.batch,
            overlap_seconds=args.overlap_seconds,
        )
    return {**store.pending(), "source": source.reconcile(store, reader, fix=args.fix)}


def _run(args: argparse.Namespace, store: Store) -> dict:
    match args.command:
        case "ingest":
            parts = set(args.parts.split(","))
            if not parts <= PARTS:
                raise ReviewError(f"--parts는 {', '.join(sorted(PARTS))} 중에서 고릅니다")
            return store.ingest(files.load_bundle(args.file), parts)
        case "collect":
            return _from_source(args, store)
        case "reconcile":
            if args.fix and not args.source:
                raise ReviewError("--fix는 --source와 함께 씁니다")
            return _from_source(args, store) if args.source else store.pending()
        case "permit":
            name = next(n for n in ("document", "publisher", "source") if getattr(args, n) is not None)
            value = getattr(args, name)
            recorded = store.permit(name, value, args.allow, args.basis)
            return {"recorded": recorded, "matching_documents": store.matching(name, value)}
        case "sample":
            return sampling.create(store, args.id, args.kind.upper(), args.size, args.seed)
        case "export-review":
            if args.sample:
                documents = sampling.documents(store, args.sample)
            else:
                documents = store.load(args.document)
                if len(documents) != len(set(args.document)):
                    raise ReviewError("수집되지 않은 normalized_id가 있습니다")
            content = files.export_review(
                documents, sample_id=args.sample, show_predictions=args.show_predictions
            )
            write_private(args.out, json.dumps(content, ensure_ascii=False, indent=2))
            return {"documents": len(documents), "file": str(args.out)}
        case "import-reviews":
            return store.import_reviews(*files.load_reviews(args.file))
        case "metrics":
            return metrics.measure(store, args.sample)
        case "export-dataset":
            try:
                ratios = tuple(float(value) for value in args.ratios.split(","))
            except ValueError:
                raise ReviewError("ratios는 0.7,0.15,0.15 형식입니다") from None
            spec = dataset.SplitSpec(
                args.train_until, args.valid_until, ratios, args.seed, args.allow_unconfirmed_events
            )
            return dataset.export(store, args.version, args.out, spec)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        (dsn,) = _environment(STORE_DSN)
        if args.command == "migrate":
            migrate(dsn)
            result = {"migrated": True}
        else:
            store = Store(dsn)
            try:
                result = _run(args, store)
            finally:
                store.close()
    except ReviewError as exc:
        print("\n".join(exc.problems), file=sys.stderr)
        return 1
    except source.SourceUnavailable as exc:
        print(f"원본 DB를 읽지 못했습니다 ({exc}). 다시 실행하면 이어집니다", file=sys.stderr)
        return 2
    except psycopg.errors.UndefinedTable:
        print("검수 테이블이 없습니다. 먼저 python -m app.stock_review migrate를 실행하세요", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        # Server messages can quote whole rows (article text) and connection ones name hosts.
        print(f"검수 저장소 오류 ({type(exc).__name__})", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"파일을 처리하지 못했습니다: {exc.strerror} {exc.filename or ''}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
