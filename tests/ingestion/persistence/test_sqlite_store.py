"""Transactional write regressions using temporary SQLite and synthetic data."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)
from quality.test_price_bars import _approved_assignment, _normalized_capture
from quality.test_publication import _claim
from quality.test_publication_integration import (
    _corrected_price,
    _fact_quality,
)
from quality.test_sec_records import (
    _SEC,
    _columns,
    _fact_batch,
    _fact_row,
    _filing_batch,
    _quality_for_columns,
)
from quality.test_security_master import _capture, _issuer, record

from stock_radar.ingestion.contracts.price_bar import PriceBar
from stock_radar.ingestion.persistence import sec_relational
from stock_radar.ingestion.persistence.price_relational import _volume
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.provider_types import Scope
from stock_radar.ingestion.contracts.quality_pit import QualityClassification
from stock_radar.ingestion.contracts.raw_capture import (
    CommittedRawBatch,
    RawRunReceipt,
)
from stock_radar.ingestion.contracts.security_master import SecurityMaster
from stock_radar.ingestion.normalization.sec.financial_facts import (
    normalize_sec_financial_facts_fixture,
)
from stock_radar.ingestion.normalization.sec.filing_records import (
    normalize_sec_filing_records_fixture,
)
from stock_radar.ingestion.persistence.encoding import candidate_data
from stock_radar.ingestion.persistence.sqlite_store import (
    CanonicalReplayConflictError,
    CanonicalStorageError,
    InvalidCanonicalWriteError,
    SqliteCanonicalStore,
)
from stock_radar.ingestion.quality.price_bars import (
    evaluate_price_bar_quality,
    evaluate_verified_price_bar_quality,
)
from stock_radar.ingestion.quality.publication import (
    PublicationPitDecision,
    evaluate_publication_pit,
)
from stock_radar.ingestion.quality.sec_records import (
    evaluate_financial_fact_quality,
    evaluate_filing_record_quality,
)
from stock_radar.ingestion.quality.security_master import (
    evaluate_security_master_quality,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw

_TABLES = (
    "canonical_revisions",
    "canonical_observations",
    "canonical_assessments",
    "canonical_write_audit",
)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "stock-radar.sqlite"


@pytest.fixture
def price(path: Path) -> PublicationPitDecision:
    bar, raw = _normalized_capture(path)
    return evaluate_publication_pit(
        evaluate_verified_price_bar_quality(
            bar, raw, (_approved_assignment(),)
        )
    )


@pytest.fixture
def assignment(record: SecurityMaster) -> PublicationPitDecision:
    candidate = _issuer(record)
    candidate = replace(
        candidate,
        evidence=_capture(candidate.evidence, "listing-run"),
        issuer_evidence=_capture(candidate.evidence, "issuer-run"),
    )
    (quality,) = evaluate_security_master_quality((candidate,))
    return evaluate_publication_pit(quality)


def _counts(path: Path) -> tuple[int, ...]:
    with closing(sqlite3.connect(path)) as connection:
        return tuple(
            connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in _TABLES
        )


def test_additive_schema_keeps_existing_raw_evidence(
    path: Path, price: PublicationPitDecision
) -> None:
    reference = price.revision.lineage
    with closing(sqlite3.connect(path)) as connection:
        before = connection.execute(
            "SELECT * FROM sqlite_master WHERE name LIKE 'raw_%' ORDER BY name"
        ).fetchall()
    SqliteCanonicalStore(path)
    assert _counts(path) == (0, 0, 0, 0)
    with closing(sqlite3.connect(path)) as connection:
        after = connection.execute(
            "SELECT * FROM sqlite_master WHERE name LIKE 'raw_%' ORDER BY name"
        ).fetchall()
    assert before == after
    batch = SqliteRawStore(path).load_complete_batch(
        reference.run_id, reference.request_id
    )
    assert (
        batch.payloads[0].reference.raw_payload_id == reference.raw_payload_id
    )


def test_complete_raw_price_is_stored_without_identity_or_pit_promotion(
    path: Path, price: PublicationPitDecision
) -> None:
    reference = price.revision.lineage
    bar = price.quality.candidate
    store = SqliteCanonicalStore(path)
    assert (
        store.store_unresolved_price_capture(
            bar.lineage.run_id, bar.lineage.request_id
        )
        == 0
    )
    with closing(sqlite3.connect(path)) as connection:
        row = connection.execute(
            "SELECT ticker,session_date,security_id,identity_status,currency,"
            "raw_payload_id,source_timestamp_ms,source_revision_fingerprint,"
            "record_index,retrieved_at,pit_status,available_at,vwap,transaction_count "
            "FROM stock_prices WHERE ticker=? AND session_date=?",
            (bar.source_symbol, bar.trading_date.isoformat()),
        ).fetchone()
    assert row[:4] == (
        bar.source_symbol,
        bar.trading_date.isoformat(),
        None,
        "unresolved",
    )
    assert row[4] is None
    assert row[5] == reference.raw_payload_id
    assert row[6] == bar.source_timestamp_ms
    assert len(row[7]) == 64
    assert row[8] == reference.record_index
    assert row[9] == bar.lineage.ingested_at.isoformat()
    assert row[10:] == ("pit_unknown", None, None, None)


def test_price_write_preserves_exact_fields_and_replay(
    path: Path, price: PublicationPitDecision
) -> None:
    claim = _claim(price.quality)
    decision = evaluate_publication_pit(price.quality, (claim,))
    store = SqliteCanonicalStore(path)
    receipt = store.commit("price-write", (decision,))
    reopened = SqliteCanonicalStore(path)
    assert reopened.commit("price-write", (decision,)) == receipt
    assert _counts(path) == (1, 1, 1, 1)
    with closing(sqlite3.connect(path)) as connection:
        raw_id, blob = connection.execute(
            "SELECT raw_payload_id, observation_json FROM canonical_observations"
        ).fetchone()
        disposition = connection.execute(
            "SELECT quality_classification, pit_classification, available_at,"
            " assessment_json FROM canonical_assessments"
        ).fetchone()
    _assert_price_snapshot(price, raw_id, blob)
    _assert_price_assessment(
        price, claim.target.source_record_key, disposition
    )


def _assert_price_snapshot(
    decision: PublicationPitDecision, raw_id: str, blob: str
) -> None:
    candidate = decision.quality.candidate
    snapshot = json.loads(blob)
    assert raw_id == decision.revision.lineage.raw_payload_id
    assert snapshot["candidate"]["close"] == str(candidate.close)
    assert snapshot["candidate"]["lineage"]["binding_evidence_reference"] == (
        candidate.lineage.binding_evidence_reference
    )
    assert snapshot["revision"]["source_revision_fingerprint"] == (
        decision.revision.source_revision_fingerprint
    )


def _assert_price_assessment(
    decision: PublicationPitDecision, key: str, row: tuple[str, str, None, str]
) -> None:
    assert row[:3] == ("pit_unknown", "pit_unknown", None)
    stored = json.loads(row[3])
    assert [finding["code"] for finding in stored["quality"]["findings"]] == [
        finding.code.value for finding in decision.findings
    ]
    matches = stored["publication"]["evidence_references"]
    assert matches[0]["target"]["source_record_key"] == key
    assert matches[0]["timestamp"]["original"].endswith("+01:00")


def test_fixture_only_exact_decimal_and_filing_fields() -> None:
    exact = "1234567890123456789.1234567890"
    fact = _fact_quality(exact, "fixture-fact").candidate
    filing = _quality_for_columns(_columns(reportDate="2025-09-30")).candidate
    encoded = candidate_data(fact)
    assert encoded["value"] == exact
    assert Decimal(encoded["value"]).as_tuple() == Decimal(exact).as_tuple()
    fields = candidate_data(filing)
    assert fields["filing_date"] == filing.filing_date.isoformat()
    assert fields["report_date"] == "2025-09-30"
    assert fields["accession_number"] == filing.accession_number


def test_price_encoding_preserves_decimal_scale(
    price: PublicationPitDecision,
) -> None:
    original = Decimal("10.000000000000000000000000")
    candidate = replace(price.quality.candidate, open=original)
    assert candidate_data(candidate)["open"] == str(original)


def test_same_revision_different_capture_and_correction_are_append_only(
    path: Path, price: PublicationPitDecision
) -> None:
    repeated, raw = _normalized_capture(path, "repeat-run")
    repeat_quality = evaluate_verified_price_bar_quality(
        repeated, raw, (_approved_assignment(),)
    )
    corrected = _corrected_price(raw)
    store = SqliteCanonicalStore(path)
    store.commit("original", (price,))
    store.commit(
        "additional",
        tuple(map(evaluate_publication_pit, (repeat_quality, corrected))),
    )
    assert _counts(path) == (2, 3, 3, 2)
    with closing(sqlite3.connect(path)) as connection:
        captures = connection.execute(
            "SELECT revision_id, count(DISTINCT raw_payload_id)"
            " FROM canonical_observations GROUP BY revision_id"
        ).fetchall()
    assert sorted(count for _, count in captures) == [1, 2]


def test_assertion_roles_and_changed_assessments_are_preserved(
    path: Path, assignment: PublicationPitDecision
) -> None:
    store = SqliteCanonicalStore(path)
    initial = store.commit("initial", (assignment,))
    claim = _claim(assignment.quality)
    reviewed = evaluate_publication_pit(assignment.quality, (claim,))
    second = store.commit("second", (reviewed,))
    third = store.commit("third", (reviewed, reviewed))
    assert (
        initial.assessment_ids != second.assessment_ids == third.assessment_ids
    )
    assert _counts(path) == (1, 1, 2, 3)
    snapshot = _stored_json(path, "observation_json", "canonical_observations")
    assert (
        snapshot["revision"]["listing_evidence"]["capture"][1] == "listing-run"
    )
    assert (
        snapshot["revision"]["issuer_evidence"]["capture"][1] == "issuer-run"
    )


def test_invalid_decision_is_quarantined(
    path: Path, price: PublicationPitDecision
) -> None:
    bar = replace(price.quality.candidate, volume=Decimal("-1"))
    quality = evaluate_price_bar_quality(bar)
    decision = evaluate_publication_pit(quality)
    receipt = SqliteCanonicalStore(path).commit("invalid", (decision,))
    assert receipt.quarantine_count == 1 and receipt.assessment_ids == ()
    assert _counts(path) == (0, 0, 0, 1)
    (item,) = _stored_json(path, "quarantine_json", "canonical_write_audit")
    assert item["assessment"]["publication"]["classification"] == "invalid"
    assert (
        item["assessment"]["quality"]["findings"][0]["code"]
        == "negative_volume"
    )
    assert (
        item["revision"]["lineage"]["raw_payload_id"]
        == bar.lineage.raw_payload_id
    )


def _stored_json(path: Path, column: str, table: str) -> object:
    with closing(sqlite3.connect(path)) as connection:
        (encoded,) = connection.execute(
            f"SELECT {column} FROM {table}"
        ).fetchone()
    return json.loads(encoded)


@pytest.mark.parametrize("write_id", ["", "bad/path", "password:123456"])
def test_write_id_rejection_is_sanitized(
    path: Path, assignment: PublicationPitDecision, write_id: str
) -> None:
    with pytest.raises(
        InvalidCanonicalWriteError, match="^invalid canonical write ID$"
    ):
        SqliteCanonicalStore(path).commit(write_id, (assignment,))


def test_conflicting_replay_keeps_original_receipt(
    path: Path, assignment: PublicationPitDecision
) -> None:
    store = SqliteCanonicalStore(path)
    first = store.commit("fixed", (assignment,))
    changed = evaluate_publication_pit(
        assignment.quality, (_claim(assignment.quality),)
    )
    with pytest.raises(
        CanonicalReplayConflictError, match="conflicts with committed input"
    ):
        store.commit("fixed", (changed,))
    assert store.commit("fixed", (assignment,)) == first


def test_forged_eligibility_and_unissued_decisions_are_rejected(
    path: Path, assignment: PublicationPitDecision
) -> None:
    store = SqliteCanonicalStore(path)
    with pytest.raises(
        InvalidCanonicalWriteError, match="^invalid canonical decision$"
    ):
        store.commit("unissued", (replace(assignment),))
    object.__setattr__(
        assignment, "classification", QualityClassification.PIT_ELIGIBLE
    )
    with pytest.raises(
        InvalidCanonicalWriteError, match="^invalid canonical decision$"
    ):
        store.commit("forged", (assignment,))
    assert _counts(path) == (0, 0, 0, 0)


@pytest.mark.parametrize(
    "field", ["source_revision_fingerprint", "raw_payload_id", "record_index"]
)
def test_unverified_price_substitution_is_rejected(
    path: Path, price: PublicationPitDecision, field: str
) -> None:
    bar = price.quality.candidate
    if field == "source_revision_fingerprint":
        candidate = replace(bar, source_revision_fingerprint="f" * 64)
    else:
        value = 999 if field == "record_index" else "f" * 64
        candidate = replace(
            bar, lineage=replace(bar.lineage, **{field: value})
        )
    decision = evaluate_publication_pit(evaluate_price_bar_quality(candidate))
    with pytest.raises(
        InvalidCanonicalWriteError,
        match="verified canonical raw evidence required",
    ):
        SqliteCanonicalStore(path).commit("substitution", (decision,))
    assert _counts(path) == (0, 0, 0, 0)


def test_corrupt_raw_blocks_previously_issued_price(
    path: Path, price: PublicationPitDecision
) -> None:
    store = SqliteCanonicalStore(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER raw_payloads_no_update")
        connection.execute(
            "UPDATE raw_payloads SET body = zeroblob(byte_count)"
        )
    with pytest.raises(
        InvalidCanonicalWriteError,
        match="verified canonical raw evidence required",
    ):
        store.commit("corrupt", (price,))
    assert _counts(path) == (0, 0, 0, 0)


@pytest.mark.parametrize("scope", [Scope.FINANCIAL_FACTS, Scope.FILINGS])
def test_unverified_sec_window_cannot_write_canonical(
    path: Path, scope: Scope
) -> None:
    fixture = (
        _fact_batch(_fact_row())
        if scope is Scope.FINANCIAL_FACTS
        else _filing_batch(_columns())
    )
    body = json.loads(fixture.payloads[0].response.body)
    raw = SqliteRawStore(path)
    acquirer = Acquirer(
        ScriptedTransport([json_response(body)]), clock=FakeClock()
    )
    receipt = capture_raw(
        acquirer.acquire(validated_request(_SEC, scope)), raw
    )
    assert receipt.traversal_complete and not receipt.requested_window_verified
    decision = _sec_decision(fixture, receipt)
    _assert_sec_blocked(path, decision)


def _sec_decision(
    fixture: CommittedRawBatch, receipt: RawRunReceipt
) -> PublicationPitDecision:
    locator = {
        "run_id": receipt.run_id,
        "request_id": receipt.request_id,
        "raw_payload_id": receipt.raw_payload_ids[0],
    }
    if fixture.request.scope is Scope.FINANCIAL_FACTS:
        (fact,) = normalize_sec_financial_facts_fixture(fixture).facts
        quality = evaluate_financial_fact_quality(
            replace(fact, lineage=replace(fact.lineage, **locator))
        )
    else:
        (filing,) = normalize_sec_filing_records_fixture(fixture).records
        quality = evaluate_filing_record_quality(
            replace(filing, lineage=replace(filing.lineage, **locator))
        )
    return evaluate_publication_pit(quality)


def _assert_sec_blocked(path: Path, decision: PublicationPitDecision) -> None:
    assert decision.classification is QualityClassification.PIT_UNKNOWN
    with pytest.raises(
        InvalidCanonicalWriteError,
        match="verified canonical raw evidence required",
    ):
        SqliteCanonicalStore(path).commit("sec-window", (decision,))
    assert _counts(path) == (0, 0, 0, 0)


def test_audit_failure_rolls_back_and_allows_retry(
    path: Path, price: PublicationPitDecision, caplog: pytest.LogCaptureFixture
) -> None:
    store = SqliteCanonicalStore(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "CREATE TRIGGER fail_audit BEFORE INSERT ON canonical_write_audit"
            " BEGIN SELECT RAISE(ABORT, 'synthetic private details'); END"
        )
        with pytest.raises(
            CanonicalStorageError, match="^canonical storage operation failed$"
        ):
            store.commit("retry", (price,))
        assert "synthetic private details" not in caplog.text
        assert _counts(path) == (0, 0, 0, 0)
        assert connection.execute(
            "SELECT count(*) FROM raw_payloads"
        ).fetchone() == (1,)
        connection.execute("DROP TRIGGER fail_audit")
    store.commit("retry", (price,))
    assert _counts(path) == (1, 1, 1, 1)


@pytest.mark.parametrize("table", _TABLES)
def test_sql_cannot_update_delete_or_replace_history(
    path: Path, assignment: PublicationPitDecision, table: str
) -> None:
    SqliteCanonicalStore(path).commit("append-only", (assignment,))
    with closing(sqlite3.connect(path)) as connection:
        column = connection.execute(f"PRAGMA table_info({table})").fetchone()[
            1
        ]
        for statement in (
            f"UPDATE {table} SET {column} = {column}",
            f"DELETE FROM {table}",
            f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement)


def test_inconsistent_issued_revision_rejected_before_write(
    path: Path, price: PublicationPitDecision
) -> None:
    revision = replace(price.revision, source_revision_fingerprint="e" * 64)
    object.__setattr__(price.quality, "revision", revision)
    with pytest.raises(
        InvalidCanonicalWriteError, match="^invalid canonical decision$"
    ):
        SqliteCanonicalStore(path).commit("inconsistent", (price,))
    assert _counts(path) == (0, 0, 0, 0)


def test_invalid_nonfinite_candidate_keeps_findings_and_tagged_value(
    path: Path, price: PublicationPitDecision
) -> None:
    decision = _nonfinite_decision(price, "NaN")
    receipt = SqliteCanonicalStore(path).commit("nonfinite", (decision,))
    (item,) = _stored_json(path, "quarantine_json", "canonical_write_audit")
    assert receipt.quarantine_count == 1
    assert item["candidate"]["open"] == {"nonfinite_decimal_v1": "NaN"}
    assert (
        item["assessment"]["quality"]["findings"][0]["code"]
        == "invalid_decimal"
    )
    assert _counts(path) == (0, 0, 0, 1)


@pytest.mark.parametrize("record_type", ["financial_fact", "filing_record"])
def test_fixture_only_sec_schema_requires_raw_link(
    path: Path, record_type: str
) -> None:
    SqliteCanonicalStore(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        _insert_fixture_revision(connection, record_type)
        with pytest.raises(
            sqlite3.IntegrityError, match="canonical raw payload required"
        ):
            connection.execute(
                "INSERT INTO canonical_observations VALUES (?, ?, ?, NULL, ?)",
                ("fixture-observation", "fixture-id", "fixture-capture", "{}"),
            )
        connection.rollback()
    assert _counts(path) == (0, 0, 0, 0)


def _insert_fixture_revision(
    connection: sqlite3.Connection, record_type: str
) -> None:
    connection.execute(
        "INSERT INTO canonical_revisions VALUES (?, ?, ?, ?, ?, ?)",
        (
            "fixture-id",
            record_type,
            '["sec_edgar"]',
            "fixture-key",
            "fixture-fingerprint",
            1,
        ),
    )


def _nonfinite_decision(
    price: PublicationPitDecision, number: str
) -> PublicationPitDecision:
    candidate = replace(price.quality.candidate)
    object.__setattr__(candidate, "open", Decimal(number))
    return evaluate_publication_pit(evaluate_price_bar_quality(candidate))


@pytest.mark.parametrize(
    ("first", "different"), [("NaN", "Infinity"), ("Infinity", "-Infinity")]
)
def test_nonfinite_quarantine_replay_preserves_identity(
    path: Path, price: PublicationPitDecision, first: str, different: str
) -> None:
    store = SqliteCanonicalStore(path)
    initial = _nonfinite_decision(price, first)
    changed = _nonfinite_decision(price, different)
    assert initial.revision == changed.revision
    assert initial.findings == changed.findings
    receipt = store.commit("nonfinite", (initial,))
    duplicate = _nonfinite_decision(price, first)
    assert store.commit("nonfinite", (duplicate,)) == receipt
    _assert_changed_quarantine_rejected(store, changed)
    reopened = SqliteCanonicalStore(path)
    assert reopened.commit("nonfinite", (duplicate,)) == receipt
    _assert_changed_quarantine_rejected(reopened, changed)
    assert _counts(path) == (0, 0, 0, 1)
    (item,) = _stored_json(path, "quarantine_json", "canonical_write_audit")
    assert item["candidate"]["open"] == {"nonfinite_decimal_v1": first}


def _assert_changed_quarantine_rejected(
    store: SqliteCanonicalStore, changed: PublicationPitDecision
) -> None:
    with pytest.raises(CanonicalReplayConflictError) as failure:
        store.commit("nonfinite", (changed,))
    assert (
        str(failure.value)
        == "canonical write ID conflicts with committed input"
    )


def test_stock_price_projection_and_version_two_backfill(
    path: Path,
    price: PublicationPitDecision,
) -> None:
    store = SqliteCanonicalStore(path)
    receipt = store.commit("price-projection", (price,))
    with closing(sqlite3.connect(path)) as db, db:
        projected = _assert_price_projection(db, price)
        db.execute("DROP TABLE stock_prices")
        db.execute("PRAGMA user_version = 2")
    store = SqliteCanonicalStore(path)
    assert store.commit("price-projection", (price,)) == receipt
    with closing(sqlite3.connect(path)) as db, db:
        assert _assert_price_projection(db, price) == projected
        assert db.execute("PRAGMA user_version").fetchone() == (4,)
        assert db.execute(
            "SELECT type,count(*) FROM sqlite_master WHERE type IN ('table','view') GROUP BY type"
        ).fetchall() == [("table", 10)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def _assert_price_projection(
    db: sqlite3.Connection,
    price: PublicationPitDecision,
) -> tuple[object, ...]:
    bar = price.quality.candidate
    assert isinstance(bar, PriceBar)
    (values,) = db.execute(
        "SELECT ticker,session_date,open,high,low,close,volume,adjustment_status,"
        "source_timestamp_ms,raw_payload_id,pit_status,available_at FROM stock_prices"
    ).fetchall()
    assert values == (
        bar.source_symbol,
        bar.trading_date.isoformat(),
        *map(str, (bar.open, bar.high, bar.low, bar.close)),
        int(bar.volume),
        "unadjusted",
        bar.source_timestamp_ms,
        bar.lineage.raw_payload_id,
        "pit_unknown",
        None,
    )
    return tuple(values)


@pytest.mark.parametrize("target", ("stock_prices", "canonical_write_audit"))
def test_stock_projection_failure_rolls_back_canonical_write(
    path: Path,
    price: PublicationPitDecision,
    target: str,
) -> None:
    store = SqliteCanonicalStore(path)
    with closing(sqlite3.connect(path)) as db, db:
        operation = "UPDATE" if target == "stock_prices" else "INSERT"
        db.execute(
            f"CREATE TRIGGER fail_prices BEFORE {operation} ON {target} "
            "BEGIN SELECT raise(ABORT, 'fixture failure'); END"
        )
    with pytest.raises(CanonicalStorageError):
        store.commit("stock-rollback", (price,))
    assert _counts(path) == (0, 0, 0, 0)
    with closing(sqlite3.connect(path)) as db:
        prices = db.execute(
            "SELECT count(*),sum(observation_id IS NULL) FROM stock_prices"
        ).fetchone()
        assert prices[0] == 1
        assert prices[1] == 1
        assert db.execute("SELECT count(*) FROM raw_payloads").fetchone() == (
            1,
        )


def test_stock_volume_preserves_fractional_and_large_values() -> None:
    assert _volume(Decimal("21")) == 21
    assert _volume(Decimal("3.1234567890123456789")) == "3.1234567890123456789"
    assert _volume(Decimal("9223372036854775808")) == "9223372036854775808"


def test_interrupted_stock_upgrade_leaves_version_two_intact(
    path: Path,
    price: PublicationPitDecision,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    SqliteCanonicalStore(path).commit("before-interruption", (price,))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE stock_prices")
        db.execute("PRAGMA user_version = 2")
    initialize = sec_relational.initialize_stock_prices

    def fail_after_projection(db: sqlite3.Connection) -> None:
        initialize(db)
        raise sqlite3.OperationalError("fixture migration interruption")

    monkeypatch.setattr(
        sec_relational, "initialize_stock_prices", fail_after_projection
    )
    with pytest.raises(CanonicalStorageError):
        SqliteCanonicalStore(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (2,)
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name='stock_prices'"
        ).fetchall()
    assert _counts(path) == (1, 1, 1, 1)
