"""Certified synthetic E1 decisions and evaluator-only outcomes."""

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
import socket

import pytest

from stock_radar.agents.critic.interpretation import CriticInterpretation
from stock_radar.agents.critic.review import (
    CriticReviewResult,
    ReviewAvailability,
    ReviewOutcome,
)
from stock_radar.agents.critic.revision import (
    CriticRevisionRequest,
    RevisionAudit,
    RevisionResult,
    RevisionStatus,
)
from stock_radar.agents.critic.validation import ValidatedCriticReview
from stock_radar.agents.decision.interpretation import DecisionInterpretation
from stock_radar.agents.decision.validation import (
    DecisionValidationStatus,
    ValidatedDecisionFinding,
    seal_finding,
)
from stock_radar.agents.fundamental.calculations import calculate_metric
from stock_radar.agents.fundamental.metrics import (
    DerivedFinancialMetric,
    MetricId,
    MetricInput,
)
from stock_radar.agents.harness.orchestration import RunExecution
from test_fundamental_calculations import _historical_eps, bundle, request

from stock_radar.agents.evaluation.baseline import (
    BaselineDecision,
    BaselineInputs,
    run_baseline,
)
from stock_radar.agents.evaluation.contracts import (
    VERSION,
    ArmProtocol,
    BaselineRule,
    CertifiedOutcome,
    DecisionIssue,
    EvaluationCase,
    EvidenceOrigin,
    ExperimentManifest,
    FillPolicy,
    OutcomeBook,
    OutcomeQuote,
    OutcomeStatus,
    OutcomeWindow,
    TradingSession,
)
from stock_radar.agents.evaluation.scoring import (
    EvaluationResult,
    ExperimentSummary,
    evaluate_case,
    evaluate_experiment,
    freeze_revision,
    summarize,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    Role,
)
from stock_radar.agents.harness.evidence import Action, EvidenceRef, PitStatus
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import ReadTarget
from stock_radar.agents.harness.state import (
    EventKind,
    Phase,
    RunState,
    StepEvent,
    StopReason,
    advance,
    plan_run,
)
from stock_radar.agents.risk.contracts import (
    RiskInputs,
    RiskPolicy,
    RiskRule,
    RiskStatus,
)
from stock_radar.agents.technical.indicators import (
    IndicatorId,
    TechnicalFeatureSet,
    calculate_features,
)
from stock_radar.agents.tools.contracts import ToolId, fingerprint
from test_decision_synthesis import _offline
from test_risk_evaluation import _fixture, _tight_exposure_policy
from test_sector_context_analysis import _pair
from test_tool_gateway import AAPL, CUTOFF, DAY


def _session(day: int) -> TradingSession:
    opens = datetime(2026, 12, day, 14, 30, tzinfo=timezone.utc)
    return TradingSession(
        opens.date(), opens, opens + timedelta(hours=6, minutes=30)
    )


_SCHEDULE = (_session(10), _session(14))
_CALENDAR = fingerprint(tuple(asdict(row) for row in _SCHEDULE))


def _arms() -> tuple[ArmProtocol, ...]:
    state, _, _, _ = _fixture()
    roles = (Role.BASELINE, Role.GENERALIST, Role.DECISION, Role.CRITIC)
    return tuple(
        ArmProtocol(
            arm,
            replace(
                state.policy, allowed_roles=(role,), max_critic_revisions=0
            ),
            VERSION if arm is Experiment.E1 else "future-version",
            "none" if arm is Experiment.E1 else "fixture:local",
            "none" if arm is Experiment.E1 else "future-prompt",
        )
        for arm, role in zip(Experiment, roles, strict=True)
    )


def _fixture_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ExperimentManifest, BaselineInputs]:
    _bind_synthetic_identity(monkeypatch)
    state, risk, _, snapshots = _fixture()
    target, _ = _pair(monkeypatch, historical=True)
    features = calculate_features((target.bundle,), (IndicatorId.RETURN5,))
    assert state.target is not None
    inputs = BaselineInputs(features, None, snapshots)
    case = EvaluationCase(
        "one",
        CUTOFF,
        DAY,
        state.target,
        (*state.references, *(row.reference for row in features.sources)),
        inputs.digest,
        _CALENDAR,
    )
    return _experiment(case, risk), inputs


