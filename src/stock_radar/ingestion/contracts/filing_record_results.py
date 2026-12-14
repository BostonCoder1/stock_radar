"""Typed, sanitized outcomes for SEC submissions normalization."""

from dataclasses import dataclass
from enum import Enum

from stock_radar.ingestion.contracts.filing_record import FilingRecord


class FilingRecordIssueCode(str, Enum):
    MALFORMED_PAYLOAD = "malformed_payload"
    ISSUER_CIK_MISMATCH = "issuer_cik_mismatch"
    UNVERIFIED_HISTORY_DESCRIPTOR = "unverified_history_descriptor"
    MISALIGNED_COLUMNS = "misaligned_columns"
    INVALID_FIELD = "invalid_field"


@dataclass(frozen=True, slots=True)
class FilingRecordMappingIssue:
    code: FilingRecordIssueCode
    raw_payload_id: str
    row_index: int | None = None
    field_name: str | None = None


@dataclass(frozen=True, slots=True)
class FilingRecordNormalizationResult:
    records: tuple[FilingRecord, ...]
    issues: tuple[FilingRecordMappingIssue, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.records, tuple) or not isinstance(
            self.issues, tuple
        ):
            raise TypeError("normalization results require immutable tuples")
