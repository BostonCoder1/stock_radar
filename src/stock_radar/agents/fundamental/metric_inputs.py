"""Select and verify the original facts used by financial calculations."""

from datetime import date, timedelta
from decimal import Decimal
from re import fullmatch

from stock_radar.agents.harness.bundles import MemoryEntry
from stock_radar.agents.harness.evidence import IdentityStatus, PitStatus
from stock_radar.agents.tools.contracts import ToolId

from .contracts import FundamentalEvidenceBundle, PeriodType, RetrievalStatus
from .metrics import (
    FactSelector,
    MetricInput,
    MetricLimitation,
    MetricStatus,
    ObservationPeriod,
    Scale,
)
from .selection import field, label


class InvalidMetric(ValueError):
    def __init__(
        self, status: MetricStatus, *limitations: MetricLimitation
    ) -> None:
        self.status = status
        self.limitations = limitations
        super().__init__(status.value)


def validate_scope(bundle: FundamentalEvidenceBundle) -> None:
    scope = bundle.scope
    if scope.descriptive_only != (scope.cutoff is None):
        raise InvalidMetric(MetricStatus.PIT_INELIGIBLE)
    if bundle.status is RetrievalStatus.PIT_INELIGIBLE:
        raise InvalidMetric(MetricStatus.PIT_INELIGIBLE)
    target = bundle.target
    if (
        bundle.status is RetrievalStatus.IDENTITY_UNRESOLVED
        or target is not None
        and not target.issuer_cik
    ):
        raise InvalidMetric(MetricStatus.IDENTITY_UNRESOLVED)
    if target is None:
        raise InvalidMetric(MetricStatus.INSUFFICIENT_EVIDENCE)
    _verify_binding(bundle)


def _verify_binding(bundle: FundamentalEvidenceBundle) -> None:
    scope, target = bundle.scope, bundle.target
    assert target is not None
    if scope.cutoff is not None and (
        scope.cutoff.utcoffset() != timedelta(0)
        or not target.security_id
        or not target.binding_id
        or target.identity_date != scope.cutoff.date()
    ):
        raise InvalidMetric(MetricStatus.IDENTITY_UNRESOLVED)


def resolve_input(
    bundle: FundamentalEvidenceBundle, selector: FactSelector
) -> MetricInput:
    entry = _candidate(bundle, selector)
    _verify_reference(bundle, entry)
    period = _period(entry)
    filing_date = _required_day(entry, "filing_date")
    if (
        bundle.scope.cutoff
        and max(period.end, filing_date) > bundle.scope.cutoff.date()
    ):
        raise InvalidMetric(MetricStatus.PIT_INELIGIBLE)
    return _metric_input(entry, selector, period, filing_date)


def _candidate(
    bundle: FundamentalEvidenceBundle, selector: FactSelector
) -> MemoryEntry:
    candidates = tuple(
        entry for entry in bundle.facts if _matches(entry, selector)
    )
    if selector.revision_id is not None:
        candidates = tuple(
            entry
            for entry in candidates
            if entry.provenance.revision_id == selector.revision_id
        )
    if not candidates:
        limits = (
            (MetricLimitation.REVISION_NOT_FOUND,)
            if selector.revision_id
            else ()
        )
        raise InvalidMetric(MetricStatus.INSUFFICIENT_EVIDENCE, *limits)
    if len(candidates) > 1:
        _raise_ambiguous(candidates)
    return candidates[0]


def _matches(entry: MemoryEntry, selector: FactSelector) -> bool:
    return (
        label(entry, "concept") == selector.concept.value
        and (
            selector.evidence_id is None
            or entry.reference.evidence_id == selector.evidence_id
        )
        and (
            selector.end is None or field(entry, "period_end") == selector.end
        )
        and (
            selector.start is None
            or field(entry, "period_start") == selector.start
        )
        and (
            selector.period_type is None
            or label(entry, "period_type") == selector.period_type
        )
    )


def _raise_ambiguous(candidates: tuple[MemoryEntry, ...]) -> None:
    kinds = {
        (
            field(entry, "period_start"),
            field(entry, "period_end"),
            label(entry, "period_kind"),
            label(entry, "period_type"),
        )
        for entry in candidates
    }
    status = (
        MetricStatus.REVISION_AMBIGUOUS
        if len(kinds) == 1
        else MetricStatus.INCOMPARABLE_PERIODS
    )
    raise InvalidMetric(status)


def _verify_reference(
    bundle: FundamentalEvidenceBundle, entry: MemoryEntry
) -> None:
    target = bundle.target
    assert target is not None
    ref = entry.reference
    if (
        ref.issuer_cik != target.issuer_cik
        or ref.security_id != target.security_id
    ):
        raise InvalidMetric(MetricStatus.IDENTITY_UNRESOLVED)
    if ref.identity_status is not IdentityStatus.VERIFIED:
        raise InvalidMetric(MetricStatus.IDENTITY_UNRESOLVED)
    if not _admitted(bundle, entry):
        raise InvalidMetric(MetricStatus.INVALID_SOURCE_VALUE)
    _verify_revision(entry)
    _verify_pit(bundle, entry)


