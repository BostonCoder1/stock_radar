"""Shared synthetic SQLite fixture for research persistence tests."""

from hashlib import sha256
import json
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import pytest
from stock_radar.ingestion.persistence.price_relational import _CREATE
from stock_radar.ingestion.persistence.research_preparation import reconcile


def fixture_database(path: Path) -> None:
    body = json.dumps(
        {
            "ticker": "AAPL",
            "share_class_figi": "TESTFIGI",
            "cik": "0000320193",
            "primary_exchange": "XNAS",
            "type": "CS",
            "name": "Synthetic Apple fixture",
        }
    ).encode()
    with sqlite3.connect(path) as c:
        c.execute(
            "CREATE TABLE canonical_observations(observation_id TEXT PRIMARY KEY)"
        )
        c.execute(
            "CREATE TABLE canonical_revisions(revision_id TEXT PRIMARY KEY)"
        )
        c.execute(
            "CREATE TABLE raw_payloads(raw_payload_id TEXT PRIMARY KEY,sha256 TEXT,body BLOB)"
        )
        c.execute(
            "INSERT INTO raw_payloads VALUES (?,?,?)",
            ("raw", sha256(body).hexdigest(), body),
        )
        c.execute(_CREATE)
        for i, day in enumerate(
            (
                "2025-12-01",
                "2025-12-02",
                "2025-12-03",
                "2025-12-04",
                "2025-12-05",
                "2025-12-08",
                "2025-12-09",
                "2025-12-10",
            )
        ):
            c.execute(
                "INSERT INTO stock_prices(storage_id,ticker,session_date,open,high,low,close,volume,raw_payload_id,identity_status,adjustment_status,provider,source_timestamp_ms,source_record_key,source_revision_fingerprint,record_index,retrieved_at,pit_status) VALUES (?,?,?,?,?,?,?,?,?,'unresolved','unadjusted','massive',1,?,?,0,'2026-01-01T00:00:00+00:00','pit_unknown')",
                (
                    str(i),
                    "AAPL",
                    day,
                    "100",
                    "110",
                    "100",
                    str(100 + i),
                    1000,
                    "raw",
                    str(i),
                    str(i),
                ),
            )
        c.execute(
            "CREATE TABLE sec_filings(observation_id TEXT PRIMARY KEY,issuer_cik TEXT,accession_number TEXT,filing_date TEXT,pit_status TEXT,available_at TEXT,raw_payload_id TEXT)"
        )
        c.execute(
            "INSERT INTO sec_filings VALUES ('filing','0000320193','acc','2025-11-01','pit_unknown',NULL,'raw')"
        )
        c.execute(
            "CREATE TABLE financial_facts(observation_id TEXT PRIMARY KEY,issuer_cik TEXT,accession_number TEXT,filing_date TEXT,pit_status TEXT,available_at TEXT,raw_payload_id TEXT,taxonomy TEXT,concept TEXT,unit TEXT,period_kind TEXT,period_type TEXT,period_start TEXT,period_end TEXT,revision_id TEXT,value TEXT)"
        )
        for identity, filing, value in [
            ("old", "2025-11-01", "2"),
            ("amended", "2025-12-04", "3"),
        ]:
            c.execute(
                "INSERT INTO financial_facts VALUES (?,'0000320193',?,?,'pit_unknown',NULL,'raw','us-gaap','EarningsPerShareDiluted','USD/shares','duration','annual','2024-01-01','2024-12-31',?,?)",
                (identity, identity, filing, identity, value),
            )


@pytest.fixture
def recovered(tmp_path: Path) -> Path:
    path = tmp_path / "research.sqlite"
    fixture_database(path)
    assert reconcile(path)["changed_rows"] > 0
    return path
