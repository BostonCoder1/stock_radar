"""Verify transaction boundaries for the physical SEC projections."""

from contextlib import closing
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

import pytest

from stock_radar.ingestion.contracts.provider_types import Scope
from stock_radar.ingestion.normalization.sec.admission import (
    normalize_archived_sec_row,
)
from stock_radar.ingestion.persistence import sec_relational, sqlite_store
from stock_radar.ingestion.persistence.financial_readback import (
    FinancialFilter,
    read_financial_facts,
    read_financial_periods,
    read_sec_filings,
)
from stock_radar.ingestion.persistence.sqlite_store import (
    CanonicalStorageError,
    SqliteCanonicalStore,
)
from stock_radar.ingestion.raw_capture.sec_admission import (
    SecAdmissionSelection,
)
from test_googl_acceptance import _acquire, _sec_request
from test_nvda_acceptance import (
    ACCESSION,
    CIK,
    HIST_FIRST,
    HIST_LAST,
    _sec_capture,
    _nvda_sec_response,
)


@pytest.fixture
def evidence(
    tmp_path: Path,
) -> tuple[Path, SecAdmissionSelection, SecAdmissionSelection]:
    path = tmp_path / "canonical.sqlite"
    SqliteCanonicalStore(path)
    root = _sec_capture(path, Scope.FILINGS, "relational-root")
    facts = _sec_capture(path, Scope.FINANCIAL_FACTS, "relational-facts")
    filing = SecAdmissionSelection(
        CIK, HIST_FIRST, HIST_LAST, root, root, ACCESSION, 0
    )
    fact = replace(
        filing,
        source_payload_id=facts,
        fact_branch=("us-gaap", "Assets", "USD"),
    )
    return path, filing, fact


def _commit(
    path: Path,
    key: str,
    selection: SecAdmissionSelection,
) -> sqlite_store.CanonicalWriteReceipt:
    proof = normalize_archived_sec_row(selection, (path,)).proof
    return SqliteCanonicalStore(path).commit_archived_sec(key, proof)


def test_fresh_tables_link_later_filing_and_replay(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
) -> None:
    path, filing, fact = evidence
    receipt = _commit(path, "fact", fact)
    (unlinked,) = read_financial_facts(path, CIK)
    assert unlinked.filing_observation_id is None
    assert read_financial_periods(path, CIK)[0].period_type == "instant"
    _commit(path, "filing", filing)
    (parent,) = read_sec_filings(path, CIK)
    (linked,) = read_financial_facts(
        path, CIK, FinancialFilter(revision_id=unlinked.revision_id)
    )
    assert linked.filing_observation_id == parent.observation_id
    assert unlinked == replace(linked, filing_observation_id=None)
    assert not read_sec_filings(path, CIK, revision_id=linked.revision_id)
    assert _commit(path, "fact", fact) == receipt
    _verify_objects(path)


