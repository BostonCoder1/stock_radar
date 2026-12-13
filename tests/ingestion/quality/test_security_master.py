"""Exercise identity quality with synthetic, effective-dated observations."""

from dataclasses import asdict, fields, replace
from datetime import date, datetime, timezone
from unittest.mock import Mock

import pytest

from stock_radar.ingestion.contracts.provider_types import Provider
from stock_radar.ingestion.contracts.quality_pit import (
    FindingCode,
    PriceBarProvenance,
    QualityClassification,
    QualityField,
    QualityPitResult,
    RecordRevisionRef,
    RecordType,
    SecurityEvidenceRef,
    SourceLineageLocator,
)
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    IdentityRawLineage,
    IdentityStatus,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
    resolve_provider_symbol,
)
from stock_radar.ingestion.quality.revisions import group_security_revisions
from stock_radar.ingestion.quality.security_master import (
    evaluate_security_master_quality,
)

_START = date(2026, 1, 1)
_END = date(2026, 1, 5)
_LATER = date(2026, 1, 7)
_CIK = "0000001234"
_UNSAFE = "https://example.invalid/?token=synthetic"


@pytest.fixture
def record() -> SecurityMaster:
    evidence = IdentityEvidence(
        "authority", "listing", "v1", "listing", _START, _END
    )
    return SecurityMaster(
        "security-a",
        Provider.MASSIVE,
        "CLASS.A",
        "listing-a",
        evidence,
        "New York Stock Exchange",
        "CAD",
        _START,
        _END,
    )


def _issuer(record: SecurityMaster, cik: str = _CIK) -> SecurityMaster:
    return replace(
        record,
        issuer_cik=cik,
        issuer_evidence=replace(record.evidence, authority="issuer-authority"),
    )


def _capture(evidence: IdentityEvidence, run: str) -> IdentityEvidence:
    raw = IdentityRawLineage(
        run,
        "request",
        "a" * 64,
        datetime(2026, 1, 5, tzinfo=timezone.utc),
        "row:0",
    )
    return replace(evidence, provider=Provider.MASSIVE, raw_lineage=raw)


def _codes(result: QualityPitResult) -> set[FindingCode]:
    return {entry.code for entry in result.findings}


def test_valid_assignment_is_issued_without_pit_or_authority(
    record: SecurityMaster,
) -> None:
    (result,) = evaluate_security_master_quality((record,))
    (group,) = group_security_revisions((record,))
    assert result.candidate is record and result.is_evaluator_issued
    assert result.classification is QualityClassification.PIT_UNKNOWN
    assert result.available_at is None
    assert result.provenance is PriceBarProvenance.UNVERIFIED
    assert _codes(result) == {FindingCode.IDENTITY_AUTHORITY_UNVERIFIED}
    assert result.revision.source_record_key == group.assignment_key
    assert (
        result.revision.source_revision_fingerprint
        == group.content_fingerprint
    )
    projected = project_security_binding(
        (record,), record.source_symbol, _START
    )
    assert projected.status is IdentityStatus.RESOLVED
    assert projected.binding is not None
    assert projected.binding.exchange == record.exchange


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (
            {"security_id": "other", "source_identity": "listing-b"},
            QualityField.ASSIGNMENT,
        ),
        ({"source_symbol": "OTHER"}, QualityField.SOURCE_BRANCH),
        ({"exchange": "XNAS"}, QualityField.EXCHANGE),
        ({"currency": "USD"}, QualityField.CURRENCY),
    ],
)
def test_inclusive_overlap_has_reciprocal_conflict_references(
    record: SecurityMaster, change: dict[str, str], field: QualityField
) -> None:
    peer = replace(record, effective_from=_END, **change)
    results = evaluate_security_master_quality((record, peer))
    assert results == evaluate_security_master_quality((peer, record))
    first, second = results
    for own, other in ((first, second), (second, first)):
        assert own.classification is QualityClassification.INVALID
        assert own.findings[0].code is FindingCode.IDENTITY_CONFLICT
        assert own.findings[0].field is field
        assert own.findings[0].related_revision == other.revision


def test_conflicting_issuer_linkage_uses_issuer_evidence(
    record: SecurityMaster,
) -> None:
    left = _issuer(record)
    right = _issuer(
        replace(record, source_symbol="ALIAS", source_identity="alias"),
        "0000005678",
    )
    results = evaluate_security_master_quality((left, right))
    assert all(
        result.classification is QualityClassification.INVALID
        for result in results
    )
    assert {result.findings[0].field for result in results} == {
        QualityField.ISSUER_CIK
    }
    assert all(
        result.revision.issuer_evidence is not None for result in results
    )


def _later_assignment(
    record: SecurityMaster, symbol: str, security_id: str
) -> SecurityMaster:
    return replace(
        record,
        source_symbol=symbol,
        security_id=security_id,
        effective_from=_LATER,
        effective_to=_LATER,
        evidence=replace(
            record.evidence,
            revision="v2",
            effective_from=_LATER,
            effective_to=_LATER,
        ),
    )


