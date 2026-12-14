"""Evidence-linked measurements for deterministic risk assessment."""

from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from decimal import Decimal, localcontext
from enum import StrEnum

from stock_radar.agents.harness.bundles import (
    BundleScope,
    MemoryEntry,
    bundle_scope,
)
from stock_radar.agents.harness.contracts import ContractError, Role
from stock_radar.agents.harness.evidence import EvidenceRef, PitStatus
from stock_radar.agents.harness.state import Phase, RunState
from stock_radar.agents.sector_macro.alignment import (
    ComparisonApproval,
    ContextReason,
)
from stock_radar.agents.sector_macro.analysis import (
    ContextFeatureId,
    SectorContextFeature,
    SectorContextResult,
    analyze_sector_context,
)
from stock_radar.agents.sector_macro.retrieval import SectorMacroRetrieval
from stock_radar.agents.technical.feature_inputs import IndicatorStatus
from stock_radar.agents.technical.indicators import (
    IndicatorId,
    TechnicalIndicator,
    calculate_features,
    fractional_return,
)
from stock_radar.agents.technical.retrieval import (
    PriceEvidenceBundle,
    PriceRetrieval,
)
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from .contracts import (
    RiskAssessment,
    RiskCertification,
    RiskInputs,
    RiskPolicy,
    RiskProposal,
    RiskReason,
    RiskRule,
)
from .evaluation import (
    _EXACT,
    _REPORT,
    _evaluate_with_measures,
    _Measure,
    _Measurements,
    _Projection,
)

VERSION = "5b-v1"


class RiskMetricId(StrEnum):
    REALIZED_VOLATILITY = "realized_volatility20"
    MAX_DRAWDOWN = "max_drawdown20"
    DOWNSIDE_VOLATILITY = "downside_volatility20"
    BENCHMARK_VOLATILITY_SPREAD = "benchmark_volatility_spread20"
    SINGLE_POSITION = "single_position"
    SECTOR_CONCENTRATION = "sector_concentration"
    GROSS_EXPOSURE = "gross_exposure"
    NET_EXPOSURE = "net_exposure"
    LIQUIDITY_COVERAGE = "liquidity_coverage"
    ORDER_PARTICIPATION = "order_participation"
    WEIGHT_BALANCE = "weight_balance"


class RiskMetricStatus(StrEnum):
    CALCULATED = "calculated"
    NOT_EVALUABLE = "not_evaluable"


class MetricReason(StrEnum):
    INVALID_DENOMINATOR = "invalid_denominator"
    WEIGHTS_DO_NOT_RECONCILE = "weights_do_not_reconcile"


_REASON = RiskReason | IndicatorStatus | ContextReason | MetricReason
_PRICE_UNITS = {
    RiskMetricId.REALIZED_VOLATILITY: "annualized_fraction",
    RiskMetricId.MAX_DRAWDOWN: "fraction",
    RiskMetricId.DOWNSIDE_VOLATILITY: "annualized_fraction",
}
_EXPOSURES = {
    RiskRule.SINGLE_POSITION: RiskMetricId.SINGLE_POSITION,
    RiskRule.SECTOR_CONCENTRATION: RiskMetricId.SECTOR_CONCENTRATION,
    RiskRule.GROSS_EXPOSURE: RiskMetricId.GROSS_EXPOSURE,
    RiskRule.NET_EXPOSURE: RiskMetricId.NET_EXPOSURE,
    RiskRule.MIN_COVERAGE: RiskMetricId.LIQUIDITY_COVERAGE,
}


@dataclass(frozen=True, slots=True)
class BenchmarkRiskInput:
    target: PriceRetrieval
    proxy: SectorMacroRetrieval
    approval: ComparisonApproval


@dataclass(frozen=True, slots=True)
class PortfolioWeight:
    security_id: str
    nav_fraction: Decimal


@dataclass(frozen=True, slots=True)
class RiskMetricResult:
    metric: RiskMetricId
    unit: str
    status: RiskMetricStatus
    value: Decimal | None
    reason: _REASON | None
    evidence: tuple[EvidenceRef, ...]
    pit_status: PitStatus
    known_at: datetime | None
    sessions: tuple[date, date] | None = None
    input_version: str | None = None
    limitations: tuple[str, ...] = ()
    version: str = VERSION
    digest: str = ""


@dataclass(frozen=True, slots=True)
class RiskMetricSet:
    scope: BundleScope
    assessment: RiskAssessment
    metrics: tuple[RiskMetricResult, ...]
    weights: tuple[PortfolioWeight, ...]
    cash_weight: Decimal | None
    sources: tuple[MemoryEntry, ...]
    version: str = VERSION
    digest: str = ""

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class _PriceMetrics:
    rows: tuple[RiskMetricResult, ...]
    sources: tuple[MemoryEntry, ...] = ()


