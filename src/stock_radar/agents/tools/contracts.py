"""Bounded, immutable Component 1B arguments and results."""

from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
import json
import re

from stock_radar.agents.harness.contracts import ContractError, validate_ids
from stock_radar.ingestion.contracts.financial_fact import (
    ACCESSION_PATTERN,
    FORM_PATTERN,
    SOURCE_NAME_PATTERN,
    UNIT_PATTERN,
)
from stock_radar.ingestion.persistence.financial_readback import (
    FilingRow,
    FinancialPeriodRow,
)


class ToolId(StrEnum):
    FINANCIAL_FACTS = "financial_facts"
    SEC_FILINGS = "sec_filings"
    CANONICAL_PRICES = "canonical_prices"
    IDENTITY_PROVENANCE = "identity_provenance"


class ErrorCode(StrEnum):
    INVALID_REQUEST = "invalid_request"
    PERMISSION_DENIED = "permission_denied"
    TARGET_MISMATCH = "target_mismatch"
    IDENTITY_UNRESOLVED = "identity_unresolved"
    IDENTITY_CONFLICT = "identity_conflict"
    EVIDENCE_UNAVAILABLE = "evidence_unavailable"
    PIT_INELIGIBLE = "pit_ineligible"
    REVISION_UNAVAILABLE = "revision_unavailable"
    MALFORMED_RESULT = "malformed_result"
    CORRUPT_PROVENANCE = "corrupt_provenance"
    TRANSIENT_READ = "transient_read"
    TIMEOUT = "timeout"
    BUDGET_EXHAUSTED = "budget_exhausted"
    RESULT_LIMIT = "result_limit"


class Limitation(StrEnum):
    DESCRIPTIVE_ONLY = "descriptive_only"
    UNKNOWN_AVAILABILITY = "unknown_availability"
    MISSING_SESSIONS = "missing_sessions"
    UNRESOLVED_FISCAL_PERIOD = "unresolved_fiscal_period"
    PREFLIGHT_ISSUER_ONLY = "preflight_issuer_only"


@dataclass(frozen=True, slots=True)
class ToolFailure:
    code: ErrorCode
    retryable: bool = False


class RejectedRead(Exception):
    """Internal control flow used to return a sanitized, typed failure."""

    def __init__(self, code: ErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


_MAX_ROWS = 100


def validate_selection(limit: int, revision_id: str | None) -> None:
    if type(limit) is not int or not 1 <= limit <= _MAX_ROWS:
        raise ContractError("record limit outside policy")
    if revision_id is not None:
        validate_ids(revision_id)


def _optional_match(value: str | None, pattern: re.Pattern[str]) -> None:
    if value is not None and (
        not isinstance(value, str)
        or len(value) > 128
        or not pattern.fullmatch(value)
    ):
        raise ContractError("invalid tool filter")


@dataclass(frozen=True, slots=True)
class FinancialArgs:
    concept: str | None = None
    unit: str | None = None
    revision_id: str | None = None
    limit: int = 25

    def __post_init__(self) -> None:
        validate_selection(self.limit, self.revision_id)
        _optional_match(self.concept, SOURCE_NAME_PATTERN)
        _optional_match(self.unit, UNIT_PATTERN)


@dataclass(frozen=True, slots=True)
class FilingArgs:
    form: str | None = None
    accession: str | None = None
    revision_id: str | None = None
    limit: int = 25

    def __post_init__(self) -> None:
        validate_selection(self.limit, self.revision_id)
        _optional_match(self.form, FORM_PATTERN)
        _optional_match(self.accession, ACCESSION_PATTERN)


@dataclass(frozen=True, slots=True)
class PriceArgs:
    start: date
    end: date
    adjustment: str = "unadjusted"
    revision_id: str | None = None
    limit: int = 25

    def __post_init__(self) -> None:
        validate_selection(self.limit, self.revision_id)
        if type(self.start) is not date or type(self.end) is not date:
            raise ContractError("session dates required")
        if not 0 <= (self.end - self.start).days <= 366:
            raise ContractError("invalid or unbounded session window")
        if self.adjustment != "unadjusted":
            raise ContractError("unsupported adjustment profile")


@dataclass(frozen=True, slots=True)
class IdentityArgs:
    """Identity is selected solely from the trusted preflight target."""


TOOL_ARGS = FinancialArgs | FilingArgs | PriceArgs | IdentityArgs


@dataclass(frozen=True, slots=True)
class ReadTarget:
    issuer_cik: str | None
    security_id: str | None
    ticker: str | None = None
    exchange: str | None = None
    identity_date: date | None = None
    binding_id: str | None = None


@dataclass(frozen=True, slots=True)
class Provenance:
    provider: str
    observation_id: str
    revision_id: str
    raw_payload_id: str
    sha256: str
    run_id: str
    request_id: str
    attempt: int
    source_locator: str
    source_record_key: str | None
    source_revision_fingerprint: str | None
    pit_status: str
    known_at: datetime | None
    fact_branch: tuple[str, str, str] | None = None
    binding_id: str | None = None


@dataclass(frozen=True, slots=True)
class PriceRow:
    session: date
    ticker: str
    exchange: str
    security_id: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    adjustment: str
    timestamp_ms: int


TOOL_ROW = FinancialPeriodRow | FilingRow | PriceRow | ReadTarget


@dataclass(frozen=True, slots=True)
class ReadRows:
    rows: tuple[TOOL_ROW, ...]
    provenance: tuple[Provenance, ...] = ()
    expected_sessions: tuple[date, ...] = ()
    missing_sessions: tuple[date, ...] = ()
    limitations: tuple[Limitation, ...] = ()


@dataclass(frozen=True, slots=True)
class ToolResult:
    tool_id: ToolId
    target: ReadTarget
    descriptive_only: bool
    cutoff: datetime | None
    revision_id: str | None
    data: ReadRows
    result_id: str

    @property
    def count(self) -> int:
        return len(self.data.rows)

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def _encoded(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    raise TypeError("unsupported tool serialization value")


def canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        default=_encoded,
        allow_nan=False,
    )


def fingerprint(value: object) -> str:
    return sha256(canonical_json(value).encode("ascii")).hexdigest()


def operation_id(tool: ToolId, args: TOOL_ARGS, nonce: str) -> str:
    """Bind immutable tool arguments to the operation reused by 1A retries."""
    validate_ids(nonce)
    if len(nonce) > 48 or ":" in nonce:
        raise ContractError("invalid operation nonce")
    return f"{nonce}:{fingerprint((tool, asdict(args)))}"
