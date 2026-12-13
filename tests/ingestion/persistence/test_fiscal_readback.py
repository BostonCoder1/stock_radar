"""Fiscal readback interprets periods while preserving stored SEC metadata."""

from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3

import pytest

from stock_radar.ingestion.persistence.financial_readback import (
    read_financial_facts,
    read_financial_periods,
)
from stock_radar.ingestion.persistence.sec_relational import _refresh_fiscal
from stock_radar.ingestion.persistence.sqlite_store import SqliteCanonicalStore

MSFT = "0000789019"
COST = "0000909832"
EPS = "EarningsPerShareDiluted"

_INSERT_FACT = (
    "INSERT INTO financial_facts(observation_id, revision_id, raw_payload_id,"
    " source_record_key, source_revision_fingerprint, pit_status, issuer_cik,"
    " accession_number, form_type, filing_date, taxonomy, concept, value, unit,"
    " fiscal_year, fiscal_period, period_kind, period_start, period_end,"
    " source_frame, filing_observation_id)"
    " VALUES (?, ?, 'payload', 'key', 'digest', 'pit_unknown', ?, ?, ?,"
    " '2026-12-01', 'us-gaap', ?, '4.920000000000000001', 'USD/shares',"
    " ?, ?, ?, ?, ?, 'CY2026Q3', ?)"
)


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "periods.sqlite"
    SqliteCanonicalStore(path)
    with closing(sqlite3.connect(path)) as db, db:
        _microsoft_periods(db)
        _retail_periods(db)
        _refresh_fiscal(db, None)
    return path


def _microsoft_periods(db: sqlite3.Connection) -> None:
    filings = (
        ("0001193125-25-256321", 2026, "Q1", "2025-07-01", "2025-09-30"),
        ("0001193125-26-027207", 2026, "Q2", "2025-10-01", "2025-12-31"),
        ("0000950170-25-100235", 2025, "FY", "2024-07-01", "2025-06-30"),
        ("0001193125-26-436133", 2027, "Q1", "2026-07-01", "2026-09-30"),
        ("0001193125-26-191507", 2026, "Q3", "2026-01-01", "2026-03-31"),
        ("0001193125-26-323660", 2026, "FY", "2025-07-01", "2026-06-30"),
    )
    for accession, year, fp, start, end in filings:
        _filing(db, MSFT, accession, end, fp)
        _fact(db, MSFT, accession, year, fp, start, end)
    _msft_comparatives(db)


def _msft_comparatives(db: sqlite3.Connection) -> None:
    for accession, fy, fp, start, end in (
        ("0001193125-26-436133", 2027, "Q1", "2025-07-01", "2025-09-30"),
        ("0001193125-26-191507", 2026, "Q3", "2025-07-01", "2026-03-31"),
        ("0001193125-26-323660", 2026, "FY", "2024-07-01", "2025-06-30"),
        ("0001193125-26-323660", 2026, "FY", "2023-07-01", "2024-06-30"),
        ("0001193125-26-436133", 2027, "Q1", None, "2026-09-30"),
    ):
        _fact(db, MSFT, accession, fy, fp, start, end)


def _retail_periods(db: sqlite3.Connection) -> None:
    annual, first = "0000909832-25-000101", "0000909832-25-000169"
    _filing(db, COST, annual, "2025-08-31", "FY")
    _fact(db, COST, annual, 2025, "FY", "2024-09-02", "2025-08-31")
    _filing(db, COST, first, "2025-11-23", "Q1")
    _fact(db, COST, first, 2026, "Q1", "2025-09-01", "2025-11-23")


def _filing(
    db: sqlite3.Connection,
    cik: str,
    accession: str,
    end: str,
    fp: str,
) -> None:
    form = "10-K" if fp == "FY" else "10-Q"
    db.execute(
        "INSERT INTO sec_filings(observation_id, revision_id, raw_payload_id,"
        " source_record_key, source_revision_fingerprint, pit_status, issuer_cik,"
        " accession_number, form_type, filing_date, report_date)"
        " VALUES (?, 'filing-revision', 'payload', 'key', 'digest', 'pit_unknown',"
        " ?, ?, ?, '2026-12-01', ?)",
        (accession, cik, accession, form, end),
    )


