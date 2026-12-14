"""Evaluate grouped historical identity claims without resolving a winner."""

from datetime import date
from typing import Iterator

from stock_radar.ingestion.contracts.quality_pit import (
    SECURITY_MASTER_QUALITY_POLICY,
    FindingCode,
    FindingLocation,
    QualityField,
    QualityFinding,
    QualityPitResult,
    QualitySeverity,
    RecordRevisionRef,
    _mark_evaluator_issued,
    _validate_security_candidate,
    security_evidence_ids,
    security_master_revision,
    unverified_disposition,
)
from stock_radar.ingestion.contracts.security_master import (
    IdentityEvidence,
    IdentityStatus,
    SecurityMaster,
)
from stock_radar.ingestion.normalization.security_master import (
    _interval_status,
    _source_conflict,
)
from stock_radar.ingestion.quality.revisions import group_security_revisions

_AUTHORITY_WARNING = QualityFinding(
    FindingCode.IDENTITY_AUTHORITY_UNVERIFIED,
    QualitySeverity.WARNING,
    FindingLocation.CANDIDATE,
)
_REVISION_MEMBERS = tuple[tuple[SecurityMaster, RecordRevisionRef], ...]


def evaluate_security_master_quality(
    records: tuple[SecurityMaster, ...],
) -> tuple[QualityPitResult, ...]:
    """Issue one quality result per distinct Slice 1 observation."""
    if type(records) is not tuple:
        raise ValueError("security revisions require an immutable tuple")
    for record in records:
        _validate_security_candidate(record)
    groups = tuple(
        tuple(
            (record, security_master_revision(record))
            for record in group.observations
        )
        for group in group_security_revisions(records)
    )
    return tuple(
        _evaluate(record, revision, _conflicts(record, groups, index))
        for index, members in enumerate(groups)
        for record, revision in members
    )


def _evaluate(
    record: SecurityMaster,
    revision: RecordRevisionRef,
    conflicts: Iterator[QualityFinding],
) -> QualityPitResult:
    findings = (
        _AUTHORITY_WARNING,
        *_bounds_findings(record),
        *conflicts,
    )
    classification, reason = unverified_disposition(findings)
    return _mark_evaluator_issued(
        QualityPitResult(
            record,
            revision,
            findings,
            classification,
            None,
            (reason,),
            security_evidence_ids(revision),
            SECURITY_MASTER_QUALITY_POLICY,
        )
    )


def _bounds_findings(record: SecurityMaster) -> Iterator[QualityFinding]:
    for field, evidence in (
        (QualityField.LISTING_EVIDENCE, record.evidence),
        (QualityField.ISSUER_EVIDENCE, record.issuer_evidence),
    ):
        if evidence is None:
            continue
        status = _bounds_status(record, evidence)
        if status is IdentityStatus.RESOLVED:
            continue
        fatal = status is IdentityStatus.INVALID_IDENTITY_EVIDENCE
        yield QualityFinding(
            (
                FindingCode.IDENTITY_BOUNDS_CONTRADICTION
                if fatal
                else FindingCode.IDENTITY_BOUNDS_UNRESOLVED
            ),
            QualitySeverity.ERROR if fatal else QualitySeverity.WARNING,
            FindingLocation.CANDIDATE,
            field,
        )


def _bounds_status(
    record: SecurityMaster, evidence: IdentityEvidence
) -> IdentityStatus:
    first, last = record.effective_from, record.effective_to
    floor, ceiling = evidence.effective_from, evidence.effective_to
    if floor is not None and first is not None and first < floor:
        return IdentityStatus.INVALID_IDENTITY_EVIDENCE
    if ceiling is not None and (last is None or last > ceiling):
        return IdentityStatus.INVALID_IDENTITY_EVIDENCE
    return _interval_status(record, evidence)


def _known_disjoint(left: SecurityMaster, right: SecurityMaster) -> bool:
    return _ends_before(
        left.effective_to, right.effective_from
    ) or _ends_before(right.effective_to, left.effective_from)


def _ends_before(end: date | None, start: date | None) -> bool:
    return end is not None and start is not None and end < start


def _conflict_fields(
    left: SecurityMaster, right: SecurityMaster
) -> Iterator[QualityField]:
    if _source_conflict(left, right):
        if left.source_symbol == right.source_symbol:
            yield QualityField.ASSIGNMENT
        else:
            yield QualityField.SOURCE_BRANCH
    if left.security_id == right.security_id and _different(
        left.issuer_cik, right.issuer_cik
    ):
        yield QualityField.ISSUER_CIK
    if (
        left.provider is right.provider
        and left.source_symbol == right.source_symbol
    ):
        if _different(left.exchange, right.exchange):
            yield QualityField.EXCHANGE
        if _different(left.currency, right.currency):
            yield QualityField.CURRENCY


def _different(left: str | None, right: str | None) -> bool:
    return (
        left is not None
        and right is not None
        and str.__str__(left) != str.__str__(right)
    )


def _supported_bounds(
    record: SecurityMaster, field: QualityField
) -> tuple[date, date] | None:
    first, last = record.effective_from, record.effective_to or date.max
    if first is None:
        return None
    items: tuple[IdentityEvidence, ...] = (record.evidence,)
    if field is QualityField.ISSUER_CIK:
        if record.issuer_evidence is None:
            return None
        items += (record.issuer_evidence,)
    for evidence in items:
        if evidence.effective_from is None or (
            evidence.effective_to is None and not evidence.open_ended
        ):
            return None
        first = max(first, evidence.effective_from)
        last = min(last, evidence.effective_to or date.max)
    return (first, last) if first <= last else None


def _proven_overlap(
    left: SecurityMaster, right: SecurityMaster, field: QualityField
) -> bool:
    left_bounds = _supported_bounds(left, field)
    right_bounds = _supported_bounds(right, field)
    if left_bounds is None or right_bounds is None:
        return False
    return max(left_bounds[0], right_bounds[0]) <= min(
        left_bounds[1], right_bounds[1]
    )


def _conflicts(
    record: SecurityMaster,
    groups: tuple[_REVISION_MEMBERS, ...],
    own_group: int,
) -> Iterator[QualityFinding]:
    for index, members in enumerate(groups):
        if index == own_group:
            continue
        other = members[0][0]
        if not _known_disjoint(record, other):
            yield from _group_conflicts(record, other, members)


def _group_conflicts(
    record: SecurityMaster,
    other: SecurityMaster,
    members: _REVISION_MEMBERS,
) -> Iterator[QualityFinding]:
    for field in _conflict_fields(record, other):
        proven = _proven_overlap(record, other, field)
        for _, revision in members:
            yield QualityFinding(
                (
                    FindingCode.IDENTITY_CONFLICT
                    if proven
                    else FindingCode.IDENTITY_OVERLAP_UNRESOLVED
                ),
                QualitySeverity.ERROR if proven else QualitySeverity.WARNING,
                FindingLocation.CANDIDATE,
                field,
                related_revision=revision,
            )