@pytest.mark.parametrize(
    "symbol,security_id", [("NEW", "security-a"), ("CLASS.A", "security-b")]
)
def test_valid_evolution_leaves_historical_gap(
    record: SecurityMaster, symbol: str, security_id: str
) -> None:
    next_record = _later_assignment(record, symbol, security_id)
    results = evaluate_security_master_quality((record, next_record))
    assert len(results) == 2
    assert all(
        _codes(result) == {FindingCode.IDENTITY_AUTHORITY_UNVERIFIED}
        for result in results
    )
    gap = resolve_provider_symbol(
        (record, next_record),
        Provider.MASSIVE,
        record.source_symbol,
        date(2026, 1, 6),
    )
    assert gap.status is IdentityStatus.MISSING_BINDING


def test_conflict_retains_every_peer_capture(record: SecurityMaster) -> None:
    peer = replace(record, security_id="security-b")
    first = replace(peer, evidence=_capture(peer.evidence, "run-a"))
    second = replace(peer, evidence=_capture(peer.evidence, "run-b"))
    results = evaluate_security_master_quality((second, record, first))
    (candidate,) = (result for result in results if result.candidate is record)
    implicated = {
        finding.related_revision
        for finding in candidate.findings
        if finding.code is FindingCode.IDENTITY_CONFLICT
    }
    assert implicated == {
        result.revision for result in results if result.candidate is not record
    }
    assert len(implicated) == 2
    assert all(
        result.classification is QualityClassification.INVALID
        for result in results
    )


@pytest.mark.parametrize("security_id", ["security-a", "security-b"])
def test_issuer_can_have_aliases_or_multiple_securities(
    record: SecurityMaster, security_id: str
) -> None:
    left = _issuer(record)
    right = _issuer(
        replace(
            record,
            source_symbol="ALIAS",
            source_identity="alias",
            security_id=security_id,
        )
    )
    results = evaluate_security_master_quality((left, right))
    assert len(results) == 2
    assert all(
        result.classification is QualityClassification.PIT_UNKNOWN
        for result in results
    )


def test_unknown_start_leaves_possible_conflict_unresolved(
    record: SecurityMaster,
) -> None:
    peer = replace(record, effective_from=None, security_id="security-b")
    results = evaluate_security_master_quality((record, peer))
    assert all(
        result.classification is QualityClassification.PIT_UNKNOWN
        for result in results
    )
    assert all(
        FindingCode.IDENTITY_OVERLAP_UNRESOLVED in _codes(result)
        for result in results
    )
    (unresolved,) = (result for result in results if result.candidate is peer)
    assert FindingCode.IDENTITY_BOUNDS_UNRESOLVED in _codes(unresolved)
    projected = project_security_binding((peer,), peer.source_symbol, _END)
    assert projected.binding is None


@pytest.mark.parametrize(
    "assignment_open,evidence_end,authorized,code",
    [
        (True, _END, False, FindingCode.IDENTITY_BOUNDS_CONTRADICTION),
        (True, None, False, FindingCode.IDENTITY_BOUNDS_UNRESOLVED),
        (True, None, True, FindingCode.IDENTITY_AUTHORITY_UNVERIFIED),
        (False, _START, False, FindingCode.IDENTITY_BOUNDS_CONTRADICTION),
    ],
)
def test_listing_support_bounds(
    record: SecurityMaster,
    assignment_open: bool,
    evidence_end: date | None,
    authorized: bool,
    code: FindingCode,
) -> None:
    evidence = replace(
        record.evidence, effective_to=evidence_end, open_ended=authorized
    )
    candidate = replace(
        record,
        evidence=evidence,
        effective_to=None if assignment_open else _END,
    )
    (result,) = evaluate_security_master_quality((candidate,))
    assert code in _codes(result)
    fatal = code is FindingCode.IDENTITY_BOUNDS_CONTRADICTION
    assert (result.classification is QualityClassification.INVALID) == fatal


def test_issuer_support_outside_bounds_is_fatal(
    record: SecurityMaster,
) -> None:
    candidate = replace(
        record,
        issuer_cik=_CIK,
        issuer_evidence=replace(record.evidence, effective_from=_END),
    )
    (result,) = evaluate_security_master_quality((candidate,))
    assert result.classification is QualityClassification.INVALID
    assert result.findings[0].field is QualityField.ISSUER_EVIDENCE


def test_preserves_captures_and_assertion_revisions(
    record: SecurityMaster,
) -> None:
    first = replace(record, evidence=_capture(record.evidence, "run-a"))
    repeat = replace(record, evidence=_capture(record.evidence, "run-b"))
    revised = replace(record, evidence=replace(record.evidence, revision="v2"))
    inputs = (first, repeat, revised, first)
    results = evaluate_security_master_quality(inputs)
    assert results == evaluate_security_master_quality(inputs[::-1])
    assert len(results) == 3
    assert (
        len(
            {result.revision.source_revision_fingerprint for result in results}
        )
        == 2
    )
    assert len({result.evidence_references for result in results}) == 2
    assert {
        result.revision.listing_evidence.capture[1]
        for result in results
        if result.revision.listing_evidence
        and result.revision.listing_evidence.capture
    } == {"run-a", "run-b"}


