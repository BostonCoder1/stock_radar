"""Typed, sanitized results for SEC Company Facts normalization."""

from dataclasses import dataclass
from enum import Enum

from stock_radar.ingestion.contracts.financial_fact import FinancialFact
from stock_radar.ingestion.contracts.raw_capture import RawPayloadRef


class FinancialFactIssueCode(str, Enum):
    MALFORMED_PAYLOAD = "malformed_payload"
    ISSUER_CIK_MISMATCH = "issuer_cik_mismatch"
    MALFORMED_BRANCH = "malformed_branch"
    UNSUPPORTED_UNIT = "unsupported_unit"
    MALFORMED_RECORD = "malformed_record"
    INVALID_NUMERIC_VALUE = "invalid_numeric_value"
    INVALID_PERIOD = "invalid_period"
    INVALID_FILING_EVIDENCE = "invalid_filing_evidence"
    INVALID_FISCAL_LABEL = "invalid_fiscal_label"


@dataclass(frozen=True, slots=True)
class FinancialFactMappingIssue:
    """Locate bad evidence by array and object positions without source text."""

    code: FinancialFactIssueCode
    reference: RawPayloadRef
    branch_indexes: tuple[int, ...] = ()
    record_index: int | None = None
    field_name: str | None = None


@dataclass(frozen=True, slots=True)
class FinancialFactNormalizationResult:
    facts: tuple[FinancialFact, ...]
    issues: tuple[FinancialFactMappingIssue, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.facts, tuple) or not isinstance(
            self.issues, tuple
        ):
            raise TypeError("normalization results require immutable tuples")
