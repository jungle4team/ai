from collections.abc import Iterable
from hashlib import sha256
from unicodedata import normalize

from .schemas import Paragraph, Table


class NormalizationError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def clean(value: str) -> str:
    return " ".join(normalize("NFC", value).split())


def block_text(block: Paragraph | Table) -> str:
    if isinstance(block, Paragraph):
        return block.text
    grid = [[""] * block.columns for _ in range(block.rows)]
    for cell in block.cells:
        grid[cell.row][cell.column] = cell.text
    return "\n".join([block.title, block.unit or "", *("\t".join(row) for row in grid)])


def body_text(blocks: Iterable[Paragraph | Table]) -> str:
    return "\n\n".join(map(block_text, blocks))


def body_hash(blocks: Iterable[Paragraph | Table]) -> str:
    body = body_text(blocks)
    if not body:
        raise NormalizationError("EMPTY_BODY")
    return sha256(body.encode()).hexdigest()