def test_conflict_can_be_proven_within_partial_bounded_support(
    record: SecurityMaster,
) -> None:
    peer = replace(record, security_id="security-b", effective_to=_LATER)
    results = evaluate_security_master_quality((peer, record))
    assert all(
        FindingCode.IDENTITY_CONFLICT in _codes(result) for result in results
    )
    (bounded,) = (result for result in results if result.candidate is peer)
    assert FindingCode.IDENTITY_BOUNDS_CONTRADICTION in _codes(bounded)


def test_role_specific_evidence_and_safe_serialization(
    record: SecurityMaster,
) -> None:
    candidate = replace(
        record,
        issuer_cik=_CIK,
        evidence=_capture(record.evidence, "listing-run"),
        issuer_evidence=_capture(record.evidence, "issuer-run"),
    )
    (result,) = evaluate_security_master_quality((candidate,))
    listing, issuer = (
        result.revision.listing_evidence,
        result.revision.issuer_evidence,
    )
    assert listing is not None and issuer is not None
    assert listing.qualified_id == issuer.qualified_id
    assert listing.capture[1] == "listing-run"
    assert issuer.capture[1] == "issuer-run"
    assert asdict(result.revision)["issuer_evidence"]["capture"][4] == "row:0"
    with pytest.raises(ValueError) as error:
        replace(issuer, capture=("massive", _UNSAFE, *issuer.capture[2:]))
    assert _UNSAFE not in str(error.value)


@pytest.mark.parametrize(
    "field", ["source_record_key", "source_revision_fingerprint"]
)
def test_direct_result_and_replacement_bind_revision_to_candidate(
    record: SecurityMaster, field: str
) -> None:
    (result,) = evaluate_security_master_quality((record,))
    changed = replace(result.revision, **{field: "v1:" + "e" * 64})
    with pytest.raises(
        ValueError, match="candidate and quality revision differ"
    ):
        replace(result, revision=changed)
    with pytest.raises(
        ValueError, match="candidate and quality revision differ"
    ):
        QualityPitResult(
            record,
            changed,
            result.findings,
            result.classification,
            None,
            result.reasons,
            result.evidence_references,
            result.policy_version,
        )
    assert not replace(result).is_evaluator_issued


class PermissiveRevision(RecordRevisionRef):
    def __eq__(self, other: object) -> bool:
        return True


@pytest.fixture
def unrelated_revision() -> RecordRevisionRef:
    return PermissiveRevision(
        RecordType.PRICE_BAR,
        (_UNSAFE,),
        "v1:" + "0" * 64,
        "unrelated-fingerprint",
        1,
        SourceLineageLocator(),
    )


def _result_arguments(result: QualityPitResult) -> dict[str, object]:
    return {
        item.name: getattr(result, item.name)
        for item in fields(result)
        if item.init
    }


@pytest.mark.parametrize("direct", [True, False])
def test_subclass_revision_is_rejected_before_equality(
    record: SecurityMaster,
    unrelated_revision: RecordRevisionRef,
    monkeypatch: pytest.MonkeyPatch,
    direct: bool,
) -> None:
    (result,) = evaluate_security_master_quality((record,))
    comparison = Mock(return_value=True)
    monkeypatch.setattr(PermissiveRevision, "__eq__", comparison)
    overrides = {"revision": unrelated_revision, "evidence_references": ()}
    with pytest.raises(ValueError) as error:
        if direct:
            QualityPitResult(**(_result_arguments(result) | overrides))
        else:
            replace(result, **overrides)
    comparison.assert_not_called()
    assert str(error.value) == "invalid quality revision"
    assert _UNSAFE not in repr(result)
    assert _UNSAFE not in repr(asdict(result))


def test_concrete_revision_accepts_unissued_copies(
    record: SecurityMaster,
) -> None:
    (issued,) = evaluate_security_master_quality((record,))
    for result in (
        QualityPitResult(**_result_arguments(issued)),
        replace(issued),
    ):
        assert (
            result.candidate is record and result.revision is issued.revision
        )
        assert result.classification is issued.classification
        assert not result.is_evaluator_issued


def test_result_cannot_claim_availability_or_substitute_evidence(
    record: SecurityMaster,
) -> None:
    (result,) = evaluate_security_master_quality((record,))
    with pytest.raises(ValueError, match="unverified publication"):
        replace(result, classification=QualityClassification.PIT_ELIGIBLE)
    with pytest.raises(
        ValueError, match="candidate and quality evidence differ"
    ):
        replace(result, evidence_references=())
    with pytest.raises(ValueError, match="invalid identity capture locator"):
        SecurityEvidenceRef(result.evidence_references[0], [])


def test_missing_listing_evidence_rejected_before_grouping(
    record: SecurityMaster,
) -> None:
    object.__setattr__(record, "evidence", None)
    with pytest.raises(ValueError, match="invalid security revision evidence"):
        evaluate_security_master_quality((record,))
