"""Deterministic E1 decisions using certified observations and the 1A gate."""

from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from decimal import Decimal

from stock_radar.agents.fundamental.metrics import (
    CALCULATOR_VERSION,
    DerivedFinancialMetric,
    MetricId,
    MetricInput,
    MetricStatus,
)
from stock_radar.agents.harness.bundles import BundleScope, MemoryEntry
from stock_radar.agents.decision.explanation import (
    DecisionExplanation,
    ExplanationEvidence,
    explain,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    ResearchRunRequest,
    Role,
)
from stock_radar.agents.harness.evidence import (
    Action,
    PORTFOLIO_VERSION,
    REDUCTIONS,
    PositionOrder,
    AgentFinding,
    DecisionProposal,
    EvidenceRef,
    FindingStatus,
    PitStatus,
)
from stock_radar.agents.harness.state import (
    EventKind,
    RunState,
    StepEvent,
    StopReason,
    advance,
    plan_run,
)
from stock_radar.agents.risk.contracts import (
    RiskAssessment,
    RiskCertification,
    RiskInputs,
    RiskProposal,
    RiskStatus,
)
from stock_radar.agents.risk.evaluation import evaluate_risk
from stock_radar.agents.technical.feature_inputs import IndicatorStatus
from stock_radar.agents.technical.indicators import (
    VERSION as TECHNICAL_VERSION,
    IndicatorId,
    TechnicalFeatureSet,
)
from stock_radar.agents.tools.contracts import (
    Provenance,
    ToolId,
    canonical_json,
    fingerprint,
)

from .contracts import (
    VERSION,
    DecisionIssue,
    EvaluationCase,
    ExperimentManifest,
    FrozenDecision,
    finite_decimal,
)


@dataclass(frozen=True, slots=True)
class BaselineInputs:
    technical: TechnicalFeatureSet | None
    financial: DerivedFinancialMetric | None
    risk: RiskInputs
    position_action: Action | None = None
    position_quantity: Decimal | None = None

    @property
    def digest(self) -> str:
        normalized = replace(
            self, risk=replace(self.risk, run_id="opportunity")
        )
        return fingerprint(asdict(normalized))


@dataclass(frozen=True, slots=True)
class BaselineDecision:
    decision: FrozenDecision
    inputs_digest: str
    return5: Decimal | None = None
    eps_growth_pct: Decimal | None = None

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class _Signal:
    action: Action
    technical: Decimal
    financial: Decimal | None
    refs: tuple[EvidenceRef, ...]
    position_order: PositionOrder | None = None


def _replay_clock() -> int:
    return 0


def run_baseline(
    manifest: ExperimentManifest, case_id: str, inputs: BaselineInputs
) -> BaselineDecision:
    """Run E1 without accepting or reading any evaluator-only data."""
    case = manifest.opportunity(case_id)
    state = _preflight(manifest, case)
    if state.result is not None or inputs.digest != case.inputs_digest:
        return _failure(
            manifest, case, state, inputs, DecisionIssue.INVALID_EVIDENCE
        )
    risk = assess_case_risk(state, manifest, inputs)
    if risk.status is not RiskStatus.PASS:
        return _failure(
            manifest,
            case,
            state,
            inputs,
            risk_decision_issue(risk.status),
            risk,
        )
    return _decide(manifest, case, state, inputs, risk)


def _decide(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    state: RunState,
    inputs: BaselineInputs,
    risk: RiskAssessment,
) -> BaselineDecision:
    try:
        signal = _signal(case, manifest, inputs)
    except ContractError:
        return _failure(
            manifest, case, state, inputs, DecisionIssue.INVALID_EVIDENCE, risk
        )
    if signal is None:
        return _failure(
            manifest,
            case,
            state,
            inputs,
            DecisionIssue.INSUFFICIENT_EVIDENCE,
            risk,
        )
    if manifest.schema_version == PORTFOLIO_VERSION:
        signal = _portfolio_signal(signal, risk)
    return _gated_baseline(
        manifest, _gate(state, signal, inputs.risk), case, inputs, risk, signal
    )


def _portfolio_signal(signal: _Signal, risk: RiskAssessment) -> _Signal:
    order = risk.position_order
    if order is not None and (
        order.action is signal.action
        or (signal.action is Action.AVOID and order.action in REDUCTIONS)
    ):
        return replace(signal, action=order.action, position_order=order)
    return (
        signal
        if signal.action is Action.AVOID
        else replace(signal, action=Action.ABSTAIN)
    )


