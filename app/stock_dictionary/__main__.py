"""python -m app.stock_dictionary --store <폴더> <명령>. 사용법은 docs/stock-dictionary.md."""

import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from .build import Policy
from .errors import DictionaryError
from .refresh import refresh
from .store import DictionaryStore
from .text import business_date


def _file_client(path: Path) -> httpx.Client:
    """백엔드 없이 확인할 때 쓰는 대역. 파일의 market_pages에 적힌 요청에만 답한다."""
    try:
        pages = {
            (p["request"]["market"], p["request"]["limit"], p["request"]["offset"]): p["response"]
            for p in json.loads(path.read_text(encoding="utf-8"))["market_pages"]
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DictionaryError("INVALID_ARGUMENT", f"합성 응답 파일을 읽을 수 없습니다: {path.name}") from exc

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        key = (params["market"], int(params["limit"]), int(params["offset"]))
        return httpx.Response(200, json=pages[key]) if key in pages else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://synthetic.invalid")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.stock_dictionary")
    parser.add_argument("--store", default=os.getenv("STOCK_DICTIONARY_DIR"), help="사전 저장 폴더")
    commands = parser.add_subparsers(dest="command", required=True)

    update = commands.add_parser("refresh", help="목록을 읽어 새 버전을 만든다")
    source = update.add_mutually_exclusive_group(required=True)
    source.add_argument("--base-url", help="백엔드 주소. 예: http://localhost:8080")
    source.add_argument("--pages", type=Path, help="합성 응답 파일(실제 API를 부르지 않음)")
    update.add_argument("--aliases", type=Path, required=True, help="검수 별칭 JSON")
    update.add_argument("--observed-at", type=datetime.fromisoformat, help="--pages 전용")
    update.add_argument("--min-per-market", type=int, default=Policy.min_per_market)
    update.add_argument("--max-drop-ratio", type=float, default=Policy.max_drop_ratio)

    commands.add_parser("status", help="활성 버전과 마지막 갱신 결과")
    commands.add_parser("versions", help="저장된 버전 목록")
    for name, help_text in (("lookup", "이름·별칭 조회"), ("terms", "검색어 전체")):
        command = commands.add_parser(name, help=help_text)
        if name == "lookup":
            command.add_argument("query")
            command.add_argument("--on", type=date.fromisoformat, help="기사 발행일(KST). 생략하면 오늘")
        command.add_argument("--version")
    back = commands.add_parser("rollback", help="직전 버전이나 지정 버전을 다시 활성화")
    back.add_argument("--to")
    return parser


def _run(args: argparse.Namespace) -> tuple[dict, int]:
    store = DictionaryStore(args.store)
    if args.command == "refresh":
        if args.observed_at and not args.pages:
            raise DictionaryError("INVALID_ARGUMENT", "--observed-at은 합성 자료에만 씁니다.")
        if args.observed_at and args.observed_at.tzinfo is None:
            raise DictionaryError("INVALID_ARGUMENT", "--observed-at에는 시간대가 필요합니다.")
        client = _file_client(args.pages) if args.pages else httpx.Client(base_url=args.base_url, timeout=10)
        policy = Policy(min_per_market=args.min_per_market, max_drop_ratio=args.max_drop_ratio)
        with client:
            result = refresh(store, client, args.aliases, observed_at=args.observed_at, policy=policy)
        status = "PUBLISHED" if result.changed else "UNCHANGED"
        return {"status": status, "dictionary_version": result.dictionary_version, **result.report}, 0
    if args.command == "status":
        pointer = store.pointer()
        body = {"ready": False, "active": pointer, "last_refresh": store.last_refresh()}
        if pointer:
            body["ready"] = True
            body["usable_version"] = store.open().version
        return body, 0 if body["ready"] else 1
    if args.command == "versions":
        pointer = store.pointer()
        active = pointer and pointer["version"]
        return {"versions": [v | {"active": v["dictionary_version"] == active} for v in store.versions()]}, 0
    if args.command == "rollback":
        return {"active_version": store.activate(args.to)}, 0

    dictionary = store.open(args.version)
    if args.command == "terms":
        return {"dictionary_version": dictionary.version, "terms": dictionary.terms()}, 0
    result = dictionary.lookup(args.query, on=args.on or business_date(datetime.now(UTC)))
    return asdict(result) | {"outcome": result.outcome}, 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.store:
        parser.error("--store 또는 STOCK_DICTIONARY_DIR이 필요합니다.")
    try:
        body, code = _run(args)
    except DictionaryError as error:
        failure = {"error": error.code, "message": error.message}
        print(json.dumps(failure, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(body, ensure_ascii=False, indent=2, default=str))
    return code


if __name__ == "__main__":
    sys.exit(main())
