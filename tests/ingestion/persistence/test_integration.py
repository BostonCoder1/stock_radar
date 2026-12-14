"""Exercise v1 SQLite readback with verified and fixture-only inputs."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from quality.test_price_bars import _approved_assignment, _normalized_capture
from quality.test_publication import _claim
from quality.test_publication_integration import (
    _corrected_price,
    _fact_quality,
)
from quality.test_sec_records import _SECOND, _columns, _quality_for_columns
from quality.test_security_master import (
    _capture,
    _issuer,
    _later_assignment,
    record,
)

from stock_radar.ingestion.contracts.financial_fact import FinancialFact
from stock_radar.ingestion.contracts.price_bar import PriceBar
from stock_radar.ingestion.contracts.quality_pit import (
    QualityClassification,
    QualityPitResult,
)
from stock_radar.ingestion.contracts.security_master import SecurityMaster
from stock_radar.ingestion.persistence.decoding import (
    QuarantinedDecision,
    RecordedQuality,
    StoredAssessment,
    decode_disposition,
    decode_observation,
)
from stock_radar.ingestion.persistence.encoding import (
    assessment_data,
    candidate_data,
    json_text,
    revision_data,
)
from stock_radar.ingestion.persistence.sqlite_store import (
    CanonicalReadIntegrityError,
    CanonicalRecordNotFoundError,
    CanonicalReplayConflictError,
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
from stock_radar.ingestion.quality.security_master import (
    evaluate_security_master_quality,
)


@pytest.fixture
def verified_price(tmp_path: Path) -> tuple[Path, QualityPitResult]:
    path = tmp_path / "stock-radar.sqlite"
    bar, raw = _normalized_capture(path)
    candidate = replace(bar, close=Decimal("11.000000000000000000"))
    quality = evaluate_verified_price_bar_quality(
        candidate, raw, (_approved_assignment(),)
    )
    return path, quality


def _assert_assessment(
    row: StoredAssessment, decision: PublicationPitDecision
) -> None:
    assert row.candidate == decision.quality.candidate
    assert row.revision == decision.revision
    disposition = row.disposition
    _assert_recorded_quality(disposition.quality, decision.quality)
    assert disposition.classification is QualityClassification.PIT_UNKNOWN
    assert disposition.reason is decision.reason
    assert disposition.available_at is disposition.verified_semantics is None
    assert disposition.policy_version == decision.policy_version
    assert disposition.schema_version == decision.schema_version
    assert disposition.claims == decision.claims
    assert disposition.evidence_references == decision.evidence_references


def _assert_recorded_quality(
    recorded: RecordedQuality, original: QualityPitResult
) -> None:
    assert recorded.findings == original.findings
    assert recorded.reasons == original.reasons
    assert recorded.policy_version == original.policy_version
    assert recorded.schema_version == original.schema_version
    assert recorded.recorded_provenance is original.provenance
    assert recorded.evidence_references == original.evidence_references
    assert (
        recorded.corroborating_filing_revisions
        == original.corroborating_filing_revisions
    )


def test_massive_reopen_round_trip_and_replay(
    verified_price: tuple[Path, QualityPitResult],
) -> None:
    path, quality = verified_price
    decision = evaluate_publication_pit(quality, (_claim(quality),))
    receipt = SqliteCanonicalStore(path).commit("price", (decision,))
    store = SqliteCanonicalStore(path)
    (assessment_id,) = receipt.assessment_ids
    row = store.read_assessment(assessment_id)
    _assert_assessment(row, decision)
    assert store.read_revision(row.revision_id) == (row,)
    assert isinstance(row.candidate, PriceBar)
    assert (
        row.candidate.close.as_tuple()
        == Decimal("11.000000000000000000").as_tuple()
    )
    assert store.read_write("price").committed_at == receipt.committed_at
    assert store.commit("price", (decision,)) == receipt
    with pytest.raises(CanonicalReplayConflictError):
        store.commit("price", (evaluate_publication_pit(quality),))
    with pytest.raises(InvalidCanonicalWriteError):
        store.commit("unissued", (row.disposition,))


def test_price_revision_capture_and_assessment_history(tmp_path: Path) -> None:
    path = tmp_path / "price-history.sqlite"
    first, _ = _normalized_capture(path)
    second, raw = _normalized_capture(path, "price-repeat")
    original, repeated = (
        evaluate_verified_price_bar_quality(
            bar, raw, (_approved_assignment(),)
        )
        for bar in (first, second)
    )
    corrected = _corrected_price(raw)
    baseline, duplicate, revision = tuple(
        map(evaluate_publication_pit, (original, repeated, corrected))
    )
    enriched = evaluate_publication_pit(original, (_claim(original),))
    decisions = (baseline, duplicate, revision, enriched)
    receipt = SqliteCanonicalStore(path).commit("history", decisions)
    store = SqliteCanonicalStore(path)
    rows = tuple(map(store.read_assessment, receipt.assessment_ids))
    _assert_price_history(store, rows)
    assert store.read_write("history").assessment_ids == receipt.assessment_ids


def _assert_price_history(
    store: SqliteCanonicalStore, rows: tuple[StoredAssessment, ...]
) -> None:
    assert len({row.revision_id for row in rows}) == 2
    assert len({row.revision.source_record_key for row in rows}) == 1
    assert len({row.observation_id for row in rows}) == 3
    revisions = {row.revision_id for row in rows}
    assert sorted(len(store.read_revision(key)) for key in revisions) == [1, 3]
    assert len({row.revision.lineage.raw_payload_id for row in rows}) == 3


@pytest.mark.parametrize(
    "ticker,security_id", [("NEW", "security-a"), ("CLASS.A", "security-b")]
)
def test_assertion_roles_and_ticker_history(
    tmp_path: Path,
    record: SecurityMaster,
    ticker: str,
    security_id: str,
) -> None:
    historical = _later_assignment(record, ticker, security_id)
    original = _with_capture_roles(record)
    quality = evaluate_security_master_quality((original, historical))
    decisions = tuple(map(evaluate_publication_pit, quality))
    path = tmp_path / "identity.sqlite"
    receipt = SqliteCanonicalStore(path).commit("identity", decisions)
    store = SqliteCanonicalStore(path)
    rows = tuple(map(store.read_assessment, receipt.assessment_ids))
    assert {row.candidate for row in rows} == {original, historical}
    for row in rows:
        decision = next(
            item for item in decisions if item.revision == row.revision
        )
        _assert_assessment(row, decision)
    first = next(row for row in rows if row.candidate == original)
    assert first.revision.listing_evidence.capture[1] == "listing-run"
    assert first.revision.issuer_evidence.capture[1] == "issuer-run"


def _with_capture_roles(record: SecurityMaster) -> SecurityMaster:
    candidate = _issuer(record)
    return replace(
        candidate,
        evidence=_capture(candidate.evidence, "listing-run"),
        issuer_evidence=_capture(candidate.issuer_evidence, "issuer-run"),
    )


@pytest.mark.parametrize("kind", ["financial_fact", "filing_record"])
def test_sec_fixture_only_typed_codec_preserves_revisions(
    kind: str, tmp_path: Path
) -> None:
    first, changed = _sec_fixture_revisions(kind)
    assert first.revision != changed.revision
    store = SqliteCanonicalStore(tmp_path / "sec.sqlite")
    for quality in (first, changed):
        decision = evaluate_publication_pit(quality, (_claim(quality),))
        _assert_fixture_roundtrip(decision)
        with pytest.raises(InvalidCanonicalWriteError):
            store.commit("sec-fixture", (decision,))
    with pytest.raises(CanonicalRecordNotFoundError):
        store.read_write("sec-fixture")


def _sec_fixture_revisions(
    kind: str,
) -> tuple[QualityPitResult, QualityPitResult]:
    if kind == "financial_fact":
        return (
            _fact_quality("1234567890123456789.1234567890", "first"),
            _fact_quality("1234567890123456789.1234567891", "revised"),
        )
    return (
        _quality_for_columns(_columns()),
        _quality_for_columns(_columns(accessionNumber=_SECOND, form="10-K/A")),
    )


def _assert_fixture_roundtrip(decision: PublicationPitDecision) -> None:
    original = decision.quality.candidate
    blob = json_text(
        {
            "encoding_version": 1,
            "candidate": candidate_data(original),
            "revision": revision_data(decision.revision),
        }
    )
    candidate, revision = decode_observation(blob)
    assert (candidate, revision) == (original, decision.revision)
    disposition = decode_disposition(
        json_text(assessment_data(decision)), revision, candidate
    )
    assert disposition.evidence_references == decision.evidence_references
    assert disposition.quality.findings == decision.findings
    if isinstance(original, FinancialFact) and isinstance(
        candidate, FinancialFact
    ):
        assert candidate.value.as_tuple() == original.value.as_tuple()


def test_quarantined_inputs_stay_in_audit(
    verified_price: tuple[Path, QualityPitResult],
) -> None:
    path, quality = verified_price
    decisions = tuple(
        _invalid_price(quality, number)
        for number in ("NaN", "Infinity", "-Infinity")
    )
    receipt = SqliteCanonicalStore(path).commit("invalid", decisions)
    store = SqliteCanonicalStore(path)
    audit = store.read_write("invalid")
    assert not audit.assessment_ids
    _assert_quarantine(audit.quarantine, decisions[0])
    assert store.commit("invalid", decisions[::-1]) == receipt


def _assert_quarantine(
    quarantine: tuple[QuarantinedDecision, ...],
    original: PublicationPitDecision,
) -> None:
    assert {
        json.loads(item.candidate_snapshot_json)["open"][
            "nonfinite_decimal_v1"
        ]
        for item in quarantine
    } == {"NaN", "Infinity", "-Infinity"}
    assert all(item.revision == original.revision for item in quarantine)
    assert all(
        item.disposition.classification is QualityClassification.INVALID
        for item in quarantine
    )
    assert all(
        item.disposition.quality.findings == original.findings
        for item in quarantine
    )


def _invalid_price(
    quality: QualityPitResult, number: str
) -> PublicationPitDecision:
    candidate = replace(quality.candidate)
    object.__setattr__(candidate, "open", Decimal(number))
    return evaluate_publication_pit(evaluate_price_bar_quality(candidate))


@pytest.mark.parametrize("column", ["encoding_version", "open"])
def test_corrupt_observation_fails_closed(
    verified_price: tuple[Path, QualityPitResult], column: str
) -> None:
    path, quality = verified_price
    store = SqliteCanonicalStore(path)
    receipt = store.commit("verified", (evaluate_publication_pit(quality),))
    _tamper_observation(path, column)
    with pytest.raises(
        CanonicalReadIntegrityError, match="^invalid stored canonical data$"
    ):
        store.read_assessment(receipt.assessment_ids[0])
    with pytest.raises(
        CanonicalReadIntegrityError, match="^invalid stored canonical data$"
    ):
        store.read_write("verified")


def _tamper_observation(path: Path, column: str) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TRIGGER canonical_observations_no_update")
        (original,) = connection.execute(
            "SELECT observation_json FROM canonical_observations"
        ).fetchone()
        data = json.loads(original)
        if column == "encoding_version":
            data[column] = 999
        else:
            data["candidate"][column] = "10.99"
        connection.execute(
            "UPDATE canonical_observations SET observation_json = ?",
            (json_text(data),),
        )


def test_missing_read_errors_are_sanitized(tmp_path: Path) -> None:
    store = SqliteCanonicalStore(tmp_path / "empty.sqlite")
    marker = "password:SYNTHETIC"
    for read in (store.read_assessment, store.read_revision, store.read_write):
        with pytest.raises(CanonicalRecordNotFoundError) as caught:
            read(marker)
        assert marker not in str(caught.value)


def test_mixed_write_audit_links_only_admitted_assessment(
    verified_price: tuple[Path, QualityPitResult],
) -> None:
    path, quality = verified_price
    accepted = evaluate_publication_pit(quality)
    invalid = _invalid_price(quality, "-Infinity")
    store = SqliteCanonicalStore(path)
    receipt = store.commit("mixed", (invalid, accepted))
    audit = store.read_write("mixed")
    assert audit.assessment_ids == receipt.assessment_ids
    assert len(audit.assessment_ids) == len(audit.quarantine) == 1
    assert (
        audit.quarantine[0].disposition.classification
        is QualityClassification.INVALID
    )
    _assert_assessment(
        store.read_assessment(audit.assessment_ids[0]), accepted
    )