def _bind_synthetic_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    ticker, security_id, issuer_cik = "AAPL", AAPL, "0000320193"
    binding_id = "evidence-v2." + sha256(ticker.encode()).hexdigest()
    target_date = DAY
    monkeypatch.setattr(
        gateway,
        "verified_target",
        lambda database, target: ReadTarget(
            issuer_cik, security_id, ticker, "XNAS", target_date, binding_id
        ),
    )


def _experiment(case: EvaluationCase, risk: RiskPolicy) -> ExperimentManifest:
    return ExperimentManifest(
        "data",
        case.target.dataset_digest,
        "a" * 64,
        "schema",
        "code",
        EvidenceOrigin.CERTIFIED_SYNTHETIC,
        risk,
        BaselineRule(Decimal("-.01"), Decimal(".01")),
        FillPolicy("USD", 10, Decimal(2000), 2, Decimal(".01"), Decimal(1)),
        _arms(),
        (case,),
    )


def _outcome(
    manifest: ExperimentManifest, case_id: str, close: str = "120"
) -> CertifiedOutcome:
    case = manifest.opportunity(case_id)
    ref = case.references[0]
    quotes = tuple(_quote(session, ref, close) for session in _SCHEDULE)
    assert case.target.security_id is not None
    window = OutcomeWindow(
        case_id,
        case.target.security_id,
        "USD",
        manifest.origin,
        "unadjusted",
        _SCHEDULE,
        quotes,
    )
    return CertifiedOutcome(window, window.digest)


def _quote(
    session: TradingSession, ref: EvidenceRef, close: str
) -> OutcomeQuote:
    return OutcomeQuote(
        session.session,
        Decimal(100),
        Decimal(close),
        replace(
            ref,
            evidence_id=f"outcome-{session.session}",
            record_locator=f"outcome:{session.session}",
            revision_id="outcome-v1",
            known_at=session.closes_at,
        ),
    )


def test_shared_protocol_uses_same_opportunity_and_distinct_reproducible_run_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, _ = _fixture_inputs(monkeypatch)
    runs = tuple(manifest.run_manifest("one", arm) for arm in Experiment)
    assert len({run.request.run_id for run in runs}) == 4
    assert (
        len({(run.dataset_digest, run.strategy_digest) for run in runs}) == 1
    )
    assert (
        len({(run.request.security_id, run.request.as_of) for run in runs})
        == 1
    )
    assert runs[0] == manifest.run_manifest("one", Experiment.E1)
    assert (
        manifest.digest
        == replace(manifest, arms=tuple(reversed(manifest.arms))).digest
    )


def test_golden_buy_next_open_fee_slippage_and_frozen_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    manifest, inputs = _fixture_inputs(monkeypatch)
    baseline = run_baseline(manifest, "one", inputs)
    _assert_buy_gate(baseline)
    result = evaluate_case(
        manifest, baseline.decision, _outcome(manifest, "one")
    )
    _assert_golden(result)
    assert (
        baseline.to_json() == run_baseline(manifest, "one", inputs).to_json()
    )
    opposite = evaluate_case(
        manifest, baseline.decision, _outcome(manifest, "one", "80")
    )
    assert (
        opposite.decision == result.decision and not opposite.directional_hit
    )


def _assert_buy_gate(baseline: BaselineDecision) -> None:
    gate = baseline.decision.gate
    assert (
        gate is not None
        and gate.status is Phase.PASS
        and gate.proposal is not None
    )
    assert (
        gate.proposal.action is Action.BUY
        and gate.trace[-1].kind is EventKind.GATE_PASS
    )


