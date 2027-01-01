from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)

Text = Annotated[str, Field(min_length=1)]
RequestId = Annotated[str, Field(pattern=r"^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
FilingId = Annotated[str, Field(pattern=r"^[0-9]{14}$")]
CorpCode = Annotated[str, Field(pattern=r"^[0-9]{8}$")]
StockCode = Annotated[str, Field(pattern=r"^[0-9A-Z]{6}$")]
Day = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
Instant = Annotated[
    str,
    Field(pattern=rf"^{Day}T[0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}}([.][0-9]{{1,6}})?Z$"),
    AfterValidator(lambda v: datetime.fromisoformat(v) and v),
]


class DTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NewsRef(DTO):
    document_type: Literal["NEWS"]
    source: Literal["PUBLISHER", "NAVER"]
    document_id: Annotated[str, Field(pattern=r"^[1-9][0-9]*$")]
    document_version: PositiveInt


class DartRef(DTO):
    document_type: Literal["DISCLOSURE"]
    source: Literal["DART"]
    document_id: FilingId
    document_version: PositiveInt


class NewsInput(DTO):
    title: Text
    publisher: Text
    url: Text
    published_at: Instant
    content: Text


class Archive(DTO):
    relative_path: Annotated[str, Field(pattern=rf"^{Day}/[0-9]{{14}}([.][0-9a-f]{{64}})?[.]zip$")]
    size_bytes: PositiveInt
    sha256: Digest


class DartInput(DTO):
    report_name: Text
    corp_name: Text
    corp_code: CorpCode
    stock_code: StockCode | None
    receipt_date: Annotated[
        str, Field(pattern=rf"^{Day}$"), AfterValidator(lambda v: date.fromisoformat(v) and v)
    ]
    published_at: Instant | None
    archive: Archive


class Envelope(DTO):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    request_id: RequestId
    normalizer_version: Text


class NewsRequest(Envelope):
    raw_ref: NewsRef
    input: NewsInput


class DartRequest(Envelope):
    raw_ref: DartRef
    input: DartInput


class Offset(DTO):
    start: NonNegativeInt
    end: PositiveInt


class Location(DTO):
    entry: Annotated[str, Field(pattern=r"^[0-9]{14}[.][xX][mM][lL]$")]
    xpath: Annotated[str, Field(pattern=r"^/.+$")]


class Paragraph(DTO):
    kind: Literal["paragraph"] = "paragraph"
    section_path: list[Text]
    text: Text


class NewsParagraph(Paragraph):
    locator: Offset


class DartParagraph(Paragraph):
    locator: Location


class Cell(DTO):
    row: NonNegativeInt
    column: NonNegativeInt
    row_span: PositiveInt
    column_span: PositiveInt
    role: Literal["COLUMN_HEADER", "ROW_HEADER", "VALUE"]
    text: str


class Table(DTO):
    kind: Literal["table"] = "table"
    section_path: list[Text]
    title: str
    unit: Text | None
    rows: PositiveInt
    columns: PositiveInt
    cells: list[Cell] = Field(min_length=1)
    locator: Location


class Candidate(DTO):
    name: Text
    corp_code: CorpCode | None
    stock_code: StockCode | None
    block_index: NonNegativeInt


class Disclosure(DTO):
    report_name: Text
    is_correction: bool
    original_filing_id: FilingId | None
    evidence_block: NonNegativeInt | None

    @model_validator(mode="after")
    def validate_original_evidence(self):
        if self.original_filing_id is not None and (not self.is_correction or self.evidence_block is None):
            raise ValueError("original filing requires correction evidence")
        return self


class Result(Envelope):
    body_hash: Digest
    company_candidates: list[Candidate]


class NewsResponse(Result):
    raw_ref: NewsRef
    blocks: list[NewsParagraph] = Field(min_length=1)
    disclosure: None


class DartResponse(Result):
    raw_ref: DartRef
    blocks: list[DartParagraph | Table] = Field(min_length=1)
    disclosure: Disclosure


class Error(DTO):
    schema_version: Literal[1] = 1
    request_id: RequestId
    code: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]*$")]
    message: Text
    retryable: bool