def _gated_baseline(
    manifest: ExperimentManifest,
    state: RunState,
    case: EvaluationCase,
    inputs: BaselineInputs,
    risk: RiskAssessment,
    signal: _Signal,
) -> BaselineDecision:
    issue = (
        None
        if state.result and state.result.proposal
        else DecisionIssue.EXECUTION_FAILURE
    )
    decision = FrozenDecision(
        manifest.digest, case.case_id, Experiment.E1, state.result, risk, issue
    )
    explanation = _baseline_explanation(manifest, decision, signal, inputs)
    return BaselineDecision(
        replace(decision, explanation=explanation),
        inputs.digest,
        signal.technical,
        signal.financial,
    )


def _baseline_explanation(
    manifest: ExperimentManifest,
    decision: FrozenDecision,
    signal: _Signal,
    inputs: BaselineInputs,
) -> DecisionExplanation:
    rule = manifest.baseline
    technical = f"Five-session return {signal.technical} (fraction), avoid below {rule.avoid_below}, buy above {rule.buy_above}."
    technical_row = ExplanationEvidence(
        Role.TECHNICAL,
        technical,
        _ids(_baseline_price_refs(manifest, decision, inputs)),
        "support",
    )
    financial = _explain_eps(manifest, decision, signal, inputs)
    rows = (technical_row, financial) if financial else (technical_row,)
    missing: tuple[str, ...] = ("sector_macro_unavailable",)
    if financial is None:
        missing += ("fundamental_metric_not_configured",)
    return explain(decision.gate, decision.risk, rows, missing, "baseline")


def _explain_eps(
    manifest: ExperimentManifest,
    decision: FrozenDecision,
    signal: _Signal,
    inputs: BaselineInputs,
) -> ExplanationEvidence | None:
    if signal.financial is None:
        return None
    minimum = manifest.baseline.minimum_eps_yoy_pct
    text = f"Diluted EPS YoY growth {signal.financial}%, required minimum {minimum}%."
    refs = certified_eps_growth(
        manifest.opportunity(decision.case_id), manifest, inputs.financial
    )
    assert refs is not None
    stance = (
        "dissent"
        if minimum is not None and signal.financial < minimum
        else "support"
    )
    return ExplanationEvidence(Role.FUNDAMENTAL, text, _ids(refs[1]), stance)


def _baseline_price_refs(
    manifest: ExperimentManifest,
    decision: FrozenDecision,
    inputs: BaselineInputs,
) -> tuple[EvidenceRef, ...]:
    certification = certified_return5(
        manifest.opportunity(decision.case_id), manifest, inputs.technical
    )
    assert certification is not None
    return certification[1]


def _preflight(manifest: ExperimentManifest, case: EvaluationCase) -> RunState:
    run = manifest.run_manifest(case.case_id, Experiment.E1)
    if (run.calculator_version, run.model_id, run.prompt_id) != (
        VERSION,
        "none",
        "none",
    ) or Role.BASELINE not in run.policy.allowed_roles:
        raise ContractError("deterministic E1 execution profile required")
    state = plan_run(run.request, run.policy, run, clock=_replay_clock)
    state = advance(
        state,
        _event(state, EventKind.PREFLIGHT),
        target=case.target,
        clock=_replay_clock,
    )
    if state.result is not None or not case.references:
        return state
    event = _event(state, EventKind.REGISTER_EVIDENCE, _ids(case.references))
    return advance(
        state, event, references=case.references, clock=_replay_clock
    )


def _event(
    state: RunState,
    kind: EventKind,
    ids: tuple[str, ...] = (),
    reason: StopReason | None = None,
) -> StepEvent:
    return StepEvent(
        state.request.run_id,
        f"baseline.{state.next_sequence}",
        state.next_sequence,
        kind,
        reference_ids=ids,
        reason=reason,
    )


def assess_case_risk(
    state: RunState, manifest: ExperimentManifest, inputs: BaselineInputs
) -> RiskAssessment:
    run_id = state.request.run_id
    snapshot = replace(inputs.risk, run_id=run_id)
    policy = manifest.risk_policy
    proposal = _risk_proposal(manifest, inputs, run_id)
    certificate = RiskCertification(
        run_id,
        fingerprint(asdict(state.manifest)),
        fingerprint(asdict(policy)),
        fingerprint(asdict(snapshot)),
    )
    return evaluate_risk(
        state, policy, proposal, snapshot, certification=certificate
    )


def _risk_proposal(
    manifest: ExperimentManifest, inputs: BaselineInputs, run_id: str
) -> RiskProposal:
    policy = manifest.risk_policy
    return RiskProposal(
        run_id,
        policy.portfolio_id,
        inputs.risk.security_id,
        (
            inputs.position_quantity
            if manifest.schema_version == PORTFOLIO_VERSION
            and inputs.position_quantity is not None
            else Decimal(manifest.fills.shares)
        ),
        (
            inputs.position_action
            if manifest.schema_version == PORTFOLIO_VERSION
            else None
        ),
    )


