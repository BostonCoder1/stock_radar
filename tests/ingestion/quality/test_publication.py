"""5D-B matching and fail-closed classification with synthetic records."""

from dataclasses import FrozenInstanceError, replace
from decimal import Decimal

import pytest

from stock_radar.ingestion.contracts.filing_record import FilingRecord
from stock_radar.ingestion.contracts.price_bar import PriceBar
from stock_radar.ingestion.contracts.publication_evidence import (
    PublicationArtifactRef,
    PublicationClaim,
    PublicationSemantics,
    PublicationTimestamp,
    TimestampPrecision,
)
from stock_radar.ingestion.contracts.quality_pit import (
    QualityClassification,
    QualityPitResult,
)
from stock_radar.ingestion.contracts.security_master import SecurityMaster
from stock_radar.ingestion.quality.price_bars import evaluate_price_bar_quality
from stock_radar.ingestion.quality.publication import (
    PublicationPitDecision,
    PublicationPitReason,
    evaluate_publication_pit,
)
from stock_radar.ingestion.quality.sec_records import (
    evaluate_financial_fact_quality,
    evaluate_filing_record_quality,
)
from stock_radar.ingestion.quality.security_master import (
    evaluate_security_master_quality,
)

from quality.test_price_bars import bar, lineage
from quality.test_sec_records import (
    _columns,
    _quality_for_columns,
    fact,
    filing,
)
from quality.test_security_master import record


def _claim(result: QualityPitResult) -> PublicationClaim:
    return PublicationClaim(
        result.revision,
        PublicationSemantics.ORIGINAL_RELEASE,
        "synthetic-authority",
        PublicationArtifactRef("synthetic-source", "artifact:v1"),
        PublicationTimestamp(
            "2026-03-01T08:00:00+01:00", TimestampPrecision.SECOND
        ),
    )


@pytest.fixture(
    params=[
        ("bar", evaluate_price_bar_quality),
        ("fact", evaluate_financial_fact_quality),
        ("filing", evaluate_filing_record_quality),
    ]
)
def quality(request: pytest.FixtureRequest) -> QualityPitResult:
    name, evaluator = request.param
    return evaluator(request.getfixturevalue(name))


def _assert_unknown(decision: PublicationPitDecision) -> None:
    assert decision.classification is QualityClassification.PIT_UNKNOWN
    assert decision.available_at is None
    assert decision.verified_semantics is None


@pytest.mark.parametrize("semantics", list(PublicationSemantics))
def test_exact_claim_preserves_source_and_semantics_without_trust(
    quality: QualityPitResult, semantics: PublicationSemantics
) -> None:
    claim = replace(_claim(quality), semantics=semantics)
    decision = evaluate_publication_pit(quality, (claim,))
    _assert_unknown(decision)
    assert decision.is_evaluator_issued
    assert (
        decision.quality is quality and decision.revision is quality.revision
    )
    assert decision.findings is quality.findings
    assert decision.evidence_references == (claim,)
    assert decision.evidence_references[0].semantics is semantics
    assert (
        decision.reason is PublicationPitReason.UNVERIFIED_PUBLICATION_CLAIMS
    )


def test_missing_claims_stays_unknown(bar: PriceBar) -> None:
    decision = evaluate_publication_pit(evaluate_price_bar_quality(bar))
    _assert_unknown(decision)
    assert decision.reason is PublicationPitReason.NO_PUBLICATION_CLAIMS
    assert decision.evidence_references == ()


def test_invalid_quality_takes_precedence(bar: PriceBar) -> None:
    invalid = evaluate_price_bar_quality(replace(bar, volume=Decimal("-1")))
    decision = evaluate_publication_pit(invalid, (_claim(invalid),))
    assert decision.classification is QualityClassification.INVALID
    assert decision.reason is PublicationPitReason.QUALITY_INVALID
    assert decision.findings is invalid.findings
    assert decision.available_at is None


def _assert_unrelated(
    present: QualityPitResult, claim: PublicationClaim
) -> None:
    decision = evaluate_publication_pit(present, (claim,))
    _assert_unknown(decision)
    assert decision.reason is PublicationPitReason.NO_EXACT_REVISION_MATCH
    assert decision.evidence_references == ()
    assert decision.claims == (claim,)


@pytest.mark.parametrize(
    "changes",
    [
        {"source_revision_fingerprint": "e" * 64},
        {"source_record_key": "v1:" + "e" * 64},
        {"close": Decimal("10.5"), "source_revision_fingerprint": "e" * 64},
    ],
)
def test_price_identity_and_corrections_do_not_inherit_evidence(
    bar: PriceBar, changes: dict[str, object]
) -> None:
    original = evaluate_price_bar_quality(bar)
    corrected = evaluate_price_bar_quality(replace(bar, **changes))
    _assert_unrelated(corrected, _claim(original))


@pytest.mark.parametrize(
    "changes",
    [
        {"reportDate": "2025-09-30"},
        {"accessionNumber": "0000001234-26-000023", "form": "10-K/A"},
    ],
)
def test_sec_correction_or_amendment_does_not_inherit_evidence(
    changes: dict[str, str],
) -> None:
    original = _quality_for_columns(_columns())
    revised = _quality_for_columns(_columns(**changes))
    _assert_unrelated(revised, _claim(original))


