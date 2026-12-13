"""Exercise PriceBar and security binding invariants."""

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from stock_radar.ingestion.contracts.price_bar import (
    AdjustmentPolicy,
    BarInterval,
    PriceBar,
    PriceBarLineage,
    SecurityBinding,
)
from stock_radar.ingestion.contracts.provider_types import Provider


@pytest.fixture
def lineage() -> PriceBarLineage:
    return PriceBarLineage(
        Provider.MASSIVE,
        "run",
        "req",
        "raw",
        0,
        datetime(2026, 1, 5, tzinfo=timezone.utc),
        "fixture-binding-evidence",
    )


@pytest.fixture
def candidate(lineage: PriceBarLineage) -> PriceBar:
    price = Decimal("1.234567890123456789")
    return PriceBar(
        "security-17",
        "AAPL",
        date(2026, 1, 2),
        1767312000000,
        price,
        price,
        price,
        price,
        Decimal(0),
        "USD",
        "v1:key",
        "a" * 64,
        lineage,
    )


def test_price_bar_preserves_precision_and_is_immutable(
    candidate: PriceBar,
) -> None:
    assert candidate.close == Decimal("1.234567890123456789")
    assert candidate.interval is BarInterval.DAILY
    assert candidate.adjustment_policy is AdjustmentPolicy.UNADJUSTED
    assert candidate.available_at is None
    assert candidate.schema_version == 1
    assert not hasattr(candidate, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(candidate, "close", Decimal(5))


def test_price_bar_rejects_nonfinite_or_non_decimal_values(
    candidate: PriceBar,
) -> None:
    for value in (Decimal("Infinity"), Decimal("NaN"), True, "1"):
        with pytest.raises(ValueError, match="finite Decimal"):
            replace(candidate, close=value)


def test_price_bar_checks_date_and_utc_lineage(candidate: PriceBar) -> None:
    with pytest.raises(ValueError, match="trading date"):
        replace(candidate, trading_date=date(2026, 1, 1))
    with pytest.raises(ValueError, match="UTC"):
        replace(candidate.lineage, ingested_at=datetime(2026, 1, 5))
    with pytest.raises(ValueError, match="record index"):
        replace(candidate.lineage, record_index=-1)


def test_lineage_requires_nonblank_binding_evidence(
    candidate: PriceBar,
) -> None:
    with pytest.raises(ValueError, match="nonempty identity fields"):
        replace(candidate.lineage, binding_evidence_reference=" ")


def test_binding_requires_currency_and_honors_inclusive_dates() -> None:
    start, end = date(2026, 1, 2), date(2026, 1, 5)
    binding = SecurityBinding(
        "AAPL", "security-17", "XNAS", "CAD", start, end, "ref"
    )
    assert binding.applies_to("AAPL", start)
    assert binding.applies_to("AAPL", end)
    assert not binding.applies_to("AAPL", date(2026, 1, 6))
    with pytest.raises(ValueError, match="currency"):
        replace(binding, currency="")
    with pytest.raises(ValueError, match="interval"):
        replace(binding, effective_to=date(2026, 1, 1))