def risk_decision_issue(status: RiskStatus) -> DecisionIssue:
    return {
        RiskStatus.VETO: DecisionIssue.RISK_VETO,
        RiskStatus.ABSTAIN: DecisionIssue.RISK_UNAVAILABLE,
        RiskStatus.ERROR: DecisionIssue.RISK_ERROR,
    }[status]


def _failure(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    state: RunState,
    inputs: BaselineInputs,
    issue: DecisionIssue,
    risk: RiskAssessment | None = None,
) -> BaselineDecision:
    if state.result is None:
        reason = {
            DecisionIssue.INVALID_EVIDENCE: StopReason.INVALID_EVIDENCE,
            DecisionIssue.RISK_VETO: StopReason.GATE_VETO,
            DecisionIssue.RISK_ERROR: StopReason.INVALID_INPUT,
        }.get(issue, StopReason.EVIDENCE_UNAVAILABLE)
        state = advance(
            state,
            _event(state, EventKind.STOP, reason=reason),
            clock=_replay_clock,
        )
    frozen = FrozenDecision(
        manifest.digest, case.case_id, Experiment.E1, state.result, risk, issue
    )
    explanation = explain(frozen.gate, risk, (), (issue.value,), "abstain")
    return BaselineDecision(
        replace(frozen, explanation=explanation), inputs.digest
    )


def _signal(
    case: EvaluationCase, manifest: ExperimentManifest, inputs: BaselineInputs
) -> _Signal | None:
    technical = certified_return5(case, manifest, inputs.technical)
    if technical is None:
        return None
    value, refs = technical
    rule = manifest.baseline
    action = Action.HOLD
    if value > rule.buy_above:
        action = Action.BUY
    elif value < rule.avoid_below:
        action = Action.AVOID
    minimum = rule.minimum_eps_yoy_pct
    if minimum is None:
        return _Signal(action, value, None, refs)
    financial = certified_eps_growth(case, manifest, inputs.financial)
    if financial is None:
        return None
    amount, financial_refs = financial
    if action is Action.BUY and amount < minimum:
        action = Action.HOLD
    return _Signal(action, value, amount, (*refs, *financial_refs))


_MEASURE = tuple[Decimal, tuple[EvidenceRef, ...]]


def certified_return5(
    case: EvaluationCase,
    manifest: ExperimentManifest,
    features: TechnicalFeatureSet | None,
) -> _MEASURE | None:
    if features is None:
        return None
    _check_feature_set(case, manifest, features)
    rows = tuple(
        row
        for row in features.indicators
        if row.indicator is IndicatorId.RETURN5
    )
    if len(rows) != 1 or rows[0].status is not IndicatorStatus.AVAILABLE:
        return None
    row = rows[0]
    refs = _technical_refs(case, features, row.evidence_ids)
    if (
        row.version != TECHNICAL_VERSION
        or row.unit != "fraction"
        or row.last_session != case.signal_session
    ):
        raise ContractError("incompatible five-session return")
    return _measure(case, row.value, row.pit_status, row.known_at, refs)


def _check_feature_set(
    case: EvaluationCase,
    manifest: ExperimentManifest,
    features: TechnicalFeatureSet,
) -> None:
    if (
        features.security_id != case.target.security_id
        or features.version != TECHNICAL_VERSION
        or features.adjustment != "unadjusted"
        or features.digest != fingerprint(asdict(replace(features, digest="")))
    ):
        raise ContractError("invalid certified technical snapshot")
    _check_scope(case, manifest, features.scope)


def _technical_refs(
    case: EvaluationCase, features: TechnicalFeatureSet, keys: tuple[str, ...]
) -> tuple[EvidenceRef, ...]:
    entries = {
        entry.reference.evidence_id: entry for entry in features.sources
    }
    if (
        len(keys) != 6
        or len(set(keys)) != 6
        or not set(keys) <= entries.keys()
    ):
        raise ContractError("exact five-session lineage required")
    return tuple(_price_ref(case, entries[key]) for key in keys)


def _price_ref(case: EvaluationCase, entry: MemoryEntry) -> EvidenceRef:
    session = dict(entry.observation.fields).get("session")
    ref, source = entry.reference, entry.provenance
    if (
        entry.observation.kind is not ToolId.CANONICAL_PRICES
        or type(session) is not date
        or session > case.signal_session
        or not _matching_source(ref, source)
    ):
        raise ContractError("unsupported technical evidence")
    return ref


