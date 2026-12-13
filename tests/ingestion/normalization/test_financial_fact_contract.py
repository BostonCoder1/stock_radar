"""Contract invariants for issuer-level Company Facts."""

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from stock_radar.ingestion.contracts.financial_fact import (
    FactPeriodKind,
    FinancialFact,
    FinancialFactLineage,
)
from stock_radar.ingestion.contracts.provider_types import Provider


@pytest.fixture
def lineage() -> FinancialFactLineage:
    return FinancialFactLineage(
        Provider.SEC_EDGAR,
        "run",
        "request",
        "payload",
        datetime(2026, 1, 5, tzinfo=timezone.utc),
        "us-gaap",
        "Assets",
        "USD",
        0,
    )


@pytest.fixture
def fact(lineage: FinancialFactLineage) -> FinancialFact:
    identifier = "v1:" + "a" * 64
    return FinancialFact(
        "0000320193",
        "us-gaap",
        "Assets",
        Decimal("1234567890123.0123456789"),
        "USD",
        None,
        date(2025, 9, 30),
        FactPeriodKind.INSTANT,
        None,
        None,
        None,
        "10-K",
        date(2025, 11, 1),
        "0000320193-25-000001",
        identifier,
        identifier,
        lineage,
    )


def test_fact_is_immutable_and_leaves_unresolved_fields_unset(
    fact: FinancialFact,
) -> None:
    assert fact.value == Decimal("1234567890123.0123456789")
    assert (
        fact.available_at is fact.security_id is fact.canonical_metric is None
    )
    assert fact.schema_version == 1
    assert not hasattr(fact, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(fact, "value", Decimal(1))


def test_contract_requires_consistent_period_and_source(
    fact: FinancialFact,
) -> None:
    with pytest.raises(ValueError, match="instant period"):
        replace(fact, period_kind=FactPeriodKind.DURATION)
    with pytest.raises(ValueError, match="lineage differs"):
        replace(fact, original_unit="EUR")
    with pytest.raises(ValueError, match="ingested_at"):
        replace(fact.lineage, ingested_at=datetime(2026, 1, 5))


def test_contract_rejects_invalid_identity_and_numeric_value(
    fact: FinancialFact,
) -> None:
    with pytest.raises(ValueError, match="issuer CIK"):
        replace(fact, issuer_cik="0000000000")
    with pytest.raises(ValueError, match="filing evidence"):
        replace(fact, accession_number="invalid")
    with pytest.raises(ValueError, match="finite Decimal"):
        replace(fact, value=Decimal("NaN"))