def _verify_objects(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db:
        assert sec_relational._object_kinds(db) == {"table": 2}
        assert db.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'"
        ).fetchone() == (10,)
        assert db.execute("PRAGMA user_version").fetchone() == (4,)
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE type='view'"
        ).fetchall()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def _simulate_legacy_views(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE stock_prices")
        for table in ("financial_facts", "sec_filings"):
            db.execute(f"DROP TABLE {table}")
            _legacy_view(db, table)
        db.execute("PRAGMA user_version = 0")


def _legacy_view(db: sqlite3.Connection, table: str) -> None:
    fields = sec_relational._columns(table)
    selections = ", ".join(
        f"{expr} AS {name}"
        for name, expr in fields.items()
        if name != "source_frame"
    )
    kind = sec_relational._TABLES[table]
    origin = sec_relational._ORIGIN.replace("?", f"'{kind}'")
    db.execute(
        f"CREATE VIEW {table} AS SELECT DISTINCT {selections} " + origin
    )


def test_migration_restores_projections_and_is_idempotent(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
) -> None:
    path, filing, fact = evidence
    filing_receipt = _commit(path, "filing", filing)
    _commit(path, "fact", fact)
    records = read_financial_facts(path, CIK), read_sec_filings(path, CIK)
    _simulate_legacy_views(path)
    store = SqliteCanonicalStore(path)
    assert records == (
        read_financial_facts(path, CIK),
        read_sec_filings(path, CIK),
    )
    assert (
        store.read_write("filing").assessment_ids
        == filing_receipt.assessment_ids
    )
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN")
        changes = db.total_changes
        sec_relational.backfill_sec_projections(db)
        assert db.total_changes == changes
    _verify_objects(path)


def test_injected_migration_failure_restores_both_views(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, filing, _ = evidence
    _commit(path, "filing", filing)
    _simulate_legacy_views(path)
    schema = tmp_path / "invalid.sql"
    schema.write_text(
        sqlite_store._SCHEMA.read_text() + "\nSELECT no_such_column;\n"
    )
    monkeypatch.setattr(sqlite_store, "_SCHEMA", schema)
    with pytest.raises(CanonicalStorageError):
        SqliteCanonicalStore(path)
    with closing(sqlite3.connect(path)) as db:
        assert sec_relational._object_kinds(db) == {"view": 2}
        assert db.execute("PRAGMA user_version").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM sec_filings").fetchone() == (
            1,
        )


@pytest.mark.parametrize("event", ("INSERT", "UPDATE OF period_type"))
def test_projection_failure_rolls_back_canonical_write(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
    event: str,
) -> None:
    path, _, fact = evidence
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            f"CREATE TRIGGER fail_projection BEFORE {event} ON financial_facts "
            "BEGIN SELECT RAISE(ABORT, 'test projection failure'); END"
        )
    with pytest.raises(CanonicalStorageError):
        _commit(path, "fact", fact)
    with closing(sqlite3.connect(path)) as db, db:
        _verify_failed_write(db)
        db.execute("DROP TRIGGER fail_projection")
    assert _commit(path, "fact", fact).assessment_ids


def _verify_failed_write(db: sqlite3.Connection) -> None:
    for table in (
        "canonical_revisions",
        "canonical_observations",
        "canonical_assessments",
        "canonical_write_audit",
        "financial_facts",
    ):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM raw_payloads").fetchone() == (2,)


def test_conflicting_projection_fails_backfill(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
) -> None:
    path, _, fact = evidence
    _commit(path, "fact", fact)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE financial_facts SET unit = 'EUR'")
        with pytest.raises(sqlite3.IntegrityError, match="differs"):
            sec_relational.backfill_sec_projections(db)
        assert db.execute("SELECT unit FROM financial_facts").fetchone() == (
            "EUR",
        )
        db.rollback()
    assert read_financial_facts(path, CIK)[0].unit == "USD"


def test_exact_decimal_and_restatements_keep_revision_identity(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
) -> None:
    path, _, fact = evidence
    amounts = ("0.123456789012345678901", "0.123456789012345678909")
    for ordinal, amount in enumerate(amounts):
        selection = _other_snapshot(path, fact, str(ordinal), amount)
        _commit(path, f"fact-{ordinal}", selection)
    rows = read_financial_facts(path, CIK, FinancialFilter(unit="USD/shares"))
    assert {row.value for row in rows} == set(map(Decimal, amounts))
    assert {row.source_frame for row in rows} == {"CY2025Q3"}
    assert {(row.period_kind, row.fiscal_period) for row in rows} == {
        ("duration", "FY")
    }
    assert len({row.revision_id for row in rows}) == 2
    assert len({row.source_record_key for row in rows}) == 1