def _assert_golden(result: EvaluationResult) -> None:
    assert result.label == "SIMULATED" and result.directional_hit
    assert result.trade is not None
    trade = result.trade
    assert trade.entry.session == date(
        2026, 12, 10
    ) and trade.exit.session == date(2026, 12, 14)
    assert (trade.buy_price, trade.sell_price) == (
        Decimal(101),
        Decimal("118.8"),
    )
    assert trade.friction == Decimal(24)
    assert trade.net_return == Decimal(".088")


@pytest.mark.parametrize(
    "defect",
    ["entry", "exit", "currency", "same-close", "certificate", "early-quote"],
)
def test_outcomes_never_shift_or_fill_missing_prices(
    monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    baseline = run_baseline(manifest, "one", inputs)
    outcome = _changed_outcome(_outcome(manifest, "one"), defect)
    result = evaluate_case(manifest, baseline.decision, outcome)
    expected = {
        "entry": OutcomeStatus.MISSING_ENTRY,
        "exit": OutcomeStatus.MISSING_EXIT,
    }
    assert result.status is expected.get(defect, OutcomeStatus.INVALID_OUTCOME)
    assert result.trade is None and result.directional_hit is None


def _changed_outcome(
    outcome: CertifiedOutcome, defect: str
) -> CertifiedOutcome:
    window = outcome.window
    first, last = window.quotes
    if defect == "entry":
        window = replace(window, quotes=(last,))
    elif defect == "exit":
        window = replace(window, quotes=(first,))
    elif defect == "currency":
        window = replace(window, currency="EUR")
    elif defect == "same-close":
        window = replace(window, schedule=(_session(9), window.schedule[-1]))
    elif defect == "early-quote":
        first = replace(
            first, reference=replace(first.reference, known_at=CUTOFF)
        )
        window = replace(window, quotes=(first, last))
    return CertifiedOutcome(
        window, "0" * 64 if defect == "certificate" else window.digest
    )


@pytest.mark.parametrize(
    "risk", [RiskStatus.VETO, RiskStatus.ABSTAIN, RiskStatus.ERROR]
)
def test_risk_authority_and_zero_trade_summary(
    monkeypatch: pytest.MonkeyPatch, risk: RiskStatus
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    manifest, inputs = _risk_variant(manifest, inputs, risk)
    result = run_baseline(manifest, "one", inputs)
    assert (
        result.decision.risk is not None
        and result.decision.risk.status is risk
    )
    score = evaluate_case(manifest, result.decision, _outcome(manifest, "one"))
    summary = summarize(manifest, Experiment.E1, (score,))
    assert score.status is OutcomeStatus.NO_DECISION and score.trade is None
    assert summary.counts.covered == 0 and summary.trade_count == 0
    assert summary.cumulative_return == summary.maximum_drawdown == 0
    assert summary.directional_accuracy is None and summary.volatility is None
    assert summary.counts.failures == int(risk is RiskStatus.ERROR)
    assert (
        summary.counts.violations > 0
        if risk is RiskStatus.VETO
        else summary.counts.violations == 0
    )


def _risk_variant(
    manifest: ExperimentManifest, inputs: BaselineInputs, risk: RiskStatus
) -> tuple[ExperimentManifest, BaselineInputs]:
    if risk is RiskStatus.VETO:
        return (
            replace(
                manifest,
                risk_policy=_tight_exposure_policy(manifest.risk_policy),
            ),
            inputs,
        )
    snapshot = _risk_snapshot(inputs.risk, risk)
    inputs = replace(inputs, risk=snapshot)
    (case,) = manifest.cases
    return (
        replace(manifest, cases=(replace(case, inputs_digest=inputs.digest),)),
        inputs,
    )


def _risk_snapshot(snapshot: RiskInputs, risk: RiskStatus) -> RiskInputs:
    if risk is RiskStatus.ABSTAIN:
        snapshot = replace(snapshot, market=None)
    else:
        assert snapshot.market is not None
        snapshot = replace(
            snapshot, market=replace(snapshot.market, currency="EUR")
        )
    return snapshot


@pytest.mark.parametrize("future", [False, True])
def test_unverified_decision_references_remain_ineligible(
    monkeypatch: pytest.MonkeyPatch, future: bool
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    (first,) = manifest.cases
    ref, *rest = first.references
    changed = replace(
        ref,
        known_at=CUTOFF + timedelta(seconds=1) if future else None,
        pit_status=PitStatus.PIT_ELIGIBLE if future else PitStatus.PIT_UNKNOWN,
    )
    manifest = replace(
        manifest, cases=(replace(first, references=(changed, *rest)),)
    )
    result = run_baseline(manifest, "one", inputs)
    assert result.decision.issue is DecisionIssue.INVALID_EVIDENCE
    assert (
        result.decision.gate is not None
        and result.decision.gate.proposal is None
    )


def _another_case(
    manifest: ExperimentManifest, inputs: BaselineInputs
) -> tuple[ExperimentManifest, BaselineInputs]:
    (first,) = manifest.cases
    assert inputs.technical is not None
    later = first.as_of + timedelta(minutes=1)
    features = replace(
        inputs.technical,
        scope=replace(inputs.technical.scope, cutoff=later),
        digest="",
    )
    inputs = replace(
        inputs,
        technical=replace(features, digest=fingerprint(asdict(features))),
    )
    second = replace(
        first, case_id="two", as_of=later, inputs_digest=inputs.digest
    )
    policy = _later_clock_policy(manifest.risk_policy)
    return replace(manifest, cases=(second, first), risk_policy=policy), inputs


def _later_clock_policy(policy: RiskPolicy) -> RiskPolicy:
    constraints = tuple(
        (
            replace(rule, limit=Decimal(120))
            if rule.rule is RiskRule.MAX_AGE
            else rule
        )
        for rule in policy.constraints
    )
    return replace(policy, constraints=constraints)


def test_common_denominators_and_return_index_golden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    manifest, later = _another_case(manifest, inputs)
    first = evaluate_case(
        manifest,
        run_baseline(manifest, "one", inputs).decision,
        _outcome(manifest, "one"),
    )
    second = evaluate_case(
        manifest,
        run_baseline(manifest, "two", later).decision,
        _outcome(manifest, "two", "80"),
    )
    summary = summarize(manifest, Experiment.E1, (second, first))
    _assert_summary(summary)
    assert (
        summary.to_json()
        == summarize(manifest, Experiment.E1, (first, second)).to_json()
    )


def _assert_summary(summary: ExperimentSummary) -> None:
    assert summary.label == "SIMULATED" and summary.case_count == 2
    assert summary.coverage_rate == 1 and summary.abstention_rate == 0
    assert (
        summary.counts.directional == 2
        and summary.directional_accuracy == Decimal(".5")
    )
    assert summary.cumulative_return == Decimal("-.03168")
    assert summary.maximum_drawdown == Decimal(".11")
    with localcontext() as context:
        context.prec = 50
        assert summary.volatility == Decimal(".019602").sqrt()


def test_fill_funding_and_threshold_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    manifest = replace(
        manifest, fills=replace(manifest.fills, capital=Decimal(500))
    )
    buy = run_baseline(manifest, "one", inputs)
    assert (
        evaluate_case(manifest, buy.decision, _outcome(manifest, "one")).status
        is OutcomeStatus.CAPITAL_LIMIT
    )
    manifest = replace(
        manifest, baseline=BaselineRule(Decimal(-1), Decimal(1))
    )
    _assert_hold(manifest, inputs)
    with pytest.raises(ContractError):
        replace(manifest.fills, capital=Decimal(0))


def _assert_hold(manifest: ExperimentManifest, inputs: BaselineInputs) -> None:
    hold = run_baseline(manifest, "one", inputs)
    assert (
        hold.decision.gate is not None
        and hold.decision.gate.proposal is not None
    )
    assert hold.decision.gate.proposal.action is Action.HOLD
    assert (
        evaluate_case(
            manifest, hold.decision, _outcome(manifest, "one", "100")
        ).trade
        is None
    )


def test_outcome_book_binds_scored_experiment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    frozen = run_baseline(manifest, "one", inputs).decision
    book = OutcomeBook(manifest.digest, (_outcome(manifest, "one"),))
    scored = evaluate_experiment(manifest, Experiment.E1, (frozen,), book)
    assert scored.outcome_book_digest == book.digest
    assert scored.results[0].outcome_refs
    assert scored.summary.trade_count == 1
    assert (
        scored.to_json()
        == evaluate_experiment(
            manifest, Experiment.E1, (frozen,), book
        ).to_json()
    )


def test_optional_eps_filter_requires_eligible_2b_metric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    manifest = replace(
        manifest,
        baseline=replace(manifest.baseline, minimum_eps_yoy_pct=Decimal(70)),
    )
    missing = run_baseline(manifest, "one", inputs)
    assert missing.decision.issue is DecisionIssue.INSUFFICIENT_EVIDENCE
    manifest, inputs = _approve_eps(manifest, inputs)
    decision = run_baseline(manifest, "one", inputs)
    assert decision.eps_growth_pct == Decimal("62.5")
    assert (
        decision.decision.gate is not None
        and decision.decision.gate.proposal is not None
    )
    assert decision.decision.gate.proposal.action is Action.HOLD


def _approve_eps(
    manifest: ExperimentManifest, inputs: BaselineInputs
) -> tuple[ExperimentManifest, BaselineInputs]:
    old, new, _ = _historical_eps()
    metric = calculate_metric(
        bundle(old, new, historical=True),
        request(MetricId.DILUTED_EPS_YOY, new, old),
    )
    (case,) = manifest.cases
    metric = _synthetic_eps(metric, manifest, case)
    inputs = replace(inputs, financial=metric)
    case = replace(
        case,
        references=(
            *case.references,
            *(row.reference for row in metric.inputs),
        ),
        inputs_digest=inputs.digest,
    )
    return replace(manifest, cases=(case,)), inputs


def _synthetic_eps(
    metric: DerivedFinancialMetric,
    manifest: ExperimentManifest,
    case: EvaluationCase,
) -> DerivedFinancialMetric:
    refs = tuple(
        _synthetic_eps_input(row, manifest, case) for row in metric.inputs
    )
    candidate = replace(
        metric,
        inputs=refs,
        issuer_cik=case.target.issuer_cik,
        known_at=case.as_of,
        scope=replace(
            metric.scope,
            dataset_manifest_id=manifest.dataset_manifest_id,
            dataset_digest=manifest.dataset_digest,
            cutoff=case.as_of,
        ),
        digest="",
    )
    return replace(candidate, digest=fingerprint(asdict(candidate)))


def _synthetic_eps_input(
    row: MetricInput, manifest: ExperimentManifest, case: EvaluationCase
) -> MetricInput:
    ref = replace(
        row.reference,
        dataset_manifest_id=manifest.dataset_manifest_id,
        dataset_digest=manifest.dataset_digest,
        issuer_cik=case.target.issuer_cik,
        security_id=case.target.security_id,
        known_at=case.as_of,
        record_locator=f"fixture-eps:{row.reference.evidence_id}",
    )
    source = replace(
        row.provenance, source_locator=ref.record_locator, known_at=case.as_of
    )
    return replace(row, reference=ref, provenance=source)


def test_e4_adapter_selects_immutable_final_without_running_an_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, _ = _fixture_inputs(monkeypatch)
    record = _synthetic_revision(manifest)
    decision = freeze_revision(manifest, "one", record)
    assert decision.arm is Experiment.E4 and record.final is not None
    assert decision.gate is record.final.execution.result
    assert decision.selection_status == "retained"
    assert decision.selection_digest == fingerprint(asdict(record.audit))
    assert (
        evaluate_case(manifest, decision, None).status
        is OutcomeStatus.NO_DECISION
    )
    with pytest.raises(ContractError):
        freeze_revision(manifest, "one", replace(record, digest="b" * 64))


def _synthetic_revision(manifest: ExperimentManifest) -> RevisionResult:
    selected = _abstained_decision(manifest)
    prep = CriticReviewResult(
        ReviewAvailability.ABSTAIN, ReviewOutcome.ABSTAIN, (), None
    )
    review = ValidatedCriticReview(ReviewOutcome.ABSTAIN, prep.digest)
    critique = CriticInterpretation(prep, None, review)
    audit = _retained_audit(selected, review)
    result = RevisionResult(
        RevisionStatus.RETAINED,
        CriticRevisionRequest(selected, critique),
        audit,
    )
    return replace(result, digest=fingerprint(asdict(result)))


def _retained_audit(
    selected: DecisionInterpretation, review: ValidatedCriticReview
) -> RevisionAudit:
    return RevisionAudit(
        selected.finding.digest,
        review.digest,
        None,
        None,
        StopReason.EVIDENCE_UNAVAILABLE,
        StopReason.EVIDENCE_UNAVAILABLE,
        0,
    )


def _abstained_decision(
    manifest: ExperimentManifest,
) -> DecisionInterpretation:
    state = _non_actionable_gate(manifest)
    assert state.result is not None
    execution = RunExecution(
        state.result,
        0,
        0,
        0,
        0,
        (),
        None,
        fingerprint(state.result.to_json()),
        None,
        None,
        None,
    )
    finding = seal_finding(
        ValidatedDecisionFinding(DecisionValidationStatus.ABSTAIN, "")
    )
    return DecisionInterpretation(execution, None, finding)


def _non_actionable_gate(manifest: ExperimentManifest) -> RunState:
    profile = manifest.run_manifest("one", Experiment.E4)
    state = plan_run(
        profile.request, profile.policy, profile, clock=_fixed_clock
    )
    event = StepEvent(
        profile.request.run_id, "fixture.preflight", 1, EventKind.PREFLIGHT
    )
    state = advance(
        state, event, target=manifest.cases[0].target, clock=_fixed_clock
    )
    event = StepEvent(
        profile.request.run_id,
        "fixture.stop",
        2,
        EventKind.STOP,
        reason=StopReason.EVIDENCE_UNAVAILABLE,
    )
    state = advance(state, event, clock=_fixed_clock)
    assert state.result is not None
    return state


def _fixed_clock() -> int:
    return 0


def test_cost_assumptions_change_fills_without_changing_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    free = replace(
        manifest,
        fills=replace(
            manifest.fills, fee_per_side=Decimal(0), slippage=Decimal(0)
        ),
    )
    decision = run_baseline(free, "one", inputs)
    _assert_buy_gate(decision)
    result = evaluate_case(free, decision.decision, _outcome(free, "one"))
    assert result.trade is not None and result.trade.friction == 0
    assert result.trade.net_return == Decimal(".1")


def test_noncanonical_price_input_fails_even_in_a_resealed_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, inputs = _fixture_inputs(monkeypatch)
    assert inputs.technical is not None
    feature = _noncanonical(inputs.technical)
    inputs = replace(inputs, technical=feature)
    (case,) = manifest.cases
    modified = replace(
        manifest, cases=(replace(case, inputs_digest=inputs.digest),)
    )
    result = run_baseline(modified, "one", inputs)
    assert result.decision.issue is DecisionIssue.INVALID_EVIDENCE


def _noncanonical(features: TechnicalFeatureSet) -> TechnicalFeatureSet:
    key = features.indicators[0].evidence_ids[-1]
    sources = tuple(
        (
            replace(
                row,
                observation=replace(
                    row.observation, kind=ToolId.IDENTITY_PROVENANCE
                ),
            )
            if row.reference.evidence_id == key
            else row
        )
        for row in features.sources
    )
    result = replace(features, sources=sources, digest="")
    return replace(result, digest=fingerprint(asdict(result)))
