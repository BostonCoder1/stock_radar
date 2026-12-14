"""Golden and fail-closed measurements through the 5A/3A boundaries."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

import pytest

from stock_radar.agents.harness.evidence import PitStatus
from stock_radar.agents.harness.state import (
    EventKind,
    RunState,
    StepEvent,
    advance,
)
from stock_radar.agents.risk.contracts import RiskReason, RiskStatus
from stock_radar.agents.risk.metrics import (
    BenchmarkRiskInput,
    MetricReason,
    RiskMetricId,
    RiskMetricResult,
    RiskMetricSet,
    RiskMetricStatus,
    calculate_risk_metrics,
)
from stock_radar.agents.risk.evaluation import evaluate_risk
from stock_radar.agents.technical.feature_inputs import IndicatorStatus
from stock_radar.agents.technical.retrieval import PriceRetrieval
import test_sector_context_analysis as market_fixtures
from test_risk_evaluation import OTHER, _cert, _fixture, _tight_exposure_policy
from test_tool_gateway import AAPL, CUTOFF, clock


def _row(result: RiskMetricSet, key: RiskMetricId) -> RiskMetricResult:
    return next(row for row in result.metrics if row.metric is key)


def _register_prices(state: RunState, prices: PriceRetrieval) -> RunState:
    refs = prices.execution.result.references
    if not refs:
        return state
    event = StepEvent(
        state.request.run_id,
        "register-risk-prices",
        state.next_sequence,
        EventKind.REGISTER_EVIDENCE,
        reference_ids=tuple(ref.evidence_id for ref in refs),
    )
    return advance(state, event, references=refs, clock=clock)


def test_certified_portfolio_metrics_and_policy_parity() -> None:
    state, policy, proposal, inputs = _fixture()
    certification = _cert(state, policy, inputs)
    result = calculate_risk_metrics(
        state, policy, proposal, inputs, certification=certification
    )
    assert result.assessment == evaluate_risk(
        state, policy, proposal, inputs, certification=certification
    )
    assert result.assessment.status is RiskStatus.PASS
    assert _row(result, RiskMetricId.GROSS_EXPOSURE).value == Decimal(".4")
    assert _row(result, RiskMetricId.NET_EXPOSURE).value == Decimal(".2")
    assert _row(result, RiskMetricId.SECTOR_CONCENTRATION).value == Decimal(
        ".4"
    )
    assert _row(result, RiskMetricId.WEIGHT_BALANCE).value == Decimal(1)
    weights = {item.security_id: item.nav_fraction for item in result.weights}
    assert weights == {AAPL: Decimal(".3"), OTHER: Decimal("-.1")}
    assert result.cash_weight == Decimal(".8")


def test_participation_and_coverage_keep_certified_market_lineage() -> None:
    state, policy, proposal, inputs = _fixture()
    result = calculate_risk_metrics(
        state,
        policy,
        proposal,
        inputs,
        certification=_cert(state, policy, inputs),
    )
    participation = _row(result, RiskMetricId.ORDER_PARTICIPATION)
    assert inputs.market is not None
    assert participation.value == Decimal(".0005")
    assert participation.evidence == (inputs.market.stamp.reference,)
    assert participation.known_at == CUTOFF
    assert _row(result, RiskMetricId.LIQUIDITY_COVERAGE).value == Decimal(
        ".95"
    )


def test_missing_advisory_never_weakens_veto() -> None:
    state, policy, proposal, inputs = _fixture()
    policy = _tight_exposure_policy(policy)
    inputs = replace(inputs, sectors=None)
    result = calculate_risk_metrics(
        state,
        policy,
        proposal,
        inputs,
        certification=_cert(state, policy, inputs),
    )
    assert result.assessment.status is RiskStatus.VETO
    assert result.assessment.violations
    assert (
        _row(result, RiskMetricId.SECTOR_CONCENTRATION).status
        is RiskMetricStatus.NOT_EVALUABLE
    )


@pytest.mark.parametrize("defect", ["unknown", "future", "revision"])
def test_bad_portfolio_evidence_never_yields_exposures(defect: str) -> None:
    state, policy, proposal, inputs = _fixture(defect=defect)
    result = calculate_risk_metrics(
        state,
        policy,
        proposal,
        inputs,
        certification=_cert(state, policy, inputs),
    )
    assert result.assessment.status is not RiskStatus.PASS
    assert _row(result, RiskMetricId.GROSS_EXPOSURE).value is None
    assert not result.weights


def test_missing_holdings_and_zero_liquidity_are_explicit() -> None:
    state, policy, proposal, inputs = _fixture()
    assert inputs.market is not None
    inputs = replace(
        inputs,
        portfolio=None,
        market=replace(inputs.market, traded_notional=Decimal(0)),
    )
    result = calculate_risk_metrics(
        state,
        policy,
        proposal,
        inputs,
        certification=_cert(state, policy, inputs),
    )
    assert result.assessment.status is RiskStatus.VETO
    assert _row(result, RiskMetricId.WEIGHT_BALANCE).value is None
    assert (
        _row(result, RiskMetricId.ORDER_PARTICIPATION).reason
        is MetricReason.INVALID_DENOMINATOR
    )


def _declining_quote(index: int, ticker: str) -> Decimal:
    return Decimal(100 if index == 0 or ticker == "SPY" else 80)


@pytest.mark.parametrize("historical", [True, False])
def test_price_golden_values_and_replay(
    monkeypatch: pytest.MonkeyPatch, historical: bool
) -> None:
    result = _golden_run(monkeypatch, historical)
    _assert_price_values(result, historical)
    assert result.to_json() == _golden_run(monkeypatch, historical).to_json()
    assert result.assessment.status is RiskStatus.ABSTAIN


def _golden_run(
    monkeypatch: pytest.MonkeyPatch, historical: bool
) -> RiskMetricSet:
    monkeypatch.setattr(market_fixtures, "_quote", _declining_quote)
    target, proxy = market_fixtures._pair(monkeypatch, historical=historical)
    state, policy, proposal, inputs = _fixture(historical=historical)
    state = _register_prices(state, target)
    benchmark = BenchmarkRiskInput(
        target, proxy, market_fixtures._approval(target, proxy)
    )
    return calculate_risk_metrics(
        state,
        policy,
        proposal,
        inputs,
        prices=(target.bundle,),
        benchmark=benchmark,
    )


def _assert_price_values(result: RiskMetricSet, historical: bool) -> None:
    drawdown = _row(result, RiskMetricId.MAX_DRAWDOWN)
    downside = _row(result, RiskMetricId.DOWNSIDE_VOLATILITY)
    realized = _row(result, RiskMetricId.REALIZED_VOLATILITY)
    spread = _row(result, RiskMetricId.BENCHMARK_VOLATILITY_SPREAD)
    with localcontext() as context:
        context.prec = 50
        expected = Decimal(".504").sqrt()
    assert downside.value == expected
    assert drawdown.value == Decimal(".2")
    assert realized.value == spread.value and realized.value is not None
    assert len(drawdown.evidence) == 21 and len(spread.evidence) == 42
    assert len(result.sources) == 42
    assert drawdown.known_at == (CUTOFF if historical else None)
    assert drawdown.pit_status is (
        PitStatus.PIT_ELIGIBLE if historical else PitStatus.PIT_UNKNOWN
    )


def test_unregistered_series_cannot_be_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _ = market_fixtures._pair(monkeypatch, historical=True)
    result = calculate_risk_metrics(*_fixture(), prices=(target.bundle,))
    assert (
        _row(result, RiskMetricId.MAX_DRAWDOWN).reason
        is RiskReason.UNREGISTERED_EVIDENCE
    )
    assert not result.sources


@pytest.mark.parametrize(
    "count, defect, reason",
    [
        (6, "", IndicatorStatus.INSUFFICIENT_HISTORY),
        (21, "unknown", IndicatorStatus.PIT_INELIGIBLE),
        (21, "future", IndicatorStatus.PIT_INELIGIBLE),
        (21, "revision", IndicatorStatus.INVALID_EVIDENCE),
    ],
)
def test_unusable_price_windows(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    defect: str,
    reason: IndicatorStatus,
) -> None:
    if defect == "future":
        monkeypatch.setattr(market_fixtures, "_availability", _future)
    target, _ = market_fixtures._pair(
        monkeypatch, historical=True, count=count, defect=defect
    )
    state, policy, proposal, inputs = _fixture()
    state = _register_prices(state, target)
    result = calculate_risk_metrics(
        state, policy, proposal, inputs, prices=(target.bundle,)
    )
    assert _row(result, RiskMetricId.REALIZED_VOLATILITY).reason is reason
    assert not result.sources


def _future(ticker: str, historical: bool, defect: str) -> datetime:
    return CUTOFF + timedelta(seconds=1)


def test_competing_revision_is_not_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _ = market_fixtures._pair(monkeypatch, historical=True)
    state, policy, proposal, inputs = _fixture()
    state = _register_prices(state, target)
    first, *others = target.bundle.observations
    source = replace(first.provenance, revision_id="competing-revision")
    bundle = replace(
        target.bundle,
        observations=(replace(first, provenance=source), *others),
    )
    result = calculate_risk_metrics(
        state, policy, proposal, inputs, prices=(bundle,)
    )
    assert (
        _row(result, RiskMetricId.REALIZED_VOLATILITY).reason
        is IndicatorStatus.REVISION_CONFLICT
    )
    assert not result.sources


def test_invalid_currency_does_not_produce_portfolio_metrics() -> None:
    state, policy, proposal, inputs = _fixture()
    assert inputs.market is not None
    inputs = replace(inputs, market=replace(inputs.market, currency="EUR"))
    result = calculate_risk_metrics(
        state,
        policy,
        proposal,
        inputs,
        certification=_cert(state, policy, inputs),
    )
    assert result.assessment.status is RiskStatus.ERROR
    assert not result.weights


def test_missing_portfolio_and_liquidity_abstains() -> None:
    state, policy, proposal, inputs = _fixture()
    inputs = replace(inputs, portfolio=None, market=None)
    result = calculate_risk_metrics(
        state,
        policy,
        proposal,
        inputs,
        certification=_cert(state, policy, inputs),
    )
    assert result.assessment.status is RiskStatus.ABSTAIN
    assert _row(result, RiskMetricId.LIQUIDITY_COVERAGE).value is None