def _fact(
    db: sqlite3.Connection,
    cik: str,
    accession: str,
    year: int,
    fp: str,
    start: str | None,
    end: str,
) -> None:
    # SQL-only fixture for classification, separate from canonical writer tests.
    observation = f"{accession}/{start}/{end}/{year}"
    db.execute(
        _INSERT_FACT,
        (
            observation,
            observation,
            cik,
            accession,
            "10-K" if fp == "FY" else "10-Q",
            EPS,
            year,
            fp,
            "instant" if start is None else "duration",
            start,
            end,
            accession,
        ),
    )


@pytest.mark.parametrize(
    ("start", "end", "accession", "expected"),
    [
        (
            "2026-07-01",
            "2026-09-30",
            "436133",
            ("quarter", 2027, "Q1", "current"),
        ),
        (
            "2025-07-01",
            "2025-09-30",
            "436133",
            ("quarter", 2026, "Q1", "comparative"),
        ),
        ("2025-07-01", "2026-03-31", "191507", ("ytd", 2026, "Q3", "current")),
        (
            "2026-01-01",
            "2026-03-31",
            "191507",
            ("quarter", 2026, "Q3", "current"),
        ),
        (
            "2025-07-01",
            "2026-06-30",
            "323660",
            ("annual", 2026, "FY", "current"),
        ),
        (
            "2024-07-01",
            "2025-06-30",
            "323660",
            ("annual", 2025, "FY", "comparative"),
        ),
        (
            "2023-07-01",
            "2024-06-30",
            "323660",
            ("unresolved", None, None, "comparative"),
        ),
    ],
)
def test_microsoft_periods(
    database: Path,
    start: str,
    end: str,
    accession: str,
    expected: tuple[str, int | None, str | None, str],
) -> None:
    (fact,) = tuple(
        row
        for row in read_financial_periods(database, MSFT, concept=EPS)
        if row.period_start == date.fromisoformat(start)
        and row.period_end == date.fromisoformat(end)
        and row.accession_number.endswith(accession)
    )
    assert (
        fact.period_type,
        fact.observation_fy,
        fact.observation_fp,
        fact.filing_relation,
    ) == expected
    assert fact.source_frame == "CY2026Q3"
    assert fact.value == Decimal("4.920000000000000001")
    assert fact.display_unit == "USD/share" and fact.unit == "USD/shares"
    assert fact.pit_status == "pit_unknown" and fact.available_at is None


def test_week_based_calendar_and_unmodified_snapshots(database: Path) -> None:
    before = database.read_bytes()
    rows = read_financial_periods(database, COST)
    assert {(row.observation_fy, row.period_type) for row in rows} == {
        (2025, "annual"),
        (2026, "quarter"),
    }
    instant = next(
        row
        for row in read_financial_periods(database, MSFT)
        if row.period_start is None
    )
    assert (instant.period_type, instant.observation_fp) == ("instant", "Q1")
    assert not read_financial_periods(
        database, COST, as_of=datetime(2026, 12, 10, tzinfo=timezone.utc)
    )
    assert len(read_financial_facts(database, MSFT)) == len(
        read_financial_periods(database, MSFT)
    )
    assert database.read_bytes() == before


def test_conflicting_filing_focus_is_unresolved(database: Path) -> None:
    accession = "0001193125-26-436133"
    with closing(sqlite3.connect(database)) as db, db:
        _fact(db, MSFT, accession, 2028, "Q1", "2026-07-01", "2026-09-30")
        _refresh_fiscal(db, MSFT)
    affected = [
        row
        for row in read_financial_periods(database, MSFT)
        if row.period_end == date(2026, 9, 30)
    ]
    assert {row.fiscal_year for row in affected} == {2027, 2028}
    assert all(row.fiscal_status == "unresolved" for row in affected)
    assert all(row.observation_fy is None for row in affected)
