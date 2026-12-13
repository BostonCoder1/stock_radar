"""Offline identity enrichment preserves issuer rows and historical bounds."""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import shutil
import sqlite3
import subprocess

import pytest

from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    SecurityMaster,
)
from stock_radar.ingestion.persistence import financial_identity as identity
from stock_radar.ingestion.persistence.financial_readback import (
    FinancialPeriodRow,
    read_financial_periods,
    read_sec_filings,
)
from stock_radar.ingestion.persistence.sqlite_store import SqliteCanonicalStore
from stock_radar.ingestion.quality.publication import evaluate_publication_pit
from stock_radar.ingestion.quality.security_master import (
    evaluate_security_master_quality,
)
from persistence.test_fiscal_readback import MSFT, database
from test_sec_issuer_resolution import NOW, _archive

POINT = date(2026, 9, 30)


def _assertion(
    symbol: str, security: str, day: date, cik: str = MSFT
) -> SecurityMaster:
    listing = IdentityEvidence("fixture", security, "v1", "listing", day, day)
    issuer = replace(
        listing,
        assertion_id=f"issuer-{security}",
        evidence_reference="fixture-issuer",
    )
    return SecurityMaster(
        security,
        Provider.MASSIVE,
        symbol,
        security,
        listing,
        "XNAS",
        "USD",
        day,
        day,
        cik,
        issuer,
    )


def _commit(path: Path, assignment: SecurityMaster) -> None:
    (quality,) = evaluate_security_master_quality((assignment,))
    decision = evaluate_publication_pit(quality)
    SqliteCanonicalStore(path).commit("identity-point", (decision,))


def test_point_evidence_and_reference_name_keep_original_rows(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = _archive(
        tmp_path / "mapping", [[789019, "Microsoft Corp", "MSFT", "Nasdaq"]]
    )
    monkeypatch.setattr(
        identity, "approved_sec_mapping", lambda evidence: archive
    )
    _commit(database, _assertion("MSFT", "class-a", POINT))
    before = database.read_bytes()
    _check_facts(read_financial_periods(database, MSFT))
    _check_filings(database)
    assert database.read_bytes() == before


def _check_facts(facts: tuple[FinancialPeriodRow, ...]) -> None:
    assert len(facts) == len({row.observation_id for row in facts}) == 11
    assert {
        (row.ticker, row.identity_status)
        for row in facts
        if row.period_end == POINT
    } == {("MSFT", "historical_verified")}
    assert all(row.ticker is None for row in facts if row.period_end != POINT)
    assert {row.company_name for row in facts} == {"Microsoft Corp"}
    assert {row.reference_ticker_date for row in facts} == {NOW.date()}
    assert {row.value for row in facts} == {Decimal("4.920000000000000001")}


def _check_filings(database: Path) -> None:
    filings = read_sec_filings(database, MSFT)
    assert len(filings) == len({row.observation_id for row in filings}) == 6
    assert all(
        row.ticker is None and row.reference_ticker == "MSFT"
        for row in filings
    )
    assert all(
        row.issuer_cik == MSFT and row.company_name == "Microsoft Corp"
        for row in filings
    )
    assert not read_sec_filings(database, MSFT, as_of=NOW)


def test_multiple_and_conflicting_securities_remain_unresolved() -> None:
    first = _assertion("CLASSA", "class-a", POINT)
    second = _assertion("CLASSB", "class-b", POINT)
    assert identity._ticker((first, second), MSFT, POINT, None) == (
        None,
        "multiple_candidate_securities",
    )
    conflict = replace(second, source_symbol=first.source_symbol)
    assert identity._ticker((first, conflict), MSFT, POINT, None) == (
        None,
        "conflicting_issuer_security_evidence",
    )
    later = _assertion("CLASSA", "class-a", date(2026, 12, 1))
    assert identity._ticker((first, later), MSFT, date(2026, 10, 1), None) == (
        None,
        "historical_effective_interval_unknown",
    )


def test_reference_name_changes_are_dated_and_share_classes_preserved(
    tmp_path: Path,
) -> None:
    earlier = datetime(2025, 12, 10, tzinfo=timezone.utc)
    old = _archive(
        tmp_path / "old",
        [[789019, "Old Name", "ONE", "Nasdaq"]],
        retrieved_at_utc=earlier.isoformat(),
    )
    labels = [
        [789019, "New Name", symbol, "Nasdaq"] for symbol in ("ONE", "TWO")
    ]
    new = _archive(tmp_path / "new", labels)
    assert (
        identity._approved_references((old, new), earlier)[MSFT].name
        == "Old Name"
    )
    found = identity._approved_references((old, new), NOW)[MSFT]
    assert found.name == "New Name" and found.observed == NOW.date()
    _check_reference_candidates(found)


def _check_reference_candidates(found: identity._Reference) -> None:
    _, _, ticker, observed, symbols = identity._reference_fields(found)
    assert ticker is None and observed == NOW.date().isoformat()
    assert symbols == '["ONE", "TWO"]'
    assert identity._ticker((), MSFT, POINT, found) == (
        None,
        "multiple_candidate_securities",
    )
    assert identity._ticker((), "0001234567", POINT, None) == (
        None,
        "no_verified_mapping",
    )


def test_unverified_snapshot_supplies_no_identity(tmp_path: Path) -> None:
    archive = _archive(tmp_path, [[789019, "Microsoft", "MSFT", "Nasdaq"]])
    archive.body.write_bytes(b"{}")
    assert identity._approved_references((archive,), NOW) == {}


@pytest.fixture
def terminal_database(
    database: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    if shutil.which("sqlite3") is None:
        pytest.skip("native SQLite terminal unavailable")
    archive = _archive(
        tmp_path / "terminal-mapping",
        [[789019, "Microsoft Corp", "MSFT", "Nasdaq"]],
    )
    monkeypatch.setattr(
        identity, "approved_sec_mapping", lambda evidence: archive
    )
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("BEGIN")
        identity.refresh_sec_identities(db)
    return database


def test_native_terminal_queries_both_physical_tables(
    terminal_database: Path,
) -> None:
    before = terminal_database.read_bytes()
    sql = """
    SELECT company_name, reference_ticker, reference_ticker_date, ticker,
           count(*) AS facts, count(DISTINCT observation_id) AS unique_facts
    FROM financial_facts WHERE issuer_cik = '0000789019';
    SELECT company_name, reference_ticker, ticker, count(*) AS filings
    FROM sec_filings WHERE issuer_cik = '0000789019';
    """
    result = _native_sql(terminal_database, sql)
    assert result.returncode == 0
    output = result.stdout
    assert output.count("Microsoft Corp") == 2
    assert "MSFT" in output and NOW.date().isoformat() in output
    assert "NULL" in output and "unique_facts" in output
    assert terminal_database.read_bytes() == before


def test_native_terminal_rejects_writes(terminal_database: Path) -> None:
    before = terminal_database.read_bytes()
    result = _native_sql(terminal_database, "DELETE FROM financial_facts;")
    assert result.returncode != 0
    assert "readonly database" in result.stderr
    assert terminal_database.read_bytes() == before


def _native_sql(path: Path, sql: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "sqlite3",
            "-readonly",
            "-bail",
            "-header",
            "-box",
            "-nullvalue",
            "NULL",
            str(path),
        ],
        input=sql,
        capture_output=True,
        text=True,
        check=False,
    )
