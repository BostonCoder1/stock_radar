"""Pure context calculations from independently authorized price evidence."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from enum import StrEnum

from stock_radar.agents.harness.bundles import BundleScope, MemoryEntry
from stock_radar.agents.harness.contracts import ContractError
from stock_radar.agents.harness.evidence import PitStatus
from stock_radar.agents.technical.feature_inputs import IndicatorStatus
from stock_radar.agents.technical.indicators import (
    IndicatorId,
    TechnicalIndicator,
    calculate_features,
)
from stock_radar.agents.technical.retrieval import PriceRetrieval
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from .alignment import AlignmentError, ComparisonApproval, ContextReason, align
from .retrieval import (
    AvailabilityStatus,
    CategoryAvailability,
    SectorMacroRetrieval,
)

VERSION = "4b-v1"
_PRECISION = Context(prec=50, rounding=ROUND_HALF_EVEN)


class ContextFeatureId(StrEnum):
    RELATIVE_RETURN20 = "relative_return20"
    RELATIVE_MOMENTUM5 = "relative_momentum5"
    VOLATILITY_SPREAD20 = "volatility_spread20"


_SPECS = (
    (ContextFeatureId.RELATIVE_MOMENTUM5, IndicatorId.RETURN5, "fraction"),
    (ContextFeatureId.RELATIVE_RETURN20, IndicatorId.RETURN20, "fraction"),
    (
        ContextFeatureId.VOLATILITY_SPREAD20,
        IndicatorId.VOLATILITY20,
        "annualized_fraction",
    ),
)
_REQUIRED = (
    IndicatorId.RETURN5,
    IndicatorId.RETURN20,
    IndicatorId.VOLATILITY20,
)


@dataclass(frozen=True, slots=True)
class SectorContextFeature:
    feature: ContextFeatureId
    version: str
    status: AvailabilityStatus
    reason: ContextReason | None
    value: Decimal | None
    unit: str
    target: TechnicalIndicator | None
    proxy: TechnicalIndicator | None
    pit_status: PitStatus
    known_at: datetime | None


@dataclass(frozen=True, slots=True)
class SectorContextResult:
    target_scope: BundleScope
    proxy_scope: BundleScope
    status: AvailabilityStatus
    categories: tuple[CategoryAvailability, ...]
    features: tuple[SectorContextFeature, ...]
    sources: tuple[MemoryEntry, ...]
    currency: str | None
    comparison_digest: str | None
    limitations: tuple[str, ...]
    digest: str

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class _Analysis:
    features: tuple[SectorContextFeature, ...]
    sources: tuple[MemoryEntry, ...] = ()
    currency: str | None = None
    approval_digest: str | None = None
    limitations: tuple[str, ...] = ()


def analyze_sector_context(
    target: PriceRetrieval,
    market: SectorMacroRetrieval,
    *,
    approval: ComparisonApproval | None = None,
) -> SectorContextResult:
    """Compare one canonical equity window against a separately admitted SPY window."""
    if (
        type(target) is not PriceRetrieval
        or type(market) is not SectorMacroRetrieval
        or approval is not None
        and type(approval) is not ComparisonApproval
    ):
        raise ContractError(
            "typed target, proxy, and comparison approval required"
        )
    try:
        result = _analyze(target, market, approval)
    except AlignmentError as error:
        result = _Analysis(
            tuple(
                _unavailable(key, unit, error.reason)
                for key, _, unit in _SPECS
            )
        )
    return _result(target, market, result)


def _analyze(
    target: PriceRetrieval,
    market: SectorMacroRetrieval,
    approval: ComparisonApproval | None,
) -> _Analysis:
    pair = align(target, market, approval)
    first = calculate_features((pair.target,), _REQUIRED)
    second = calculate_features((pair.proxy,), _REQUIRED)
    left = {row.indicator: row for row in first.indicators}
    right = {row.indicator: row for row in second.indicators}
    rows = tuple(
        _compare(
            key, unit, left[indicator], right[indicator], first.scope.cutoff
        )
        for key, indicator, unit in _SPECS
    )
    return _Analysis(
        rows,
        (*first.sources, *second.sources),
        pair.currency,
        fingerprint(asdict(approval)) if approval is not None else None,
        tuple(sorted(set(first.limitations) | set(second.limitations))),
    )


_REASONS = {
    IndicatorStatus.REVISION_CONFLICT: ContextReason.REVISION_CONFLICT,
    IndicatorStatus.UNSUPPORTED_ADJUSTMENT: ContextReason.INCOMPATIBLE_ADJUSTMENT,
    IndicatorStatus.MISSING_SESSIONS: ContextReason.MISSING_SESSIONS,
    IndicatorStatus.INSUFFICIENT_HISTORY: ContextReason.INSUFFICIENT_HISTORY,
    IndicatorStatus.PIT_INELIGIBLE: ContextReason.PIT_INELIGIBLE,
    IndicatorStatus.INVALID_PRICE: ContextReason.INVALID_EVIDENCE,
    IndicatorStatus.INVALID_EVIDENCE: ContextReason.INVALID_EVIDENCE,
}


def _compare(
    key: ContextFeatureId,
    unit: str,
    target: TechnicalIndicator,
    proxy: TechnicalIndicator,
    cutoff: datetime | None,
) -> SectorContextFeature:
    reason = _compatibility(unit, target, proxy, cutoff)
    if reason is not None:
        return _unavailable(key, unit, reason)
    assert target.value is not None and proxy.value is not None
    with localcontext(_PRECISION):
        amount = target.value - proxy.value
    return SectorContextFeature(
        key,
        VERSION,
        AvailabilityStatus.AVAILABLE,
        None,
        amount,
        unit,
        target,
        proxy,
        PitStatus.PIT_ELIGIBLE if cutoff else PitStatus.PIT_UNKNOWN,
        _known_at(target, proxy) if cutoff else None,
    )


def _known_at(
    target: TechnicalIndicator, proxy: TechnicalIndicator
) -> datetime:
    timestamps = tuple(
        row.known_at for row in (target, proxy) if row.known_at is not None
    )
    return max(timestamps)


def _compatibility(
    unit: str,
    target: TechnicalIndicator,
    proxy: TechnicalIndicator,
    cutoff: datetime | None,
) -> ContextReason | None:
    for status, reason in _REASONS.items():
        if status in (target.status, proxy.status):
            return reason
    if target.unit != unit or proxy.unit != unit:
        return ContextReason.UNIT_MISMATCH
    if (target.first_session, target.last_session) != (
        proxy.first_session,
        proxy.last_session,
    ):
        return ContextReason.MISALIGNED_SESSIONS
    if cutoff is not None and any(
        row.pit_status is not PitStatus.PIT_ELIGIBLE
        or row.known_at is None
        or row.known_at > cutoff
        for row in (target, proxy)
    ):
        return ContextReason.PIT_INELIGIBLE
    return None


def _unavailable(
    key: ContextFeatureId, unit: str, reason: ContextReason
) -> SectorContextFeature:
    status = (
        AvailabilityStatus.PIT_INELIGIBLE
        if reason is ContextReason.PIT_INELIGIBLE
        else AvailabilityStatus.UNAVAILABLE
    )
    return SectorContextFeature(
        key,
        VERSION,
        status,
        reason,
        None,
        unit,
        None,
        None,
        PitStatus.PIT_UNKNOWN,
        None,
    )


def _result(
    target: PriceRetrieval,
    market: SectorMacroRetrieval,
    analysis: _Analysis,
) -> SectorContextResult:
    categories = market.evidence.categories
    result = SectorContextResult(
        target.bundle.scope,
        market.evidence.scope,
        _status(analysis, categories),
        categories,
        analysis.features,
        analysis.sources,
        analysis.currency,
        analysis.approval_digest,
        analysis.limitations,
        "",
    )
    return replace(result, digest=fingerprint(asdict(result)))


def _status(
    analysis: _Analysis, categories: tuple[CategoryAvailability, ...]
) -> AvailabilityStatus:
    outcomes = {row.status for row in analysis.features}
    if outcomes == {AvailabilityStatus.AVAILABLE} and all(
        item.status is AvailabilityStatus.AVAILABLE for item in categories
    ):
        return AvailabilityStatus.AVAILABLE
    if AvailabilityStatus.AVAILABLE in outcomes:
        return AvailabilityStatus.PARTIAL
    if AvailabilityStatus.PIT_INELIGIBLE in outcomes:
        return AvailabilityStatus.PIT_INELIGIBLE
    return AvailabilityStatus.UNAVAILABLE