def calculate_risk_metrics(
    state: RunState,
    policy: RiskPolicy,
    proposal: RiskProposal,
    inputs: RiskInputs,
    *,
    certification: RiskCertification | None = None,
    prices: tuple[PriceEvidenceBundle, ...] = (),
    benchmark: BenchmarkRiskInput | None = None,
) -> RiskMetricSet:
    assessment, measures = _evaluate_with_measures(
        state, policy, proposal, inputs, certification
    )
    target = _price_metrics(state, prices)
    relative = _benchmark(state, prices, benchmark, target)
    portfolio, weights, cash = _portfolio_metrics(
        assessment, measures, proposal
    )
    return _result(
        bundle_scope(state.manifest),
        assessment,
        target,
        relative,
        portfolio,
        weights,
        cash,
    )


def _result(
    scope: BundleScope,
    assessment: RiskAssessment,
    target: _PriceMetrics,
    relative: _PriceMetrics,
    portfolio: tuple[RiskMetricResult, ...],
    weights: tuple[PortfolioWeight, ...],
    cash: Decimal | None,
) -> RiskMetricSet:
    rows = tuple(
        sorted(
            target.rows + relative.rows + portfolio, key=lambda row: row.metric
        )
    )
    sources = {
        entry.reference.evidence_id: entry
        for entry in (*target.sources, *relative.sources)
    }
    result = RiskMetricSet(
        scope,
        assessment,
        rows,
        weights,
        cash,
        tuple(sources[key] for key in sorted(sources)),
    )
    return replace(result, digest=fingerprint(asdict(result)))


def _price_reason(
    state: RunState, prices: tuple[PriceEvidenceBundle, ...]
) -> _REASON | None:
    if (
        type(prices) is not tuple
        or len(prices) > 4
        or any(type(bundle) is not PriceEvidenceBundle for bundle in prices)
    ):
        raise ContractError("up to four certified 3A windows required")
    if not prices:
        return RiskReason.MISSING_INPUT
    if state.phase is not Phase.RUNNING or state.target is None:
        return RiskReason.SCOPE_MISMATCH
    for bundle in prices:
        reason = _bundle_reason(state, bundle)
        if reason is not None:
            return reason
    return None


def _bundle_reason(
    state: RunState, bundle: PriceEvidenceBundle
) -> _REASON | None:
    if bundle.scope != bundle_scope(state.manifest):
        return RiskReason.SCOPE_MISMATCH
    evidence = bundle.evidence
    if evidence is None:
        return None
    binding, target = evidence.target, state.target
    if target is None or (
        evidence.role is not Role.TECHNICAL
        or binding.security_id != target.security_id
        or binding.issuer_cik != target.issuer_cik
        or binding.identity_date != target.identity_date
    ):
        return RiskReason.SCOPE_MISMATCH
    return _check_registration(state, bundle.observations)


def _check_registration(
    state: RunState, entries: tuple[MemoryEntry, ...]
) -> _REASON | None:
    registered = {ref.evidence_id: ref for ref in state.references}
    for entry in entries:
        ref = entry.reference
        if not ref.is_admissible(state.manifest):
            return RiskReason.PIT_INELIGIBLE
        if registered.get(ref.evidence_id) != ref:
            return RiskReason.UNREGISTERED_EVIDENCE
    return None


def _price_metrics(
    state: RunState, prices: tuple[PriceEvidenceBundle, ...]
) -> _PriceMetrics:
    reason = _price_reason(state, prices)
    if reason is not None:
        return _price_unavailable(reason)
    features = calculate_features(prices, (IndicatorId.VOLATILITY20,))
    volatility = features.indicators[0]
    if volatility.value is None:
        return _price_unavailable(volatility.status, volatility.limitations)
    sources = {
        entry.reference.evidence_id: entry for entry in features.sources
    }
    window = tuple(sources[key] for key in volatility.evidence_ids)
    return _PriceMetrics(_window_metrics(volatility, window), window)


def _price_unavailable(
    reason: _REASON, limitations: tuple[str, ...] = ()
) -> _PriceMetrics:
    return _PriceMetrics(
        tuple(
            _unavailable(key, unit, reason, limitations)
            for key, unit in _PRICE_UNITS.items()
        )
    )


def _close(entry: MemoryEntry) -> Decimal:
    close = dict(entry.observation.fields)["close"]
    assert isinstance(close, Decimal)
    return close


