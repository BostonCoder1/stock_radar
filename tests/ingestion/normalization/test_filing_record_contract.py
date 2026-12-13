"""Verify the immutable canonical filing contracts."""

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone

import pytest

from stock_radar.ingestion.contracts.filing_record import (
    FilingRecord,
    FilingRecordLineage,
)
from stock_radar.ingestion.contracts.filing_record_results import (
    FilingRecordNormalizationResult,
)
from stock_radar.ingestion.contracts.provider_types import Provider


@pytest.fixture
def lineage() -> FilingRecordLineage:
    return FilingRecordLineage(
        Provider.SEC_EDGAR,
        "run",
        "request",
        "payload",
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        "submissions",
        0,
    )


@pytest.fixture
def record(lineage: FilingRecordLineage) -> FilingRecord:
    return _record_with_evidence(lineage, None)


def _record_with_evidence(
    lineage: FilingRecordLineage, evidence: str | None
) -> FilingRecord:
    return FilingRecord(
        "0000320193",
        "0000123456-25-000001",
        "10-K",
        date(2025, 11, 1),
        None,
        None,
        evidence,
        None,
        None,
        "v1:" + "a" * 64,
        "v1:" + "b" * 64,
        1,
        lineage,
    )


def test_record_and_lineage_are_frozen_and_slotted(
    record: FilingRecord,
) -> None:
    assert not hasattr(record, "__dict__")
    assert not hasattr(record.lineage, "__dict__")
    assert record.available_at is None
    with pytest.raises(FrozenInstanceError):
        setattr(record, "form_type", "10-K/A")
    with pytest.raises(FrozenInstanceError):
        setattr(record.lineage, "row_index", 1)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("issuer_cik", "0000000000"),
        ("accession_number", "bad"),
        ("filing_date", "2025-11-01"),
        ("accepted_at", datetime(2025, 11, 1)),
        ("document_url", "https://example.org/"),
        ("schema_version", True),
        ("source_record_key", "unversioned"),
    ],
)
def test_contract_rejects_invalid_fields(
    record: FilingRecord, field: str, value: object
) -> None:
    with pytest.raises(ValueError):
        replace(record, **{field: value})


def test_lineage_rejects_invalid_row_index(record: FilingRecord) -> None:
    with pytest.raises(ValueError, match="row index"):
        replace(record.lineage, row_index=True)


def test_result_requires_immutable_tuples(record: FilingRecord) -> None:
    assert FilingRecordNormalizationResult((record,), ()).records == (record,)
    with pytest.raises(TypeError, match="immutable tuples"):
        FilingRecordNormalizationResult([record], ())


def test_direct_construction_rejects_arbitrary_evidence(
    lineage: FilingRecordLineage,
) -> None:
    with pytest.raises(
        ValueError, match="^invalid unresolved acceptance evidence$"
    ):
        _record_with_evidence(lineage, "INVALID")


@pytest.mark.parametrize(
    "evidence",
    [
        "INVALID",
        "",
        "2025-02-29",
        "2025-11-01T24:00:00",
        "2025-11-01T16:30:00Z",
        "2025-11-01T16:30:00+01:00",
        "2025-11-01T16:30:00-00:00",
    ],
)
def test_replace_rejects_invalid_unresolved_evidence(
    record: FilingRecord, evidence: str
) -> None:
    with pytest.raises(
        ValueError, match="^invalid unresolved acceptance evidence$"
    ):
        replace(record, acceptance_evidence=evidence)


@pytest.mark.parametrize(
    "evidence", [None, "2024-02-29", "2025-11-01T16:30:00", "20251101163000"]
)
def test_valid_unresolved_evidence_preserves_source_text(
    lineage: FilingRecordLineage, evidence: str | None
) -> None:
    filing = _record_with_evidence(lineage, evidence)
    assert filing.acceptance_evidence == evidence
    assert filing.accepted_at is filing.available_at is None
