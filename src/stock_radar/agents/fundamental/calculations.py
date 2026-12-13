"""Deterministic calculations over admitted fundamental evidence."""

from dataclasses import asdict, replace
from datetime import date, datetime
from decimal import (
    Context,
    Decimal,
    DecimalException,
    Inexact,
    ROUND_HALF_EVEN,
    localcontext,
)

from stock_radar.agents.harness.contracts import ContractError
from stock_radar.agents.harness.evidence import PitStatus
from stock_radar.agents.tools.contracts import fingerprint

from .contracts import FundamentalEvidenceBundle, PeriodType
from .metric_inputs import (
    InvalidMetric,
    resolve_input,
    validate_scope,
    validate_units,
)
from .metrics import (
    CALCULATOR_VERSION,
    INCOMPLETE_DEBT_METRICS,
    REGISTRY,
    DerivedFinancialMetric,
    Formula,
    MetricId,
    MetricInput,
    MetricLimitation,
    MetricRequest,
    MetricSpec,
    MetricStatus,
    ObservationPeriod,
    Scale,
)


_EXACT = Context(prec=512, rounding=ROUND_HALF_EVEN, traps=[Inexact])
_RATIO = Context(prec=34, rounding=ROUND_HALF_EVEN)
_HUNDRED = Decimal(100)
_QUARTERS = ("Q1", "Q2", "Q3", "Q4")
_GROWTH = frozenset({Formula.YEAR_OVER_YEAR, Formula.SEQUENTIAL})


def calculate_metrics(
    bundle: FundamentalEvidenceBundle,
    requests: tuple[MetricRequest, ...],
) -> tuple[DerivedFinancialMetric, ...]:
    """Calculate a bounded batch without changing source evidence."""
    if not isinstance(bundle, FundamentalEvidenceBundle):
        raise ContractError("validated fundamental evidence bundle required")
    if (
        type(requests) is not tuple
        or not 1 <= len(requests) <= 64
        or any(type(request) is not MetricRequest for request in requests)
    ):
        raise ContractError("bounded immutable metric requests required")
    return tuple(
        calculate_metric(bundle, request)
        for request in sorted(requests, key=_request_key)
    )


def _request_key(request: MetricRequest) -> tuple[str, str]:
    return request.metric, fingerprint(asdict(request))


def calculate_metric(
    bundle: FundamentalEvidenceBundle, request: MetricRequest
) -> DerivedFinancialMetric:
    if (
        not isinstance(bundle, FundamentalEvidenceBundle)
        or type(request) is not MetricRequest
    ):
        raise ContractError(
            "validated evidence and typed metric request required"
        )
    result = _empty(bundle, request)
    try:
        spec = _get_spec(request)
        result = replace(result, formula=spec.formula, scale=spec.output_scale)
        validate_scope(bundle)
        selected = _select(bundle, request, spec)
        result = replace(result, inputs=selected, period=selected[0].period)
        result = _evaluate(result, spec)
    except InvalidMetric as error:
        result = _with_error(result, error)
    except DecimalException:
        result = replace(result, status=MetricStatus.INVALID_SOURCE_VALUE)
    return replace(result, digest=fingerprint(asdict(result)))


def _with_error(
    result: DerivedFinancialMetric, error: InvalidMetric
) -> DerivedFinancialMetric:
    return replace(
        result,
        status=error.status,
        limitations=(*result.limitations, *error.limitations),
    )


def _empty(
    bundle: FundamentalEvidenceBundle, request: MetricRequest
) -> DerivedFinancialMetric:
    archive = bundle.scope.descriptive_only
    limits = (MetricLimitation.DESCRIPTIVE_ONLY,) if archive else ()
    issuer = bundle.target.issuer_cik if bundle.target else None
    return DerivedFinancialMetric(
        request,
        bundle.scope,
        issuer,
        MetricStatus.INSUFFICIENT_EVIDENCE,
        None,
        None,
        None,
        None,
        (),
        None,
        CALCULATOR_VERSION,
        PitStatus.PIT_UNKNOWN,
        None,
        limits,
        "",
    )


def _get_spec(request: MetricRequest) -> MetricSpec:
    try:
        metric = MetricId(request.metric)
    except ValueError:
        raise InvalidMetric(MetricStatus.UNSUPPORTED_METRIC) from None
    if metric in INCOMPLETE_DEBT_METRICS:
        raise InvalidMetric(
            MetricStatus.INSUFFICIENT_EVIDENCE,
            MetricLimitation.DEBT_COVERAGE_INCOMPLETE,
        )
    return REGISTRY[metric]


def _select(
    bundle: FundamentalEvidenceBundle,
    request: MetricRequest,
    spec: MetricSpec,
) -> tuple[MetricInput, ...]:
    if len(request.inputs) != len(spec.concepts) or any(
        item.concept not in permitted
        for item, permitted in zip(request.inputs, spec.concepts, strict=True)
    ):
        raise InvalidMetric(MetricStatus.INSUFFICIENT_EVIDENCE)
    return tuple(resolve_input(bundle, item) for item in request.inputs)


def _evaluate(
    result: DerivedFinancialMetric, spec: MetricSpec
) -> DerivedFinancialMetric:
    inputs = result.inputs
    validate_units(inputs, spec.input_scale)
    _check_periods(inputs, spec.formula)
    with localcontext(_EXACT):
        amount = _formula(spec.formula, inputs)
    known = _known_at(inputs) if result.scope.cutoff is not None else None
    return replace(
        result,
        status=MetricStatus.CALCULATED,
        amount=amount,
        known_at=known,
        unit=_output_unit(inputs[0].unit, spec.output_scale),
        pit_status=(
            PitStatus.PIT_ELIGIBLE
            if known is not None
            else PitStatus.PIT_UNKNOWN
        ),
    )


