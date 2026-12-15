"""Validate certified Technical price windows for pure feature calculation."""

from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Mapping

from stock_radar.agents.harness.bundles import EvidenceBundle, MemoryEntry
from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import IdentityStatus, PitStatus
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    PriceArgs,
    ToolId,
    fingerprint,
)

from .retrieval import CoverageStatus, PriceEvidenceBundle


class IndicatorStatus(StrEnum):
    AVAILABLE = "available"
    INSUFFICIENT_HISTORY = "insufficient_history"
    MISSING_SESSIONS = "missing_sessions"
    INVALID_PRICE = "invalid_price"
    REVISION_CONFLICT = "revision_conflict"
    INVALID_EVIDENCE = "invalid_evidence"
    PIT_INELIGIBLE = "pit_ineligible"
    IDENTITY_UNRESOLVED = "identity_unresolved"
    UNSUPPORTED_ADJUSTMENT = "unsupported_adjustment"


class FeatureError(ValueError):
    def __init__(self, status: IndicatorStatus) -> None:
        super().__init__(status.value)
        self.status = status


@dataclass(frozen=True, slots=True)
class PriceSample:
    session: date
    close: Decimal
    volume: Decimal
    entry: MemoryEntry


@dataclass(frozen=True, slots=True)
class CertifiedPrices:
    sessions: tuple[date, ...]
    bars: tuple[PriceSample, ...]


def certify(bundles: tuple[PriceEvidenceBundle, ...]) -> CertifiedPrices:
    _validate_windows(bundles)
    sessions: list[date] = []
    bars: list[PriceSample] = []
    for bundle in bundles:
        evidence = _evidence(bundle, bundles[0])
        prices = tuple(
            _bar(bundle, evidence, entry) for entry in bundle.observations
        )
        _check_sessions(bundle, evidence, prices)
        if fingerprint(asdict(replace(bundle, digest=""))) != bundle.digest:
            raise FeatureError(IndicatorStatus.INVALID_EVIDENCE)
        sessions.extend(evidence.coverage.expected_sessions)
        bars.extend(prices)
    _check_conflicts(tuple(bars))
    return CertifiedPrices(tuple(sessions), tuple(bars))


def _validate_windows(bundles: tuple[PriceEvidenceBundle, ...]) -> None:
    first = bundles[0]
    cutoff = first.scope.cutoff
    if first.scope.descriptive_only != (cutoff is None) or (
        cutoff is not None and cutoff.utcoffset() != timedelta(0)
    ):
        raise FeatureError(IndicatorStatus.PIT_INELIGIBLE)
    for previous, current in zip(bundles, bundles[1:]):
        gap = current.request.window.start - previous.request.window.end
        if gap != timedelta(days=1):
            raise FeatureError(IndicatorStatus.INVALID_EVIDENCE)
    if (
        bundles[-1].request.window.end - first.request.window.start
    ).days > 366:
        raise FeatureError(IndicatorStatus.INVALID_EVIDENCE)


def _evidence(
    bundle: PriceEvidenceBundle, first: PriceEvidenceBundle
) -> EvidenceBundle:
    evidence = bundle.evidence
    if bundle.status is CoverageStatus.PIT_INELIGIBLE:
        raise FeatureError(IndicatorStatus.PIT_INELIGIBLE)
    if evidence is None:
        status = (
            IndicatorStatus.INSUFFICIENT_HISTORY
            if bundle.status is CoverageStatus.INSUFFICIENT
            else IndicatorStatus.INVALID_EVIDENCE
        )
        if bundle.error is ErrorCode.REVISION_UNAVAILABLE:
            status = IndicatorStatus.REVISION_CONFLICT
        elif bundle.error is ErrorCode.IDENTITY_UNRESOLVED:
            status = IndicatorStatus.IDENTITY_UNRESOLVED
        raise FeatureError(status)
    _check_scope(bundle, first, evidence)
    return evidence


def _check_scope(
    bundle: PriceEvidenceBundle,
    first: PriceEvidenceBundle,
    evidence: EvidenceBundle,
) -> None:
    _check_binding(bundle, first, evidence)
    window, target = bundle.request.window, evidence.target
    if window.adjustment != "unadjusted":
        raise FeatureError(IndicatorStatus.UNSUPPORTED_ADJUSTMENT)
    if (
        window.revision_id != evidence.revision_id
        or window.revision_id != first.request.window.revision_id
    ):
        raise FeatureError(IndicatorStatus.REVISION_CONFLICT)
    if bundle.scope.cutoff is not None and (
        target.identity_date != bundle.scope.cutoff.date()
        or window.end > target.identity_date
    ):
        raise FeatureError(IndicatorStatus.PIT_INELIGIBLE)


def _check_binding(
    bundle: PriceEvidenceBundle,
    first: PriceEvidenceBundle,
    evidence: EvidenceBundle,
) -> None:
    target = evidence.target
    if first.evidence is None or (
        bundle.scope != first.scope
        or evidence.scope != bundle.scope
        or evidence.target != first.evidence.target
        or not target.security_id
        or not target.ticker
        or not target.exchange
        or not target.binding_id
        or target.identity_date is None
        or evidence.tool is not ToolId.CANONICAL_PRICES
        or evidence.role not in (Role.TECHNICAL, Role.SECTOR_MACRO)
        or evidence.role is not first.evidence.role
        or bundle.error is not None
        or bundle.status is CoverageStatus.BLOCKED
    ):
        raise FeatureError(IndicatorStatus.INVALID_EVIDENCE)