def _verify_revision(entry: MemoryEntry) -> None:
    ref, source = entry.reference, entry.provenance
    if (
        not ref.revision_verified
        or ref.source_id != source.provider
        or ref.record_locator != source.source_locator
        or ref.revision_id != source.revision_id
        or ref.raw_payload_id != source.raw_payload_id
        or ref.known_at != source.known_at
        or ref.pit_status.value != source.pit_status.lower()
    ):
        raise InvalidMetric(MetricStatus.INVALID_SOURCE_VALUE)


def _admitted(bundle: FundamentalEvidenceBundle, entry: MemoryEntry) -> bool:
    ref = entry.reference
    if (
        entry.observation.kind is not ToolId.FINANCIAL_FACTS
        or entry.provenance.provider != "sec_edgar"
        or label(entry, "taxonomy") != "us-gaap"
        or ref.dataset_manifest_id != bundle.scope.dataset_manifest_id
        or ref.dataset_digest != bundle.scope.dataset_digest
    ):
        return False
    return any(
        source.scope == bundle.scope
        and source.target == bundle.target
        and source.tool is ToolId.FINANCIAL_FACTS
        and ref.evidence_id in source.evidence_ids
        for source in bundle.source_bundles
    )


def _verify_pit(bundle: FundamentalEvidenceBundle, entry: MemoryEntry) -> None:
    ref, cutoff = entry.reference, bundle.scope.cutoff
    if ref.pit_status is PitStatus.INVALID:
        raise InvalidMetric(MetricStatus.PIT_INELIGIBLE)
    if cutoff is not None and (
        ref.pit_status is not PitStatus.PIT_ELIGIBLE
        or ref.known_at is None
        or ref.known_at.utcoffset() != timedelta(0)
        or ref.known_at > cutoff
    ):
        raise InvalidMetric(MetricStatus.PIT_INELIGIBLE)


def _period(entry: MemoryEntry) -> ObservationPeriod:
    kind = label(entry, "period_type")
    if label(entry, "fiscal_status") != "verified" or kind not in (
        PeriodType.ANNUAL,
        PeriodType.QUARTER,
        PeriodType.YTD,
        PeriodType.INSTANT,
    ):
        raise InvalidMetric(MetricStatus.UNRESOLVED_PERIOD)
    period_type = PeriodType(kind)
    end = _required_day(entry, "period_end")
    start = field(entry, "period_start")
    fy, fp = field(entry, "observation_fy"), label(entry, "observation_fp")
    if period_type is PeriodType.INSTANT:
        if start is not None or label(entry, "period_kind") != "instant":
            raise InvalidMetric(MetricStatus.INCOMPARABLE_PERIODS)
        return ObservationPeriod(
            period_type, fy if type(fy) is int else None, fp or None, None, end
        )
    return _duration(entry, period_type, start, end, fy, fp)


def _duration(
    entry: MemoryEntry,
    kind: PeriodType,
    start: object,
    end: date,
    year: object,
    fiscal_period: str,
) -> ObservationPeriod:
    if (
        type(start) is not date
        or start >= end
        or label(entry, "period_kind") != "duration"
    ):
        raise InvalidMetric(MetricStatus.INCOMPARABLE_PERIODS)
    if (
        type(year) is not int
        or not 1 <= year <= 9999
        or fiscal_period
        not in (
            ("FY",) if kind is PeriodType.ANNUAL else ("Q1", "Q2", "Q3", "Q4")
        )
    ):
        raise InvalidMetric(MetricStatus.UNRESOLVED_PERIOD)
    return ObservationPeriod(kind, year, fiscal_period, start, end)


def _required_day(entry: MemoryEntry, name: str) -> date:
    result = field(entry, name)
    if type(result) is not date:
        raise InvalidMetric(MetricStatus.INVALID_SOURCE_VALUE)
    return result


def _metric_input(
    entry: MemoryEntry,
    selector: FactSelector,
    period: ObservationPeriod,
    filing_date: date,
) -> MetricInput:
    amount = field(entry, "value")
    if not isinstance(amount, Decimal) or not _valid_decimal(amount):
        raise InvalidMetric(MetricStatus.INVALID_SOURCE_VALUE)
    accession, form = label(entry, "accession_number"), label(
        entry, "form_type"
    )
    if not accession or not form:
        raise InvalidMetric(MetricStatus.INVALID_SOURCE_VALUE)
    return MetricInput(
        selector.concept,
        amount,
        label(entry, "unit"),
        period,
        accession,
        form,
        filing_date,
        label(entry, "filing_relation"),
        entry.reference,
        entry.provenance,
    )


def _valid_decimal(amount: Decimal) -> bool:
    if not amount.is_finite():
        return False
    digits = amount.as_tuple()
    return (
        isinstance(digits.exponent, int)
        and len(digits.digits) <= 128
        and -128 <= digits.exponent <= 128
        and -128 <= amount.adjusted() <= 128
    )


def validate_units(inputs: tuple[MetricInput, ...], scale: Scale) -> None:
    unit = inputs[0].unit
    pattern = r"[A-Z]{3}/shares" if scale is Scale.PER_SHARE else r"[A-Z]{3}"
    if not fullmatch(pattern, unit) or any(
        item.unit != unit for item in inputs
    ):
        raise InvalidMetric(MetricStatus.UNIT_MISMATCH)