def _other_snapshot(
    path: Path,
    fact: SecAdmissionSelection,
    ordinal: str,
    amount: str,
) -> SecAdmissionSelection:
    response = _nvda_sec_response(Scope.FINANCIAL_FACTS)
    data = json.loads(response.body)
    concepts = data["facts"]["us-gaap"]
    row = concepts.pop("Assets")["units"]["USD"][0]
    row.update(
        start="2025-07-01",
        fy=2025,
        fp="FY",
        frame="CY2025Q3",
        val="FIXTURE_VALUE",
    )
    concepts["EarningsPerShareDiluted"] = {"units": {"USD/shares": [row]}}
    body = json.dumps(data).replace('"FIXTURE_VALUE"', amount).encode()
    payload = _modified_capture(path, Scope.FINANCIAL_FACTS, ordinal, body)
    return replace(
        fact,
        source_payload_id=payload,
        fact_branch=("us-gaap", "EarningsPerShareDiluted", "USD/shares"),
    )


def test_filing_amendment_keeps_separate_accession(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
) -> None:
    path, filing, _ = evidence
    _commit(path, "original", filing)
    amendment = _amendment(path, filing)
    accession = amendment.accession
    _commit(path, "amendment", amendment)
    assert {x.form_type for x in read_sec_filings(path, CIK)} == {
        "10-K",
        "10-K/A",
    }
    assert read_sec_filings(path, CIK, accession)[0].form_type == "10-K/A"


def _amendment(
    path: Path, filing: SecAdmissionSelection
) -> SecAdmissionSelection:
    response = _nvda_sec_response(Scope.FILINGS)
    data = json.loads(response.body)
    columns = data["filings"]["recent"]
    columns["form"][1] = "10-K/A"
    accession = columns["accessionNumber"][1]
    body = json.dumps(data).encode()
    payload = _modified_capture(path, Scope.FILINGS, "revised-root", body)
    return replace(
        filing,
        root_payload_id=payload,
        source_payload_id=payload,
        accession=accession,
        row_index=1,
    )


def _modified_capture(path: Path, scope: Scope, name: str, body: bytes) -> str:
    base = _sec_request(scope, name)
    request = replace(base, request=replace(base.request, ciks=(CIK,)))
    response = replace(_nvda_sec_response(scope), body=body)
    payload, _ = _acquire(path, request, response)
    return payload


def test_filing_links_require_exact_issuer_and_unambiguous_parent(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
) -> None:
    path, filing, fact = evidence
    _commit(path, "filing", filing)
    _commit(path, "fact", fact)
    assert read_financial_facts(path, CIK)[0].filing_observation_id
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("UPDATE financial_facts SET issuer_cik = '0000019617'")
    root = _sec_capture(path, Scope.FILINGS, "second-root")
    second = replace(filing, root_payload_id=root, source_payload_id=root)
    _commit(path, "second-filing", second)
    assert len(read_sec_filings(path, CIK, ACCESSION)) == 2
    assert read_financial_facts(path, CIK)[0].filing_observation_id is None


def test_version_one_upgrades_in_place(
    evidence: tuple[Path, SecAdmissionSelection, SecAdmissionSelection],
) -> None:
    path, filing, fact = evidence
    _commit(path, "filing", filing)
    _commit(path, "fact", fact)
    before = read_financial_periods(path, CIK), read_sec_filings(path, CIK)
    _simulate_version_one(path)
    SqliteCanonicalStore(path)
    assert (
        read_financial_periods(path, CIK),
        read_sec_filings(path, CIK),
    ) == before
    unchanged = path.read_bytes()
    SqliteCanonicalStore(path)
    assert path.read_bytes() == unchanged
    _verify_objects(path)


def _simulate_version_one(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE stock_prices")
        db.execute("BEGIN")
        for statement in sec_relational._EXTENSION_SQL:
            db.execute("DROP INDEX " + statement.split()[2])
        for table in sec_relational._TABLES:
            columns = sec_relational._IDENTITY_COLUMNS
            if table == "financial_facts":
                columns += sec_relational._FISCAL_COLUMNS
            for definition in reversed(columns):
                column = definition.split()[0]
                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        db.execute("PRAGMA user_version = 1")
