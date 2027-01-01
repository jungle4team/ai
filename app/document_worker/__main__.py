import argparse
import logging
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from app.stock_dictionary import DictionaryStore

from .consumer import consume
from .processor import Processor
from .publisher import kafka_sender, relay
from .stocks import StockLookup
from .store import Store, ai_dsn, export_keys


def required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"{name} 설정이 필요합니다.")
    return value


def main():
    load_dotenv(".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="뉴스·공시 정규화 워커")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="AI 정제 DB에 테이블 생성")
    export = commands.add_parser("export", help="모든 정제 버전의 원문 키를 UTF-8 CSV로 내보내기")
    export.add_argument("output", type=Path)
    publish = commands.add_parser("publish", help="해당 처리 경로의 미발행 이벤트 전송")
    publish.add_argument("mode", choices=("realtime", "backfill"))
    for command in ("consume", "replay"):
        worker = commands.add_parser(
            command, help="수집 이벤트 처리" if command == "consume" else "정규화 DLT 복구"
        )
        worker.add_argument("mode", choices=("realtime", "backfill"))
        worker.add_argument("--workers", type=int, choices=range(1, 4), default=3)
    args = parser.parse_args()
    dsn = ai_dsn(required("AI_DATABASE_URL"))
    if args.command == "migrate":
        sql = Path(__file__).with_name("001_documents.sql").read_text(encoding="utf-8")
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.execute(sql)
    elif args.command in ("consume", "replay"):
        servers = required("KAFKA_BOOTSTRAP_SERVERS")
        required("DART_ARCHIVE_ROOT")
        processor = Processor(
            required("CRAWLER_DATABASE_URL"),
            Store(dsn),
            StockLookup(DictionaryStore(required("STOCK_DICTIONARY_DIR"))),
            kafka_sender(servers),
        )
        consume(servers, args.mode, processor, args.workers, replay=args.command == "replay")
    elif args.command == "publish":
        relay(dsn, args.mode, kafka_sender(required("KAFKA_BOOTSTRAP_SERVERS")))
    elif args.command == "export":
        as_of, count = export_keys(dsn, args.output)
        print(f"scope=all_normalized_versions as_of={as_of.isoformat()} keys={count}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Never log raw events, connection strings or backend response bodies.
        raise SystemExit(f"worker stopped: {type(exc).__name__}") from None
