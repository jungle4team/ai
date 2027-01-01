import argparse
import logging
import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

from .publisher import kafka_sender, relay
from .store import export_keys


def main():
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="뉴스·공시 정규화 워커")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="AI 정제 DB에 테이블 생성")
    export = commands.add_parser("export", help="모든 정제 버전의 원문 키를 UTF-8 CSV로 내보내기")
    export.add_argument("output", type=Path)
    publish = commands.add_parser("publish", help="해당 처리 경로의 미발행 이벤트 전송")
    publish.add_argument("mode", choices=("realtime", "backfill"))
    args = parser.parse_args()
    dsn = os.environ["AI_DATABASE_URL"]
    if args.command == "migrate":
        sql = Path(__file__).with_name("001_documents.sql").read_text(encoding="utf-8")
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.execute(sql)
    elif args.command == "publish":
        relay(dsn, args.mode, kafka_sender(os.environ["KAFKA_BOOTSTRAP_SERVERS"]))
    elif args.command == "export":
        as_of, count = export_keys(dsn, args.output)
        print(f"scope=all_normalized_versions as_of={as_of.isoformat()} keys={count}")


if __name__ == "__main__":
    main()
