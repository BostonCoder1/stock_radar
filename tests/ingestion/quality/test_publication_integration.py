"""Exercise the publication handoff with synthetic normalized revisions."""

import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from acquisition_helpers import (
    FakeClock,
    ScriptedTransport,
    json_response,
    validated_request,
)
from quality.test_price_bars import (
    _STAMP,
    _approved_assignment,
    _normalized_capture,
    _projected_binding,
    bar,
    lineage,
)
from quality.test_publication import _claim
from quality.test_sec_records import (
    _SECOND,
    _columns,
    _fact_batch,
    _fact_row,
    _quality_for_columns,
)
from quality.test_security_master import _issuer, record

from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.contracts.price_bar import PriceBar
from stock_radar.ingestion.contracts.quality_pit import (
    PriceBarProvenance,
    QualityClassification,
    QualityPitResult,
    RecordType,
)
from stock_radar.ingestion.contracts.security_master import SecurityMaster
from stock_radar.ingestion.normalization.massive_price_bars import (
    normalize_massive_price_bars,
)
from stock_radar.ingestion.normalization.sec.financial_facts import (
    normalize_sec_financial_facts_fixture,
)
from stock_radar.ingestion.quality.price_bars import (
    evaluate_price_bar_quality,
    evaluate_verified_price_bar_quality,
)
from stock_radar.ingestion.quality.publication import (
    PublicationPitReason,
    evaluate_publication_pit,
)
from stock_radar.ingestion.quality.sec_records import (
    evaluate_financial_fact_quality_fixture,
)
from stock_radar.ingestion.quality.security_master import (
    evaluate_security_master_quality,
)
from stock_radar.ingestion.raw_capture.sqlite_store import SqliteRawStore
from stock_radar.ingestion.raw_capture.workflow import capture_raw


def _corrected_price(store: SqliteRawStore) -> QualityPitResult:
    values = {"o": 10, "h": 11, "l": 10, "c": 10, "v": 0, "t": _STAMP}
    response = json_response({"status": "OK", "results": [values]})
    acquirer = Acquirer(ScriptedTransport([response]), clock=FakeClock())
    validated = validated_request()
    request = replace(
        validated, request=replace(validated.request, run_id="correction")
    )
    receipt = capture_raw(acquirer.acquire(request), store)
    normalized = normalize_massive_price_bars(
        store, receipt.run_id, receipt.request_id, (_projected_binding(),)
    )
    (corrected,) = normalized.bars
    return evaluate_verified_price_bar_quality(
        corrected, store, (_approved_assignment(),)
    )


@pytest.fixture
def price_revisions(
    tmp_path: Path,
) -> tuple[QualityPitResult, QualityPitResult]:
    original, store = _normalized_capture(tmp_path / "raw.sqlite")
    first = evaluate_verified_price_bar_quality(
        original, store, (_approved_assignment(),)
    )
    corrected = _corrected_price(store)
    assert (
        first.revision.source_record_key
        == corrected.revision.source_record_key
    )
    assert (
        first.provenance
        is corrected.provenance
        is (PriceBarProvenance.RAW_VERIFIED_IDENTITY_AUTHORITY_UNVERIFIED)
    )
    return first, corrected


def _fact_quality(number: str, run_id: str) -> QualityPitResult:
    batch = _fact_batch(_fact_row(), number=number, run_id=run_id)
    (candidate,) = normalize_sec_financial_facts_fixture(batch).facts
    return evaluate_financial_fact_quality_fixture(candidate, batch)


@pytest.fixture
def fact_revisions() -> tuple[QualityPitResult, QualityPitResult]:
    first = _fact_quality("100.01", "facts-original")
    corrected = _fact_quality("100.02", "facts-correction")
    assert (
        first.revision.source_record_key
        == corrected.revision.source_record_key
    )
    return first, corrected


@pytest.fixture
def filing_revisions() -> tuple[QualityPitResult, QualityPitResult]:
    return (
        _quality_for_columns(_columns()),
        _quality_for_columns(_columns(accessionNumber=_SECOND, form="10-K/A")),
    )


