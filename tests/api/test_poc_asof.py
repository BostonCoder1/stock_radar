"""POC as-of reads respect simulated availability boundaries."""

import sqlite3

from stock_radar.api.main import _select_poc_facts


def _database() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE financial_facts (
            observation_id TEXT, issuer_cik TEXT, canonical_metric TEXT,
            concept TEXT, taxonomy TEXT, value TEXT, unit TEXT,
            period_kind TEXT, period_type TEXT, fiscal_year INTEGER,
            fiscal_period TEXT, period_start TEXT, period_end TEXT,
            filing_date TEXT, accession_number TEXT, revision_id TEXT
        );
        CREATE TABLE poc_financial_availability (
            observation_id TEXT, accepted_at TEXT, available_at TEXT,
            valid_from TEXT, valid_to TEXT, classification TEXT
        );
        """
    )
    return connection


def _insert_fact(
    connection: sqlite3.Connection,
    observation_id: str,
    value: str,
    period_end: str,
    available_at: str,
    valid_to: str | None,
) -> None:
    connection.execute(
        "INSERT INTO financial_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            observation_id,
            "0000320193",
            "diluted_eps",
            "EarningsPerShareDiluted",
            "us-gaap",
            value,
            "USD/shares",
            "duration",
            "quarterly",
            2025,
            "Q3",
            "2025-07-01",
            period_end,
            "2025-10-31",
            f"accession-{observation_id}",
            f"revision-{observation_id}",
        ),
    )
    connection.execute(
        "INSERT INTO poc_financial_availability VALUES (?, ?, ?, ?, ?, ?)",
        (
            observation_id,
            available_at,
            available_at,
            available_at,
            valid_to,
            "sec_acceptance_proxy",
        ),
    )


def test_as_of_uses_latest_revision_at_half_open_boundary() -> None:
    connection = _database()
    _insert_fact(
        connection,
        "old",
        "7.40",
        "2025-09-27",
        "2025-10-30T20:30:35+00:00",
        "2025-10-31T10:01:26+00:00",
    )
    _insert_fact(
        connection,
        "new",
        "7.46",
        "2025-09-27",
        "2025-10-31T10:01:26+00:00",
        None,
    )

    before, _ = _select_poc_facts(
        connection, "0000320193", "2025-10-31T10:01:25+00:00"
    )
    exact, latest = _select_poc_facts(
        connection, "0000320193", "2025-10-31T10:01:26+00:00"
    )

    assert [row["value"] for row in before] == ["7.40"]
    assert [row["value"] for row in exact] == ["7.46"]
    assert [row["value"] for row in latest] == ["7.46"]
    assert latest[0]["accession_number"] == "accession-new"


def test_as_of_preserves_period_history_and_selects_latest_period() -> None:
    connection = _database()
    _insert_fact(
        connection,
        "q2",
        "1.80",
        "2025-06-28",
        "2025-08-01T12:00:00+00:00",
        None,
    )
    _insert_fact(
        connection,
        "q3",
        "1.95",
        "2025-09-27",
        "2025-10-31T10:01:26+00:00",
        None,
    )

    history, latest = _select_poc_facts(
        connection, "0000320193", "2025-11-01T00:00:00+00:00"
    )

    assert len(history) == 2
    assert len(latest) == 1
    assert latest[0]["period_end"] == "2025-09-27"
    assert all("_latest_rank" not in row for row in history)
