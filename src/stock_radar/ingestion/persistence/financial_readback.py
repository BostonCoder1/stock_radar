"""Read assessed SEC observations through the canonical relational tables."""

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from typing import Any

from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.ingestion.persistence.financial_identity import (
    IDENTITY_FIELDS,
)

_ORDER = " ORDER BY filing_date, accession_number, revision_id, observation_id"
_DATE_COLUMNS = (
    "period_start",
    "period_end",
    "filing_date",
    "report_date",
    "source_report_date",
    "identity_date",
    "company_name_reference_date",
    "reference_ticker_date",
)


@dataclass(frozen=True)
class FilingRow:
    issuer_cik: str
    accession_number: str
    form_type: str
    filing_date: date
    report_date: date | None
    primary_document: str | None
    document_url: str | None
    revision_id: str
    source_record_key: str
    raw_payload_id: str
    pit_status: str
    available_at: datetime | None
    observation_id: str
    source_revision_fingerprint: str
    ticker: str | None = None
    company_name: str | None = None
    identity_date: date | None = None
    identity_status: str = "no_verified_mapping"
    company_name_reference_date: date | None = None
    reference_ticker: str | None = None
    reference_ticker_date: date | None = None
    reference_ticker_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class FinancialRow:
    """Canonical fact with source filing FY/FP labels preserved verbatim."""

    issuer_cik: str
    security_id: str | None
    taxonomy: str
    concept: str
    canonical_metric: str | None
    value: Decimal
    unit: str
    fiscal_year: int | None
    fiscal_period: str | None
    period_kind: str
    period_start: date | None
    period_end: date
    filing_date: date
    form_type: str
    accession_number: str
    revision_id: str
    source_record_key: str
    raw_payload_id: str
    pit_status: str
    available_at: datetime | None
    observation_id: str
    source_revision_fingerprint: str
    source_frame: str | None = None
    filing_observation_id: str | None = None


@dataclass(frozen=True)
class FinancialPeriodRow(FinancialRow):
    """Stored period interpretation alongside the original assessed fact."""

    metric: str = ""
    observation_fy: int | None = None
    observation_fp: str | None = None
    fiscal_status: str = "unresolved"
    period_type: str = "unresolved"
    display_unit: str = ""
    filing_relation: str = "unresolved"
    source_report_date: date | None = None
    ticker: str | None = None
    company_name: str | None = None
    identity_date: date | None = None
    identity_status: str = "no_verified_mapping"
    company_name_reference_date: date | None = None
    reference_ticker: str | None = None
    reference_ticker_date: date | None = None
    reference_ticker_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class FinancialFilter:
    concept: str | None = None
    canonical_metric: str | None = None
    fiscal_year: int | None = None
    fiscal_period: str | None = None
    period_kind: str | None = None
    unit: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    accession_number: str | None = None
    revision_id: str | None = None


def read_financial_facts(
    database: Path,
    issuer_cik: str,
    filters: FinancialFilter = FinancialFilter(),
    *,
    as_of: datetime | None = None,
) -> tuple[FinancialRow, ...]:
    """Return exact assessed observations. A cutoff requires verified PIT."""
    conditions = {
        field.name: getattr(filters, field.name)
        for field in fields(FinancialFilter)
    }
    rows = _read(database, "financial_facts", issuer_cik, conditions, as_of)
    return tuple(FinancialRow(**_decode(row, FinancialRow)) for row in rows)


def read_financial_periods(
    database: Path,
    issuer_cik: str,
    *,
    concept: str | None = None,
    as_of: datetime | None = None,
) -> tuple[FinancialPeriodRow, ...]:
    """Read economic periods derived from admitted filing anchors, preserving PIT."""
    rows = _read(
        database,
        "financial_facts",
        issuer_cik,
        {"concept": concept},
        as_of,
    )
    return tuple(_decode_period(row, as_of) for row in rows)


def read_sec_filings(
    database: Path,
    issuer_cik: str,
    accession_number: str | None = None,
    *,
    as_of: datetime | None = None,
    revision_id: str | None = None,
) -> tuple[FilingRow, ...]:
    """Read every stored filing revision matching the filters."""
    fields = {"accession_number": accession_number, "revision_id": revision_id}
    rows = _read(database, "sec_filings", issuer_cik, fields, as_of)
    return tuple(_decode_filing(row, as_of) for row in rows)


def _read(
    database: Path,
    table: str,
    cik: str,
    fields: Mapping[str, object],
    as_of: datetime | None,
) -> tuple[sqlite3.Row, ...]:
    if not is_issuer_cik(cik):
        raise ValueError("a positive ten-digit issuer CIK is required")
    filters = {
        key: value for key, value in fields.items() if value is not None
    }
    clause = "".join(f" AND {key} = ?" for key in filters)
    params = (cik, *(_filter_value(value) for value in filters.values()))
    if as_of is not None:
        clause += " AND pit_status = 'pit_eligible' AND available_at <= ?"
        params = (*params, _cutoff(as_of))
    query = f"SELECT * FROM {table} WHERE issuer_cik = ?{clause}"
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return tuple(connection.execute(query + _ORDER, params))


def _cutoff(as_of: datetime) -> str:
    if as_of.utcoffset() != timedelta(0):
        raise ValueError("as_of requires UTC")
    return as_of.isoformat()


def _filter_value(value: object) -> object:
    return value.isoformat() if isinstance(value, date) else value


def _decode(
    row: sqlite3.Row,
    model: type[FinancialRow] | type[FilingRow],
) -> dict[str, Any]:
    # SQLite returns dynamically typed columns; normalize dates and exact values at this boundary.
    values = {
        field.name: row[field.name]
        for field in fields(model)
        if field.name in row.keys()
    }
    for name in _DATE_COLUMNS:
        if values.get(name) is not None:
            values[name] = date.fromisoformat(values[name])
    if "value" in values:
        values["value"] = Decimal(values["value"])
    if values["available_at"] is not None:
        values["available_at"] = datetime.fromisoformat(values["available_at"])
    if "reference_ticker_candidates" in values:
        values["reference_ticker_candidates"] = tuple(
            json.loads(values["reference_ticker_candidates"])
        )
    return values


def _decode_period(
    row: sqlite3.Row, as_of: datetime | None
) -> FinancialPeriodRow:
    values = _decode(row, FinancialPeriodRow)
    values["metric"] = (row["canonical_metric"] or row["concept"]).replace(
        "_", " "
    )
    values["display_unit"] = (
        "USD/share" if row["unit"] == "USD/shares" else row["unit"]
    )
    values["identity_date"] = values["period_end"]
    if as_of is not None:
        _omit_non_pit_identity(values)
    return FinancialPeriodRow(**values)


def _decode_filing(row: sqlite3.Row, as_of: datetime | None) -> FilingRow:
    values = _decode(row, FilingRow)
    values["identity_date"] = values["filing_date"]
    if as_of is not None:
        _omit_non_pit_identity(values)
    return FilingRow(**values)


def _omit_non_pit_identity(values: dict[str, Any]) -> None:
    # Projected names and tickers do not carry historical availability proof.
    for field in IDENTITY_FIELDS:
        values.pop(field, None)