def test_same_security_content_different_assertion_revisions(
    record: SecurityMaster,
) -> None:
    changed = replace(record, evidence=replace(record.evidence, revision="v2"))
    (original,) = evaluate_security_master_quality((record,))
    (revised,) = evaluate_security_master_quality((changed,))
    assert original.revision.source_revision_fingerprint == (
        revised.revision.source_revision_fingerprint
    )
    assert evaluate_publication_pit(
        original, (_claim(original),)
    ).evidence_references == (_claim(original),)
    _assert_unrelated(revised, _claim(original))


def test_claims_do_not_match_across_record_types(
    bar: PriceBar, filing: FilingRecord
) -> None:
    price = evaluate_price_bar_quality(bar)
    submission = evaluate_filing_record_quality(filing)
    _assert_unrelated(submission, _claim(price))


def test_capture_identity_is_part_of_exact_matching(bar: PriceBar) -> None:
    result = evaluate_price_bar_quality(bar)
    locator = replace(result.revision.lineage, record_index=1)
    target = replace(result.revision, lineage=locator)
    _assert_unrelated(result, replace(_claim(result), target=target))


@pytest.mark.parametrize(
    ("text", "precision"),
    [
        ("2026-03-01", TimestampPrecision.DATE),
        ("2026-03-01T08:00:00", TimestampPrecision.SECOND),
        ("2026-03-01T08:00:00-00:00", TimestampPrecision.SECOND),
    ],
)
def test_unresolved_exact_claim_remains_unknown(
    bar: PriceBar, text: str, precision: TimestampPrecision
) -> None:
    result = evaluate_price_bar_quality(bar)
    claim = replace(
        _claim(result), timestamp=PublicationTimestamp(text, precision)
    )
    decision = evaluate_publication_pit(result, (claim,))
    _assert_unknown(decision)
    assert decision.evidence_references == (claim,)
    assert (
        decision.reason
        is PublicationPitReason.UNRESOLVED_PUBLICATION_TIMESTAMP
    )


def test_claim_order_and_duplicates_are_canonical(bar: PriceBar) -> None:
    result = evaluate_price_bar_quality(bar)
    first = _claim(result)
    second = replace(first, semantics=PublicationSemantics.OBSERVABLE_BY)
    third = replace(
        first, artifact=replace(first.artifact, entry_locator="row:1")
    )
    decision = evaluate_publication_pit(result, (first, second, third, first))
    assert decision == evaluate_publication_pit(result, (third, second, first))
    assert set(decision.evidence_references) == {first, second, third}
    assert len(decision.evidence_references) == 3


def test_public_construction_and_replacement_cannot_issue(
    bar: PriceBar,
) -> None:
    quality = evaluate_price_bar_quality(bar)
    claims = (_claim(quality),)
    direct = PublicationPitDecision(quality, claims)
    issued = evaluate_publication_pit(quality, claims)
    assert not direct.is_evaluator_issued
    assert not replace(issued).is_evaluator_issued
    _assert_unknown(direct)
    _assert_unknown(replace(issued))
    with pytest.raises(FrozenInstanceError):
        issued.classification = QualityClassification.PIT_ELIGIBLE
    with pytest.raises(ValueError):
        replace(issued, classification=QualityClassification.PIT_ELIGIBLE)
    with pytest.raises(ValueError):
        replace(issued, available_at=claims[0].timestamp.utc_timestamp)


def test_requires_issued_quality_and_supported_versions(bar: PriceBar) -> None:
    quality = evaluate_price_bar_quality(bar)
    with pytest.raises(ValueError, match="requires evaluator-issued quality"):
        evaluate_publication_pit(replace(quality))
    decision = evaluate_publication_pit(quality)
    with pytest.raises(
        ValueError, match="unsupported publication PIT version"
    ):
        replace(decision, schema_version=2)
    with pytest.raises(
        ValueError, match="unsupported publication PIT version"
    ):
        replace(decision, policy_version="unknown")


class UncheckedClaim(PublicationClaim):
    def __hash__(self) -> int:
        raise AssertionError("unvalidated claim hashed")


def test_rejects_invalid_claim_inputs_before_sorting(bar: PriceBar) -> None:
    quality = evaluate_price_bar_quality(bar)
    claim = _claim(quality)
    subclass = UncheckedClaim(
        claim.target,
        claim.semantics,
        claim.authority_id,
        claim.artifact,
        claim.timestamp,
    )
    for claims in ([claim], (object(),), (subclass,)):
        with pytest.raises(ValueError, match="invalid publication PIT claims"):
            evaluate_publication_pit(quality, claims)


def test_credential_marker_cannot_reach_decision_metadata(
    bar: PriceBar,
) -> None:
    quality = evaluate_price_bar_quality(bar)
    marker = "authorization:Bearer.SYNTHETIC"
    locator = replace(quality.revision.lineage, request_id=marker)
    target = replace(quality.revision, lineage=locator)
    with pytest.raises(ValueError, match="^invalid publication identifier$"):
        replace(_claim(quality), target=target)