def certified_eps_growth(
    case: EvaluationCase,
    manifest: ExperimentManifest,
    metric: DerivedFinancialMetric | None,
) -> _MEASURE | None:
    if metric is None or metric.status is not MetricStatus.CALCULATED:
        return None
    if (
        metric.request.metric != MetricId.DILUTED_EPS_YOY
        or metric.unit != "%"
        or metric.issuer_cik != case.target.issuer_cik
        or metric.calculator_version != CALCULATOR_VERSION
        or metric.digest != fingerprint(asdict(replace(metric, digest="")))
    ):
        raise ContractError("certified comparable EPS growth required")
    _check_scope(case, manifest, metric.scope)
    return _measure(
        case,
        metric.amount,
        metric.pit_status,
        metric.known_at,
        tuple(_metric_reference(case, row) for row in metric.inputs),
    )


def _metric_reference(case: EvaluationCase, row: MetricInput) -> EvidenceRef:
    ref, source = row.reference, row.provenance
    if (
        row.period.end > case.signal_session
        or row.filing_date > case.as_of.date()
        or not _matching_source(ref, source)
    ):
        raise ContractError("incompatible financial source and period")
    return ref


def _matching_source(ref: EvidenceRef, source: Provenance) -> bool:
    return (
        ref.source_id,
        ref.record_locator,
        ref.revision_id,
        ref.raw_payload_id,
        ref.known_at,
        ref.pit_status.value,
    ) == (
        source.provider,
        source.source_locator,
        source.revision_id,
        source.raw_payload_id,
        source.known_at,
        source.pit_status.lower(),
    )


def _check_scope(
    case: EvaluationCase, manifest: ExperimentManifest, scope: BundleScope
) -> None:
    if scope.descriptive_only or (
        scope.dataset_manifest_id,
        scope.dataset_digest,
        scope.cutoff,
    ) != (
        manifest.dataset_manifest_id,
        manifest.dataset_digest,
        case.as_of,
    ):
        raise ContractError("decision evidence scope mismatch")


def _measure(
    case: EvaluationCase,
    value: Decimal | None,
    pit: PitStatus,
    known_at: datetime | None,
    refs: tuple[EvidenceRef, ...],
) -> _MEASURE:
    if value is None or pit is not PitStatus.PIT_ELIGIBLE or not refs:
        raise ContractError("verified calculated decision input required")
    finite_decimal(value)
    if not set(refs) <= set(case.references):
        raise ContractError("out-of-scope decision evidence")
    times = tuple(ref.known_at for ref in refs if ref.known_at is not None)
    if (
        len(times) != len(refs)
        or known_at != max(times)
        or max(times) > case.as_of
    ):
        raise ContractError("decision input is not visible at cutoff")
    return value, refs


def _ids(refs: tuple[EvidenceRef, ...]) -> tuple[str, ...]:
    return tuple(sorted({ref.evidence_id for ref in refs}))


def _gate(state: RunState, signal: _Signal, risk_data: RiskInputs) -> RunState:
    risk_refs = case_risk_references(risk_data)
    ids = _ids((*signal.refs, *risk_refs))
    dispatch = _baseline_event(state, EventKind.START, ids)
    state = advance(state, dispatch, clock=_replay_clock)
    if state.result is not None:
        return state
    return _complete_baseline(state, signal, ids, dispatch.event_id)


def case_risk_references(risk_data: RiskInputs) -> tuple[EvidenceRef, ...]:
    return tuple(
        row.stamp.reference
        for row in (risk_data.portfolio, risk_data.market, risk_data.sectors)
        if row is not None
    )


def _complete_baseline(
    state: RunState, signal: _Signal, ids: tuple[str, ...], dispatch_id: str
) -> RunState:
    finding = _baseline_finding(state, ids)
    completion = _baseline_event(state, EventKind.COMPLETE, ids, dispatch_id)
    state = advance(state, completion, finding=finding, clock=_replay_clock)
    proposal = DecisionProposal(
        signal.action,
        finding.rationale,
        ids,
        "Deterministic simulated research rule.",
        position_order=signal.position_order,
    )
    return advance(
        state,
        _event(state, EventKind.GATE_PASS, ids),
        proposal=proposal,
        clock=_replay_clock,
    )


def _baseline_finding(state: RunState, ids: tuple[str, ...]) -> AgentFinding:
    request = state.request
    assert isinstance(request, ResearchRunRequest)
    return AgentFinding(
        Role.BASELINE,
        FindingStatus.AVAILABLE,
        ids,
        (),
        "Versioned return band and approved optional EPS filter.",
        request.as_of,
    )


def _baseline_event(
    state: RunState,
    kind: EventKind,
    ids: tuple[str, ...],
    responds_to: str | None = None,
) -> StepEvent:
    return StepEvent(
        state.request.run_id,
        f"baseline.{state.next_sequence}",
        state.next_sequence,
        kind,
        "baseline.decision",
        Role.BASELINE,
        reference_ids=ids,
        responds_to=responds_to,
    )
