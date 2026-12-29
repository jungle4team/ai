"""정규화 계약의 합성 샘플."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "docs/document-pipeline-v1"
CASES = json.loads((ROOT / "examples.json").read_text(encoding="utf8"))
