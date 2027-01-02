import argparse
import logging
import os
from datetime import date
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from .runner import Analyzer, run
from .store import Store

# 문서 종류마다 분석기 하나. 공시는 #79, 기사는 #81에서 등록한다.
ANALYZERS: dict[str, Analyzer] = {}


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("1 이상이어야 합니다.")
    return number


def migrate(dsn: str) -> None:
    sql = Path(__file__).with_name("001_analysis.sql").read_text(encoding="utf-8")
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        if conn.execute("SELECT to_regclass('ai.briefing_documents_v1')").fetchone()[0] is None:
            raise SystemExit("정제 표가 없습니다. python -m app.document_worker migrate를 먼저 실행하세요.")
        conn.execute(sql)


def main(argv: list[str] | None = None) -> None:
    load_dotenv(".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="뉴스·공시 분석")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="분석 결과 표 생성")
    analyze = commands.add_parser("run", help="아직 분석하지 않은 문서를 분석")
    analyze.add_argument("--type", required=True, choices=("NEWS", "DISCLOSURE"), dest="document_type")
    analyze.add_argument("--since", required=True, type=date.fromisoformat, help="발행일 YYYY-MM-DD부터")
    analyze.add_argument("--limit", type=positive, default=100, help="이번에 분석할 최대 문서 수")
    args = parser.parse_args(argv)
    dsn = os.getenv("AI_DATABASE_URL", "").strip()
    if not dsn:
        raise SystemExit("AI_DATABASE_URL 설정이 필요합니다.")
    if args.command == "migrate":
        migrate(dsn)
        return
    if args.document_type not in ANALYZERS:
        raise SystemExit(f"{args.document_type} 분석기가 아직 없습니다.")
    counts = run(Store(dsn), ANALYZERS[args.document_type], args.document_type, args.since, args.limit)
    print(f"done={counts['DONE']} failed={counts['FAILED']} skipped={counts['SKIPPED']}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # 접속 문자열이나 본문이 로그에 남지 않게 종류만 적는다.
        raise SystemExit(f"analysis stopped: {type(exc).__name__}") from None