def _drawdown(closes: tuple[Decimal, ...]) -> Decimal:
    peak = closes[0]
    worst = Decimal(0)
    for close in closes:
        peak = max(peak, close)
        worst = max(worst, (peak - close) / peak)
    return worst


def _downside(closes: tuple[Decimal, ...]) -> Decimal:
    losses = (
        min(Decimal(0), fractional_return(first, last))
        for first, last in zip(closes, closes[1:])
    )
    squares = sum((loss * loss for loss in losses), Decimal(0))
    return (squares / (len(closes) - 1) * 252).sqrt()


def _window_metrics(
    volatility: TechnicalIndicator, window: tuple[MemoryEntry, ...]
) -> tuple[RiskMetricResult, ...]:
    assert volatility.value is not None
    closes = tuple(_close(entry) for entry in window)
    with localcontext(_REPORT):
        values = volatility.value, _drawdown(closes), _downside(closes)
    refs = tuple(entry.reference for entry in window)
    return tuple(
        _price_value(key, value, volatility, refs)
        for key, value in zip(_PRICE_UNITS, values, strict=True)
    )


def _price_value(
    key: RiskMetricId,
    value: Decimal,
    indicator: TechnicalIndicator,
    refs: tuple[EvidenceRef, ...],
) -> RiskMetricResult:
    assert indicator.first_session is not None
    assert indicator.last_session is not None
    return _seal(
        RiskMetricResult(
            key,
            _PRICE_UNITS.get(key, indicator.unit),
            RiskMetricStatus.CALCULATED,
            value,
            None,
            refs,
            indicator.pit_status,
            indicator.known_at,
            (indicator.first_session, indicator.last_session),
            indicator.version,
            indicator.limitations,
        )
    )


def _benchmark(
    state: RunState,
    prices: tuple[PriceEvidenceBundle, ...],
    data: BenchmarkRiskInput | None,
    target: _PriceMetrics,
) -> _PriceMetrics:
    if data is None:
        return _benchmark_unavailable(RiskReason.MISSING_INPUT)
    if type(data) is not BenchmarkRiskInput:
        raise ContractError("typed benchmark evidence required")
    if not target.sources:
        return _benchmark_unavailable(
            target.rows[0].reason or RiskReason.MISSING_INPUT
        )
    if (
        len(prices) != 1
        or data.target.bundle != prices[0]
        or data.target.execution.result.manifest != state.manifest
    ):
        return _benchmark_unavailable(RiskReason.SCOPE_MISMATCH)
    context = analyze_sector_context(
        data.target, data.proxy, approval=data.approval
    )
    return _benchmark_value(context)


def _benchmark_value(context: SectorContextResult) -> _PriceMetrics:
    feature = next(
        row
        for row in context.features
        if row.feature is ContextFeatureId.VOLATILITY_SPREAD20
    )
    if feature.value is None:
        return _benchmark_unavailable(
            feature.reason or RiskReason.MISSING_INPUT
        )
    assert feature.target is not None and feature.proxy is not None
    sources = {entry.reference.evidence_id: entry for entry in context.sources}
    keys = (*feature.target.evidence_ids, *feature.proxy.evidence_ids)
    if len(set(keys)) != len(keys):
        return _benchmark_unavailable(IndicatorStatus.INVALID_EVIDENCE)
    window = tuple(sources[key] for key in keys)
    return _PriceMetrics(
        (_spread(feature, window, context.limitations),), window
    )


def _spread(
    feature: SectorContextFeature,
    window: tuple[MemoryEntry, ...],
    limitations: tuple[str, ...],
) -> RiskMetricResult:
    assert feature.target is not None and feature.value is not None
    indicator = replace(
        feature.target,
        version=feature.version,
        pit_status=feature.pit_status,
        known_at=feature.known_at,
        limitations=limitations,
    )
    return _price_value(
        RiskMetricId.BENCHMARK_VOLATILITY_SPREAD,
        feature.value,
        indicator,
        tuple(entry.reference for entry in window),
    )


def _benchmark_unavailable(reason: _REASON) -> _PriceMetrics:
    return _PriceMetrics(
        (
            _unavailable(
                RiskMetricId.BENCHMARK_VOLATILITY_SPREAD,
                "annualized_fraction",
                reason,
            ),
        )
    )


def _portfolio_metrics(
    assessment: RiskAssessment,
    data: _Measurements,
    proposal: RiskProposal,
) -> tuple[
    tuple[RiskMetricResult, ...], tuple[PortfolioWeight, ...], Decimal | None
]:
    measures = dict(data.entries)
    rows = tuple(
        _exposure(key, rule, measures.get(rule), assessment)
        for rule, key in _EXPOSURES.items()
    )
    weights, cash, balance = _weights(
        data.projection, _missing_reason(assessment, RiskRule.GROSS_EXPOSURE)
    )
    participation = _participation(measures, proposal, assessment)
    return (*rows, balance, participation), weights, cash


