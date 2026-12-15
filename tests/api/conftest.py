"""Public deterministic database fixtures; never require private research data."""

from dataclasses import fields
from datetime import date, timedelta
from pathlib import Path
import sqlite3
from collections.abc import Iterator

import pytest

from stock_radar.api import dependencies, main
from stock_radar.ingestion.persistence.financial_readback import FinancialRow
from stock_radar.ingestion.persistence.price_relational import _CREATE


_PRICE_DEFAULTS = {
    "volume": 1000,
    "raw_payload_id": "fixture",
    "identity_status": "unresolved",
    "adjustment_status": "unadjusted",
    "provider": "massive",
    "source_timestamp_ms": 1,
    "retrieved_at": "2026-02-01T00:00:00+00:00",
    "pit_status": "pit_unknown",
}
_FINANCIAL_VALUES = {
    "issuer_cik": "0000320193",
    "taxonomy": "us-gaap",
    "concept": "EarningsPerShareDiluted",
    "canonical_metric": "earnings_per_share_diluted",
    "value": "2.25",
    "unit": "USD/shares",
    "fiscal_year": "2025",
    "fiscal_period": "FY",
    "period_kind": "duration",
    "period_start": "2025-01-01",
    "period_end": "2025-12-31",
    "filing_date": "2026-01-31",
    "form_type": "10-K",
    "accession_number": "fixture-accession",
    "revision_id": "fixture-revision",
    "source_record_key": "fixture-record",
    "raw_payload_id": "fixture",
    "pit_status": "pit_unknown",
    "observation_id": "fixture-fact",
    "source_revision_fingerprint": "fixture-version",
}


def _price_row(ticker: str, index: int) -> dict[str, object]:
    row: dict[str, object] = dict(_PRICE_DEFAULTS)
    row.update(
        storage_id=f"{ticker}-{index}",
        ticker=ticker,
        session_date=(date(2026, 1, 1) + timedelta(days=index)).isoformat(),
        source_record_key=f"{ticker}-{index}",
        record_index=index,
        source_revision_fingerprint=f"version-{index}",
    )
    row.update(
        {name: str(100 + index) for name in ("open", "high", "low", "close")}
    )
    return row


def _prices(connection: sqlite3.Connection) -> None:
    for ticker in ("AAPL", "XOM"):
        for index in range(25):
            row = _price_row(ticker, index)
            columns = ",".join(row)
            placeholders = ",".join("?" for _ in row)
            connection.execute(
                f"INSERT INTO stock_prices ({columns}) VALUES ({placeholders})",
                tuple(row.values()),
            )


def _financial(connection: sqlite3.Connection) -> None:
    names = [field.name for field in fields(FinancialRow)]
    connection.execute(
        "CREATE TABLE financial_facts ("
        + ",".join(f"{name} TEXT" for name in names)
        + ")"
    )
    row = {name: _FINANCIAL_VALUES.get(name) for name in names}
    connection.execute(
        "INSERT INTO financial_facts VALUES ("
        + ",".join("?" for _ in names)
        + ")",
        tuple(row[name] for name in names),
    )


@pytest.fixture(autouse=True)
def public_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    monkeypatch.setattr(main, "_runs", {})
    database = tmp_path / "api-fixture.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute(_CREATE)
        connection.execute("CREATE TABLE raw_payloads (raw_payload_id TEXT)")
        connection.execute("CREATE TABLE sec_filings (observation_id TEXT)")
        _prices(connection)
        _financial(connection)
    monkeypatch.setattr(dependencies, "DATABASE", database)
    monkeypatch.setattr(main, "DATABASE", database)
    yield database
