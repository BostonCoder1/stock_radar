"""Typed outcomes at the Component 4A normalization boundary."""

from dataclasses import dataclass
from enum import Enum

from stock_radar.ingestion.contracts.price_bar import PriceBar
from stock_radar.ingestion.contracts.raw_capture import RawPayloadRef


class InvalidNormalizationBatchError(ValueError):
    """The batch fails the committed Massive daily-bars preconditions."""


class PriceBarIssueCode(str, Enum):
    MALFORMED_PAGE = "malformed_page"
    MALFORMED_RECORD = "malformed_record"
    SOURCE_SYMBOL_MISMATCH = "source_symbol_mismatch"
    ADJUSTMENT_MISMATCH = "adjustment_mismatch"
    INVALID_NUMERIC_FIELD = "invalid_numeric_field"
    INVALID_TIMESTAMP = "invalid_timestamp"
    OUTSIDE_REQUEST_WINDOW = "outside_request_window"
    MISSING_SECURITY_BINDING = "missing_security_binding"
    AMBIGUOUS_SECURITY_BINDING = "ambiguous_security_binding"


@dataclass(frozen=True, slots=True)
class PriceBarMappingIssue:
    code: PriceBarIssueCode
    reference: RawPayloadRef
    record_index: int | None = None
    field_name: str | None = None


@dataclass(frozen=True, slots=True)
class PriceBarNormalizationResult:
    bars: tuple[PriceBar, ...]
    issues: tuple[PriceBarMappingIssue, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.bars, tuple) or not isinstance(
            self.issues, tuple
        ):
            raise TypeError("normalization results require immutable tuples")
