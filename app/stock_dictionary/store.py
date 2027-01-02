"""버전 파일과 활성 버전 포인터를 관리한다.

<root>/versions/dict-<해시>.json  한 번 쓰면 바꾸지 않는다
<root>/active.json                지금 새 작업이 쓸 버전. 파일 교체로 한 번에 바뀐다
<root>/last_refresh.json          마지막 갱신의 성공·실패
"""

import fcntl
import json
import logging
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock

from .build import Content
from .dictionary import StockDictionary
from .errors import DictionaryError, NotReady, RefreshError
from .text import KEY_RULE

logger = logging.getLogger(__name__)
CACHED_VERSIONS = 2


def utc_text(instant: datetime) -> str:
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def content_version(content: dict) -> tuple[str, str]:
    """같은 내용이면 언제 어디서 만들어도 같은 버전이다. 조회 시각은 넣지 않는다."""
    canonical = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = sha256(canonical.encode()).hexdigest()
    return f"dict-{digest[:16]}", digest


def _write_json(path: Path, data: dict) -> None:
    """임시 파일을 다 쓴 뒤 이름을 바꾼다. 읽는 쪽은 옛 파일이나 새 파일 중 하나만 본다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o644)  # 갱신과 조회 프로세스의 사용자가 다를 수 있다
            json.dump(data, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise DictionaryError("CORRUPTED", f"사전 파일을 읽을 수 없습니다: {path.name}") from exc


class DictionaryStore:
    def __init__(self, root: Path | str):
        self.root = Path(root)
        self._cache: dict[str, StockDictionary] = {}
        self._cache_lock = Lock()

    # 조회 -----------------------------------------------------------------

    def open(self, version: str | None = None) -> StockDictionary:
        """문서 처리를 시작할 때 한 번 부르고, 받은 객체를 끝까지 쓴다.

        version을 주면 정확히 그 버전만 돌려준다. 생략하면 활성 버전이고,
        활성 파일이 손상됐으면 직전 버전을 돌려준다. 사람이 되돌린 뒤의 "직전"은
        버리기로 한 버전이라 대신 쓰지 않는다.
        """
        if version is not None:
            return self._load(version)
        pointer = self.pointer()
        if pointer is None:
            raise NotReady()
        try:
            return self._load(pointer["version"])
        except DictionaryError as error:
            if not pointer.get("previous") or pointer.get("rolled_back"):
                raise
            dictionary = self._load(pointer["previous"])
            logger.warning(
                "stock_dictionary_fallback active=%s using=%s code=%s",
                pointer["version"],
                dictionary.version,
                error.code,
            )
            return dictionary

    def pointer(self) -> dict | None:
        return _read_json(self.root / "active.json")

    def last_refresh(self) -> dict | None:
        return _read_json(self.root / "last_refresh.json")

    def versions(self) -> list[dict]:
        found = []
        for path in (self.root / "versions").glob("dict-*.json"):
            try:
                document = self.read_version(path.stem)
            except DictionaryError as error:
                # 하나가 손상돼도 되돌릴 후보는 볼 수 있어야 한다.
                found.append({"dictionary_version": path.stem, "observed_at": "", "error": error.code})
                continue
            found.append(
                {
                    "dictionary_version": path.stem,
                    "observed_at": document["observed_at"],
                    "stocks": len(document["content"]["stocks"]),
                    "aliases": len(document["content"]["aliases"]),
                }
            )
        return sorted(found, key=lambda item: (item["observed_at"], item["dictionary_version"]))

    def read_version(self, version: str) -> dict:
        """버전 파일을 읽고 내용이 이름의 해시와 같은지 확인한다."""
        # 경로 조각이 섞인 값으로 저장소 밖을 읽지 않는다.
        if not (version.startswith("dict-") and version[5:].isalnum()):
            raise DictionaryError("UNKNOWN_VERSION", "사전 버전 형식이 아닙니다.")
        document = _read_json(self.root / "versions" / f"{version}.json")
        if document is None:
            raise DictionaryError("UNKNOWN_VERSION", f"없는 사전 버전입니다: {version}")
        if not isinstance(document.get("content"), dict) or content_version(document["content"]) != (
            version,
            document.get("content_sha256"),
        ):
            raise DictionaryError("CORRUPTED", f"사전 내용이 버전과 다릅니다: {version}")
        return document

    def content(self, version: str) -> Content:
        return Content.model_validate(self.read_version(version)["content"])

    def _load(self, version: str) -> StockDictionary:
        with self._cache_lock:
            if version in self._cache:
                return self._cache[version]
        document = self.read_version(version)
        if document["content"].get("key_rule") != KEY_RULE:
            raise DictionaryError("KEY_RULE_MISMATCH", f"{version}은 다른 정규화 규칙으로 만든 사전입니다.")
        dictionary = StockDictionary(
            version, document["observed_at"], Content.model_validate(document["content"])
        )
        with self._cache_lock:
            self._cache[version] = dictionary
            while len(self._cache) > CACHED_VERSIONS:
                del self._cache[next(iter(self._cache))]
        return dictionary

    # 변경 -----------------------------------------------------------------

    @contextmanager
    def writer_lock(self) -> Iterator[None]:
        """갱신과 복구는 한 번에 하나만. 조회는 잠그지 않는다."""
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / ".lock", "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RefreshError("REFRESH_IN_PROGRESS", "다른 갱신이나 복구가 실행 중입니다.") from exc
            yield

    def publish(self, content: Content, *, observed_at: str, report: dict) -> tuple[str, bool]:
        """writer_lock 안에서 부른다. 반환값의 두 번째는 활성 버전이 바뀌었는지다."""
        body = content.model_dump(mode="json")
        version, digest = content_version(body)
        try:
            self.read_version(version)
        except DictionaryError:
            _write_json(
                self.root / "versions" / f"{version}.json",
                {
                    "dictionary_version": version,
                    "content_sha256": digest,
                    "observed_at": observed_at,
                    "report": report,
                    "content": body,
                },
            )
        pointer = self.pointer()
        changed = pointer is None or pointer["version"] != version
        _write_json(
            self.root / "active.json",
            {
                "version": version,
                "previous": (pointer and pointer["version"]) if changed else pointer["previous"],
                "activated_at": observed_at if changed else pointer["activated_at"],
                "checked_at": observed_at,  # 이 버전이 목록과 같음을 마지막으로 확인한 시각
                "rolled_back": bool(not changed and pointer.get("rolled_back")),
            },
        )
        return version, changed

    def activate(self, version: str | None = None) -> str:
        """지정한 버전(생략하면 직전 버전)으로 되돌린다."""
        with self.writer_lock():
            try:
                pointer = self.pointer()
            except DictionaryError:
                if version is None:
                    raise
                pointer = {"version": None}  # 포인터가 깨졌으면 지정한 버전으로 다시 쓴다
            if pointer is None:
                raise NotReady()
            target = version or pointer["previous"]
            if target is None:
                raise DictionaryError("NO_PREVIOUS", "되돌릴 직전 버전이 없습니다.")
            observed_at = self.read_version(target)["observed_at"]
            if target != pointer["version"]:
                _write_json(
                    self.root / "active.json",
                    {
                        "version": target,
                        "previous": pointer["version"],
                        "activated_at": utc_text(datetime.now(UTC)),
                        "checked_at": observed_at,
                        "rolled_back": True,
                    },
                )
            return target

    def record_refresh(self, outcome: dict) -> None:
        _write_json(self.root / "last_refresh.json", outcome)
