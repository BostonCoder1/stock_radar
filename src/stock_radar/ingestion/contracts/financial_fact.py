"""Immutable issuer-level SEC financial facts and raw source lineage."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
import re

from stock_radar.ingestion.contracts.provider_types import Provider

CIK_PATTERN = re.compile(r"[0-9]{10}")
ACCESSION_PATTERN = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
SOURCE_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
UNIT_PATTERN = re.compile(
    r"[A-Za-z_][A-Za-z0-9_.-]*(?:/[A-Za-z_][A-Za-z0-9_.-]*)?"
)
FORM_PATTERN = re.compile(r"[A-Z0-9]+(?:[ -][A-Z0-9]+)*(?:/A)?")
FISCAL_PERIOD_PATTERN = re.compile(r"[A-Z][A-Z0-9]{0,11}")
_VERSIONED_DIGEST = re.compile(r"v1:[0-9a-f]{64}")


class FactPeriodKind(str, Enum):
    INSTANT = "instant"
    DURATION = "duration"


def is_issuer_cik(value: object) -> bool:
    return (
        isinstance(value, str)
        and CIK_PATTERN.fullmatch(value) is not None
        and value != "0000000000"
    )


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True, slots=True)
class FinancialFactLineage:
    provider: Provider
    run_id: str
    request_id: str
    raw_payload_id: str
    ingested_at: datetime
    taxonomy: str
    concept: str
    original_unit: str
    record_index: int

    def __post_init__(self) -> None:
        if self.provider is not Provider.SEC_EDGAR:
            raise ValueError("SEC EDGAR lineage is required")
        identities = (self.run_id, self.request_id, self.raw_payload_id)
        if not all(map(_has_text, identities)):
            raise ValueError("nonempty lineage identities are required")
        if not isinstance(
            self.ingested_at, datetime
        ) or self.ingested_at.utcoffset() != timedelta(0):
            raise ValueError("ingested_at must be UTC")
        if not all(
            _matches(SOURCE_NAME_PATTERN, name)
            for name in (self.taxonomy, self.concept)
        ):
            raise ValueError("invalid source concept locator")
        if not _matches(UNIT_PATTERN, self.original_unit):
            raise ValueError("invalid source unit")
        if type(self.record_index) is not int or self.record_index < 0:
            raise ValueError("record index must be a nonnegative integer")


@dataclass(frozen=True, slots=True)
class FinancialFact:
    issuer_cik: str
    taxonomy: str
    concept: str
    value: Decimal
    original_unit: str
    period_start: date | None
    period_end: date
    period_kind: FactPeriodKind
    fiscal_year: int | None
    fiscal_period: str | None
    source_frame: str | None
    form_type: str
    filing_date: date
    accession_number: str
    source_record_key: str
    source_revision_fingerprint: str
    lineage: FinancialFactLineage
    security_id: str | None = field(default=None, init=False)
    canonical_metric: str | None = field(default=None, init=False)
    schema_version: int = field(default=1, init=False)
    available_at: datetime | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if not is_issuer_cik(self.issuer_cik):
            raise ValueError("a positive ten-digit issuer CIK is required")
        if not isinstance(self.value, Decimal) or not self.value.is_finite():
            raise ValueError("financial fact value requires a finite Decimal")
        _validate_period(self)
        _validate_filing_fields(self)
        _validate_fiscal_labels(self)
        _validate_fact_lineage(self)
        if not _matches(_VERSIONED_DIGEST, self.source_record_key):
            raise ValueError("invalid source record key")
        if not _matches(_VERSIONED_DIGEST, self.source_revision_fingerprint):
            raise ValueError("invalid source revision fingerprint")


def _validate_period(fact: FinancialFact) -> None:
    if type(fact.period_end) is not date:
        raise ValueError("period end must be a date")
    if fact.period_start is None:
        if fact.period_kind is not FactPeriodKind.INSTANT:
            raise ValueError("instant period kind is required without a start")
    elif (
        type(fact.period_start) is not date
        or fact.period_start > fact.period_end
        or fact.period_kind is not FactPeriodKind.DURATION
    ):
        raise ValueError("invalid duration period")


def _validate_filing_fields(fact: FinancialFact) -> None:
    if (
        not _matches(FORM_PATTERN, fact.form_type)
        or type(fact.filing_date) is not date
        or not _matches(ACCESSION_PATTERN, fact.accession_number)
    ):
        raise ValueError("invalid filing evidence")


def _validate_fiscal_labels(fact: FinancialFact) -> None:
    if fact.fiscal_year is not None and (
        type(fact.fiscal_year) is not int or not 1 <= fact.fiscal_year <= 9999
    ):
        raise ValueError("invalid fiscal year label")
    if fact.fiscal_period is not None and not _matches(
        FISCAL_PERIOD_PATTERN, fact.fiscal_period
    ):
        raise ValueError("invalid fiscal period label")
    if fact.source_frame is not None and not _matches(
        SOURCE_NAME_PATTERN, fact.source_frame
    ):
        raise ValueError("invalid source frame")


def _validate_fact_lineage(fact: FinancialFact) -> None:
    lineage = fact.lineage
    if not isinstance(lineage, FinancialFactLineage) or (
        fact.taxonomy,
        fact.concept,
        fact.original_unit,
    ) != (lineage.taxonomy, lineage.concept, lineage.original_unit):
        raise ValueError(
            "financial fact lineage differs from its source locator"
        )
