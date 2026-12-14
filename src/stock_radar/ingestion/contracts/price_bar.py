"""Immutable daily price candidates and their source identity."""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
import re

from stock_radar.ingestion.contracts.provider_types import Provider

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MIN_TIMESTAMP_MS = -62_135_596_800_000
MAX_TIMESTAMP_MS = 253_402_300_799_999


class BarInterval(str, Enum):
    DAILY = "daily"


class AdjustmentPolicy(str, Enum):
    UNADJUSTED = "unadjusted"


def utc_trading_date(timestamp_ms: int) -> date:
    """Convert a supported epoch millisecond without floating point."""
    if (
        type(timestamp_ms) is not int
        or not MIN_TIMESTAMP_MS <= timestamp_ms <= MAX_TIMESTAMP_MS
    ):
        raise ValueError("invalid source timestamp")
    return (_EPOCH + timedelta(milliseconds=timestamp_ms)).date()


def _require_text(*values: str) -> None:
    if any(
        not isinstance(value, str) or not value.strip() for value in values
    ):
        raise ValueError("nonempty identity fields are required")


def _require_currency(currency: str) -> None:
    if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
        raise ValueError("currency requires a three-letter uppercase code")


@dataclass(frozen=True, slots=True)
class PriceBarLineage:
    provider: Provider
    run_id: str
    request_id: str
    raw_payload_id: str
    record_index: int
    ingested_at: datetime
    binding_evidence_reference: str = field(repr=False)

    def __post_init__(self) -> None:
        if self.provider is not Provider.MASSIVE:
            raise ValueError("Massive lineage is required")
        _require_text(
            self.run_id,
            self.request_id,
            self.raw_payload_id,
            self.binding_evidence_reference,
        )
        if type(self.record_index) is not int or self.record_index < 0:
            raise ValueError("record index must be a nonnegative integer")
        if not isinstance(self.ingested_at, datetime) or (
            self.ingested_at.utcoffset() != timedelta(0)
        ):
            raise ValueError("ingested_at must be UTC")


@dataclass(frozen=True, slots=True)
class SecurityBinding:
    """Caller-supplied linkage for an inclusive effective interval."""

    source_symbol: str
    security_id: str
    exchange: str
    currency: str
    effective_from: date
    effective_to: date | None
    evidence_reference: str = field(repr=False)

    def __post_init__(self) -> None:
        _require_text(
            self.source_symbol,
            self.security_id,
            self.exchange,
            self.evidence_reference,
        )
        _require_currency(self.currency)
        if type(self.effective_from) is not date or (
            self.effective_to is not None
            and (
                type(self.effective_to) is not date
                or self.effective_to < self.effective_from
            )
        ):
            raise ValueError("invalid binding effective interval")

    def applies_to(self, symbol: str, trading_date: date) -> bool:
        return (
            self.source_symbol == symbol
            and self.effective_from <= trading_date
            and (
                self.effective_to is None or trading_date <= self.effective_to
            )
        )


@dataclass(frozen=True, slots=True)
class PriceBar:
    """Structurally mapped candidate for Component 5 quality and PIT checks."""

    security_id: str
    source_symbol: str
    trading_date: date
    source_timestamp_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    currency: str
    source_record_key: str
    source_revision_fingerprint: str
    lineage: PriceBarLineage
    interval: BarInterval = field(default=BarInterval.DAILY, init=False)
    adjustment_policy: AdjustmentPolicy = field(
        default=AdjustmentPolicy.UNADJUSTED, init=False
    )
    schema_version: int = field(default=1, init=False)
    available_at: datetime | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        _require_text(
            self.security_id, self.source_symbol, self.source_record_key
        )
        _require_currency(self.currency)
        if type(self.trading_date) is not date or (
            utc_trading_date(self.source_timestamp_ms) != self.trading_date
        ):
            raise ValueError("trading date differs from the source timestamp")
        values = (self.open, self.high, self.low, self.close, self.volume)
        if any(
            not isinstance(value, Decimal) or not value.is_finite()
            for value in values
        ):
            raise ValueError("OHLCV fields require finite Decimal values")
        if not re.fullmatch("[0-9a-f]{64}", self.source_revision_fingerprint):
            raise ValueError("invalid source revision fingerprint")
        if not isinstance(self.lineage, PriceBarLineage):
            raise ValueError("price bar lineage is required")