def _missing_reason(assessment: RiskAssessment, rule: RiskRule) -> RiskReason:
    return next(
        (
            issue.reason
            for issue in assessment.not_evaluable
            if issue.rule in (None, rule)
            and issue.reason is not RiskReason.MISSING_LIMIT
        ),
        RiskReason.MISSING_INPUT,
    )


def _exposure(
    key: RiskMetricId,
    rule: RiskRule,
    measure: _Measure | None,
    assessment: RiskAssessment,
) -> RiskMetricResult:
    unit = (
        "session_fraction" if rule is RiskRule.MIN_COVERAGE else "nav_fraction"
    )
    if measure is None:
        return _unavailable(key, unit, _missing_reason(assessment, rule))
    return _ratio(key, unit, measure)


def _participation(
    measures: dict[RiskRule, _Measure],
    proposal: RiskProposal,
    assessment: RiskAssessment,
) -> RiskMetricResult:
    key = RiskMetricId.ORDER_PARTICIPATION
    price = measures.get(RiskRule.MIN_PRICE)
    liquidity = measures.get(RiskRule.MIN_LIQUIDITY)
    if price is None or liquidity is None:
        return _unavailable(
            key,
            "fraction",
            _missing_reason(assessment, RiskRule.MIN_LIQUIDITY),
        )
    with localcontext(_EXACT):
        value = abs(proposal.quantity) * price.numerator
    return _ratio(
        key,
        "fraction",
        _Measure(
            value, liquidity.numerator, (*price.evidence, *liquidity.evidence)
        ),
    )


def _weights(
    projection: _Projection | None, reason: RiskReason
) -> tuple[tuple[PortfolioWeight, ...], Decimal | None, RiskMetricResult]:
    key, unit = RiskMetricId.WEIGHT_BALANCE, "nav_fraction"
    if projection is None:
        return (), None, _unavailable(key, unit, reason)
    with localcontext(_EXACT):
        total = sum(
            (amount for _, amount in projection.amounts), projection.cash
        )
    if total != projection.nav:
        reason_row = _unavailable(
            key, unit, MetricReason.WEIGHTS_DO_NOT_RECONCILE
        )
        return (), None, reason_row
    weights, cash = _normalized_weights(projection)
    balance = _ratio(
        key, unit, _Measure(total, projection.nav, projection.evidence)
    )
    return weights, cash, balance


def _normalized_weights(
    projection: _Projection,
) -> tuple[tuple[PortfolioWeight, ...], Decimal]:
    with localcontext(_REPORT):
        weights = tuple(
            PortfolioWeight(security, amount / projection.nav)
            for security, amount in projection.amounts
        )
        return weights, projection.cash / projection.nav


def _ratio(
    key: RiskMetricId, unit: str, measure: _Measure
) -> RiskMetricResult:
    refs = tuple(
        sorted(set(measure.evidence), key=lambda ref: ref.evidence_id)
    )
    if measure.denominator <= 0:
        return _unavailable(
            key, unit, MetricReason.INVALID_DENOMINATOR, evidence=refs
        )
    with localcontext(_REPORT):
        value = measure.numerator / measure.denominator
    return _certified_value(key, unit, value, refs)


def _certified_value(
    key: RiskMetricId, unit: str, value: Decimal, refs: tuple[EvidenceRef, ...]
) -> RiskMetricResult:
    times = tuple(ref.known_at for ref in refs if ref.known_at is not None)
    return _seal(
        RiskMetricResult(
            key,
            unit,
            RiskMetricStatus.CALCULATED,
            value,
            None,
            refs,
            PitStatus.PIT_ELIGIBLE,
            max(times),
            input_version="5a",
        )
    )


def _unavailable(
    key: RiskMetricId,
    unit: str,
    reason: _REASON,
    limitations: tuple[str, ...] = (),
    *,
    evidence: tuple[EvidenceRef, ...] = (),
) -> RiskMetricResult:
    return _seal(
        RiskMetricResult(
            key,
            unit,
            RiskMetricStatus.NOT_EVALUABLE,
            None,
            reason,
            evidence,
            PitStatus.PIT_UNKNOWN,
            None,
            limitations=limitations,
        )
    )


def _seal(row: RiskMetricResult) -> RiskMetricResult:
    return replace(row, digest=fingerprint(asdict(row)))