@pytest.fixture
def identity_revisions(
    record: SecurityMaster,
) -> tuple[QualityPitResult, QualityPitResult]:
    original = _issuer(record)
    changed = replace(
        original, evidence=replace(original.evidence, revision="v2")
    )
    (first,) = evaluate_security_master_quality((original,))
    (revised,) = evaluate_security_master_quality((changed,))
    assert first.revision.issuer_evidence == revised.revision.issuer_evidence
    assert first.revision.listing_evidence != revised.revision.listing_evidence
    return first, revised


@pytest.mark.parametrize(
    ("fixture", "record_type"),
    [
        ("price_revisions", RecordType.PRICE_BAR),
        ("fact_revisions", RecordType.FINANCIAL_FACT),
        ("filing_revisions", RecordType.FILING_RECORD),
        ("identity_revisions", RecordType.SECURITY_MASTER),
    ],
)
def test_quality_handoff_keeps_each_revision_and_its_claims(
    request: pytest.FixtureRequest, fixture: str, record_type: RecordType
) -> None:
    first, revised = request.getfixturevalue(fixture)
    assert first.revision != revised.revision
    same_content = record_type is RecordType.SECURITY_MASTER
    assert same_content == (
        first.revision.source_revision_fingerprint
        == revised.revision.source_revision_fingerprint
    )
    for quality, unrelated in ((first, revised), (revised, first)):
        assert quality.revision.record_type is record_type
        _assert_isolated_handoff(quality, unrelated)


def _assert_isolated_handoff(
    quality: QualityPitResult, unrelated: QualityPitResult
) -> None:
    matching, other = _claim(quality), _claim(unrelated)
    claims = (other, matching, matching)
    decision = evaluate_publication_pit(quality, claims)
    assert decision == evaluate_publication_pit(quality, claims[::-1])
    assert decision.quality is quality
    assert decision.quality.candidate is quality.candidate
    assert decision.findings is quality.findings
    assert decision.revision is quality.revision
    assert decision.evidence_references == (matching,)
    assert decision.evidence_references[0].target is quality.revision
    assert (
        decision.reason is PublicationPitReason.UNVERIFIED_PUBLICATION_CLAIMS
    )
    assert decision.classification is QualityClassification.PIT_UNKNOWN
    assert decision.available_at is decision.verified_semantics is None
    unmatched = evaluate_publication_pit(quality, (other,))
    assert unmatched.reason is PublicationPitReason.NO_EXACT_REVISION_MATCH
    assert unmatched.evidence_references == ()
    assert unmatched.available_at is None


def test_repeated_capture_preserves_the_exact_claim_lineage() -> None:
    first = _fact_quality("100.01", "facts-first")
    repeated = _fact_quality("100.01", "facts-repeat")
    assert (
        first.revision.source_record_key == repeated.revision.source_record_key
    )
    assert (
        first.revision.source_revision_fingerprint
        == repeated.revision.source_revision_fingerprint
    )
    assert first.revision.lineage != repeated.revision.lineage
    _assert_isolated_handoff(first, repeated)
    _assert_isolated_handoff(repeated, first)


def test_identity_conflicts_remain_invalid_through_publication(
    record: SecurityMaster,
) -> None:
    peer = replace(record, security_id="conflicting-security")
    results = evaluate_security_master_quality((record, peer))
    claims = tuple(_claim(result) for result in results)
    for quality in results:
        decision = evaluate_publication_pit(quality, claims)
        assert decision.classification is QualityClassification.INVALID
        assert decision.reason is PublicationPitReason.QUALITY_INVALID
        assert decision.findings is quality.findings
        assert decision.revision is quality.revision
        assert decision.available_at is None


def test_external_metadata_allowlist_excludes_original_lineage(
    bar: PriceBar,
) -> None:
    marker = "authorization:Bearer.SYNTHETIC"
    candidate = replace(bar, lineage=replace(bar.lineage, request_id=marker))
    decision = evaluate_publication_pit(evaluate_price_bar_quality(candidate))
    assert marker in repr(asdict(decision))
    metadata = {
        "classification": decision.classification.value,
        "reason": decision.reason.value,
        "policy_version": decision.policy_version,
        "available_at": decision.available_at,
    }
    assert marker not in json.dumps(metadata)
    assert metadata == {
        "classification": "pit_unknown",
        "reason": "no_publication_claims",
        "policy_version": "publication-pit-v1",
        "available_at": None,
    }