def _known_at(inputs: tuple[MetricInput, ...]) -> datetime:
    timestamps = tuple(
        item.reference.known_at
        for item in inputs
        if item.reference.known_at is not None
    )
    if len(timestamps) != len(inputs):
        raise InvalidMetric(MetricStatus.PIT_INELIGIBLE)
    return max(timestamps)


def _output_unit(original: str, scale: Scale) -> str:
    if scale is Scale.PERCENT:
        return "%"
    if scale is Scale.MULTIPLE:
        return "x"
    return original


def _check_periods(inputs: tuple[MetricInput, ...], formula: Formula) -> None:
    current = inputs[0]
    if formula is Formula.RATIO:
        if current.period.type is not PeriodType.INSTANT:
            raise InvalidMetric(MetricStatus.INCOMPARABLE_PERIODS)
    elif any(item.period.type is PeriodType.INSTANT for item in inputs):
        raise InvalidMetric(MetricStatus.INCOMPARABLE_PERIODS)
    if formula in _GROWTH:
        _check_growth(current, inputs[1], formula)
        return
    basis = _disclosure(current)
    for item in inputs[1:]:
        if item.period != current.period:
            raise InvalidMetric(MetricStatus.INCOMPARABLE_PERIODS)
        if _disclosure(item) != basis:
            raise InvalidMetric(
                MetricStatus.REVISION_AMBIGUOUS,
                MetricLimitation.DISCLOSURE_MISMATCH,
            )


def _disclosure(item: MetricInput) -> tuple[str, str, date]:
    return item.accession, item.form, item.filing_date


def _check_growth(
    current: MetricInput, prior: MetricInput, formula: Formula
) -> None:
    first, second = current.period, prior.period
    if current.concept != prior.concept or first.type is not second.type:
        raise InvalidMetric(MetricStatus.INCOMPARABLE_PERIODS)
    assert first.start is not None and second.start is not None
    if (
        first.start <= second.end
        or abs(_duration(first) - _duration(second)) > 7
    ):
        raise InvalidMetric(MetricStatus.INCOMPARABLE_PERIODS)
    compatible = (
        _year_over_year(first, second)
        if formula is Formula.YEAR_OVER_YEAR
        else _sequential(first, second)
    )
    if not compatible:
        raise InvalidMetric(MetricStatus.INCOMPARABLE_PERIODS)


def _duration(period: ObservationPeriod) -> int:
    assert period.start is not None
    return (period.end - period.start).days + 1


def _year_over_year(
    current: ObservationPeriod, prior: ObservationPeriod
) -> bool:
    assert current.fiscal_year is not None and prior.fiscal_year is not None
    return (
        current.fiscal_year == prior.fiscal_year + 1
        and current.fiscal_period == prior.fiscal_period
        and 358 <= (current.end - prior.end).days <= 372
    )


def _sequential(current: ObservationPeriod, prior: ObservationPeriod) -> bool:
    if current.type is not PeriodType.QUARTER:
        return False
    assert current.start is not None and prior.fiscal_year is not None
    assert prior.fiscal_period is not None
    quarter = _QUARTERS.index(prior.fiscal_period)
    return (
        current.fiscal_year == prior.fiscal_year + int(quarter == 3)
        and current.fiscal_period == _QUARTERS[(quarter + 1) % 4]
        and (current.start - prior.end).days == 1
    )


def _formula(formula: Formula, inputs: tuple[MetricInput, ...]) -> Decimal:
    values = tuple(item.value for item in inputs)
    if formula in _GROWTH:
        return _growth(values[0], values[1])
    if formula is Formula.MARGIN:
        return _divide(values[0] * _HUNDRED, values[1])
    if formula is Formula.RATIO:
        if values[0] < 0:
            raise InvalidMetric(MetricStatus.INVALID_SOURCE_VALUE)
        return _divide(values[0], values[1])
    if formula is Formula.DILUTION_GAP:
        return values[0] - values[1]
    if formula in (Formula.FREE_CASH_FLOW, Formula.FREE_CASH_FLOW_MARGIN):
        return _free_cash_flow(formula, values)
    if formula is Formula.CAPEX_MAGNITUDE:
        _validate_capex(values[0])
    return values[0]


def _growth(current: Decimal, prior: Decimal) -> Decimal:
    if (current < 0 < prior) or (prior < 0 < current):
        raise InvalidMetric(
            MetricStatus.INVALID_DENOMINATOR, MetricLimitation.SIGN_TRANSITION
        )
    return _divide((current - prior) * _HUNDRED, prior)


def _validate_capex(value: Decimal) -> None:
    if value < 0:
        raise InvalidMetric(
            MetricStatus.INVALID_SOURCE_VALUE,
            MetricLimitation.SIGNED_CAPEX_UNSUPPORTED,
        )


def _free_cash_flow(formula: Formula, values: tuple[Decimal, ...]) -> Decimal:
    _validate_capex(values[1])
    amount = values[0] - values[1]
    if formula is Formula.FREE_CASH_FLOW_MARGIN:
        return _divide(amount * _HUNDRED, values[2])
    return amount


def _divide(numerator: Decimal, denominator: Decimal) -> Decimal:
    if denominator <= 0:
        raise InvalidMetric(
            MetricStatus.INVALID_DENOMINATOR, MetricLimitation.NONPOSITIVE_BASE
        )
    with localcontext(_RATIO) as ratio:
        return ratio.divide(numerator, denominator)
