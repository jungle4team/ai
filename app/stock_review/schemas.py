"""Inputs of the review store. The news document DTOs stay in app.news.schemas."""

from typing import Literal, Self

from pydantic import ConfigDict, NonNegativeInt, PositiveInt, model_validator

from app.news.schemas import DTO, Instant, NewsInput, NewsResponse, RequestId, StockCode, Text

Label = Literal["DIRECT", "INDIRECT", "MENTION", "UNRELATED"]
Market = Literal["KOSPI", "KOSDAQ"]
# LOOKUP_FAILED is an outage, not an answer. It never becomes a label.
Status = Literal["MATCHED", "AMBIGUOUS", "NOT_FOUND", "LOOKUP_FAILED"]
# A reviewer's confirmation that no other article covers the same event.
UNIQUE_EVENT = "UNIQUE"


class Span(DTO):
    """A mention inside one normalized block. This is not the raw-source locator of v1."""

    surface: Text
    block_index: NonNegativeInt
    start: NonNegativeInt | None = None
    end: PositiveInt | None = None

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if (self.start is None) != (self.end is None):
            raise ValueError("start and end must be given together")
        if self.start is not None and self.end <= self.start:
            raise ValueError("end must be greater than start")
        return self


class Stock(DTO):
    stock_id: PositiveInt
    symbol: StockCode
    market: Market
    canonical_name: Text


class CandidateDetail(DTO):
    """What #49 (position) and #37/#50 (identification) know about one automatic candidate."""

    candidate_index: NonNegativeInt
    evidence: Span | None = None
    status: Status | None = None
    stock_id: PositiveInt | None = None
    symbol: StockCode | None = None
    market: Market | None = None
    canonical_name: Text | None = None

    @model_validator(mode="after")
    def identifiers_only_when_matched(self) -> Self:
        identifiers = (self.stock_id, self.symbol, self.market)
        if self.status == "MATCHED":
            if None in identifiers:
                raise ValueError("MATCHED requires stock_id, symbol and market")
        elif any(value is not None for value in (*identifiers, self.canonical_name)):
            raise ValueError("stock identifiers are allowed only for MATCHED")
        return self


class CandidateDetailRecord(CandidateDetail):
    """The same facts sent on their own, before or after the document."""

    normalized_id: RequestId


class Document(DTO):
    normalized_id: RequestId
    dictionary_version: Text | None = None
    event_group: Text | None = None
    permitted_for_training: bool | None = None
    raw_input: NewsInput
    result: NewsResponse
    candidate_details: list[CandidateDetail] = []


class Prediction(DTO):
    normalized_id: RequestId
    candidate_index: NonNegativeInt
    rule_version: Text
    predicted: Label | Literal["DEFERRED"]
    reason: Text | None = None
    predicted_at: Instant | None = None


class Review(DTO):
    review_id: Text
    normalized_id: RequestId
    candidate_index: NonNegativeInt | None = None
    manual_candidate_id: Text | None = None
    # RETRACTED withdraws a company that a reviewer added by mistake.
    decision: Literal["CONFIRMED", "DEFERRED", "RETRACTED"]
    label: Label | None = None
    reason: Text
    evidence: Span | None = None
    verified_stock: Stock | None = None
    reviewer: Text | None = None
    supersedes: Text | None = None

    @model_validator(mode="after")
    def check_target_and_label(self) -> Self:
        if (self.candidate_index is None) == (self.manual_candidate_id is None):
            raise ValueError("exactly one of candidate_index and manual_candidate_id is required")
        if (self.decision == "CONFIRMED") != (self.label is not None):
            raise ValueError("a label is required for CONFIRMED and forbidden otherwise")
        if self.decision == "RETRACTED" and self.manual_candidate_id is None:
            raise ValueError("only an added company can be retracted")
        return self


class DocumentReview(DTO):
    """Document-wide facts: whether missing companies were checked, and which event it covers."""

    review_id: Text
    normalized_id: RequestId
    complete: bool | None = None
    event_group: Text | None = None
    note: Text | None = None
    reviewer: Text | None = None
    supersedes: Text | None = None

    @model_validator(mode="after")
    def check_content(self) -> Self:
        if self.complete is None and self.event_group is None:
            raise ValueError("complete or event_group is required")
        return self


class Bundle(DTO):
    """A file input. Unknown top-level keys are ignored so that the shared fixtures load as they are."""

    model_config = ConfigDict(extra="ignore", strict=True)

    documents: list[Document] = []
    candidate_details: list[CandidateDetailRecord] = []
    predictions: list[Prediction] = []
    reviews: list[Review] = []
    document_reviews: list[DocumentReview] = []