def _bar(
    bundle: PriceEvidenceBundle,
    evidence: EvidenceBundle,
    entry: MemoryEntry,
) -> PriceSample:
    _check_reference(evidence, entry)
    fields = dict(entry.observation.fields)
    if (
        entry.observation.kind is not ToolId.CANONICAL_PRICES
        or len(fields) != len(entry.observation.fields)
        or type(fields.get("timestamp_ms")) is not int
    ):
        raise FeatureError(IndicatorStatus.INVALID_EVIDENCE)
    if fields.get("adjustment") != bundle.request.window.adjustment:
        raise FeatureError(IndicatorStatus.UNSUPPORTED_ADJUSTMENT)
    session = fields.get("session")
    if type(session) is not date:
        raise FeatureError(IndicatorStatus.INVALID_EVIDENCE)
    close, volume = _ohlcv(fields)
    return PriceSample(session, close, volume, entry)


def _check_reference(evidence: EvidenceBundle, entry: MemoryEntry) -> None:
    _check_source_identity(evidence, entry)
    ref, source = entry.reference, entry.provenance
    if (
        not ref.revision_verified
        or ref.revision_id != source.revision_id
        or (
            evidence.revision_id is not None
            and ref.revision_id != evidence.revision_id
        )
    ):
        raise FeatureError(IndicatorStatus.REVISION_CONFLICT)
    _check_pit(evidence, entry)


def _check_source_identity(
    evidence: EvidenceBundle, entry: MemoryEntry
) -> None:
    ref, source, target = entry.reference, entry.provenance, evidence.target
    if (
        ref.security_id != target.security_id
        or ref.issuer_cik != target.issuer_cik
        or ref.identity_status is not IdentityStatus.VERIFIED
        or ref.dataset_manifest_id != evidence.scope.dataset_manifest_id
        or ref.dataset_digest != evidence.scope.dataset_digest
        or ref.source_id != source.provider
        or source.provider != "massive"
        or not source.binding_id
        or not source.source_record_key
        or not source.source_revision_fingerprint
        or not ref.raw_payload_id
        or ref.raw_payload_id != source.raw_payload_id
        or ref.record_locator != source.source_locator
    ):
        raise FeatureError(IndicatorStatus.INVALID_EVIDENCE)


def _check_pit(evidence: EvidenceBundle, entry: MemoryEntry) -> None:
    ref, source, cutoff = (
        entry.reference,
        entry.provenance,
        evidence.scope.cutoff,
    )
    if (
        ref.pit_status is PitStatus.INVALID
        or ref.pit_status.value != source.pit_status.lower()
        or ref.known_at != source.known_at
        or (ref.pit_status is PitStatus.PIT_ELIGIBLE)
        != (ref.known_at is not None)
    ):
        raise FeatureError(IndicatorStatus.PIT_INELIGIBLE)
    if cutoff is not None and (
        ref.known_at is None
        or ref.known_at.utcoffset() != timedelta(0)
        or ref.known_at > cutoff
    ):
        raise FeatureError(IndicatorStatus.PIT_INELIGIBLE)


def _ohlcv(fields: Mapping[str, object]) -> tuple[Decimal, Decimal]:
    open_, high, low, close, volume = (
        _number(fields.get(name))
        for name in ("open", "high", "low", "close", "volume")
    )
    if (
        low <= 0
        or low > min(open_, close)
        or high < max(open_, close)
        or volume < 0
    ):
        raise FeatureError(IndicatorStatus.INVALID_PRICE)
    return close, volume


def _number(value: object) -> Decimal:
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or len(value.as_tuple().digits) > 128
        or not -128 <= value.adjusted() <= 128
    ):
        raise FeatureError(IndicatorStatus.INVALID_PRICE)
    return value


def _check_sessions(
    bundle: PriceEvidenceBundle,
    evidence: EvidenceBundle,
    prices: tuple[PriceSample, ...],
) -> None:
    window, expected = (
        bundle.request.window,
        evidence.coverage.expected_sessions,
    )
    seen = tuple(row.session for row in prices)
    ids = tuple(row.entry.reference.evidence_id for row in prices)
    if len(set(seen)) != len(seen):
        raise FeatureError(IndicatorStatus.REVISION_CONFLICT)
    if (
        len(seen) > window.limit
        or not _valid_calendar(expected, window)
        or seen != tuple(sorted(seen))
        or not set(seen) <= set(expected)
        or evidence.coverage.missing_sessions
        != tuple(day for day in expected if day not in set(seen))
        or len(ids) != len(evidence.evidence_ids)
        or set(ids) != set(evidence.evidence_ids)
    ):
        raise FeatureError(IndicatorStatus.INVALID_EVIDENCE)


def _valid_calendar(expected: tuple[date, ...], window: PriceArgs) -> bool:
    return all(
        type(day) is date and window.start <= day <= window.end
        for day in expected
    ) and expected == tuple(sorted(set(expected)))


def _check_conflicts(prices: tuple[PriceSample, ...]) -> None:
    revisions: dict[str | None, str] = {}
    identities: set[str] = set()
    evidence_ids: set[str] = set()
    for row in prices:
        ref, prov = row.entry.reference, row.entry.provenance
        identity = prov.observation_id
        revision = revisions.setdefault(
            prov.source_record_key, prov.revision_id
        )
        if (
            revision != prov.revision_id
            or identity in identities
            or ref.evidence_id in evidence_ids
        ):
            raise FeatureError(IndicatorStatus.REVISION_CONFLICT)
        identities.add(identity)
        evidence_ids.add(ref.evidence_id)
