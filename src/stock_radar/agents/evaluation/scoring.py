"""Evaluator-only fills and statistics over frozen experiment decisions."""

from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal, localcontext

from stock_radar.agents.critic.revision import RevisionResult
from stock_radar.agents.decision.explanation import (
    DecisionExplanation,
    explain,
    proposed_quantity,
)
from stock_radar.agents.decision.interpretation import DecisionInterpretation
from stock_radar.agents.decision.synthesis import DecisionEvidenceBundle
from stock_radar.agents.decision.validation import (
    restore_decision_context,
    verify_published_proposal,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    Role,
)
from stock_radar.agents.harness.evidence import (
    Action,
    PORTFOLIO_VERSION,
    EvidenceRef,
    IdentityStatus,
    PitStatus,
)
from stock_radar.agents.harness.orchestration import source_reference
from stock_radar.agents.harness.state import (
    EventKind,
    Phase,
    RunResult,
    StopReason,
)
from stock_radar.agents.risk.contracts import (
    RiskAssessment,
    RiskRule,
    RiskStatus,
)
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from .contracts import (
    PRECISION,
    SIMULATED,
    CertifiedOutcome,
    DecisionIssue,
    EvaluationCase,
    ExperimentManifest,
    FillPolicy,
    FrozenDecision,
    OutcomeBook,
    OutcomeQuote,
    OutcomeStatus,
    OutcomeWindow,
    TradingSession,
)


@dataclass(frozen=True, slots=True)
class SimulatedTrade:
    entry: OutcomeQuote
    exit: OutcomeQuote
    buy_price: Decimal
    sell_price: Decimal
    shares: int
    friction: Decimal
    net_return: Decimal


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    decision: FrozenDecision
    status: OutcomeStatus
    directional_hit: bool | None = None
    trade: SimulatedTrade | None = None
    outcome_digest: str | None = None
    outcome_refs: tuple[EvidenceRef, ...] = ()
    label: str = SIMULATED
    digest: str = ""

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class EvaluationCounts:
    covered: int
    abstentions: int
    directional: int
    hits: int
    violations: int
    evidence: int
    failures: int
    incomplete: int


@dataclass(frozen=True, slots=True)
class ExperimentSummary:
    experiment_digest: str
    arm: Experiment
    case_count: int
    counts: EvaluationCounts
    trade_count: int
    coverage_rate: Decimal
    abstention_rate: Decimal
    directional_accuracy: Decimal | None
    cumulative_return: Decimal
    maximum_drawdown: Decimal
    volatility: Decimal | None
    result_digests: tuple[str, ...]
    label: str = SIMULATED
    digest: str = ""

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class ScoredExperiment:
    outcome_book_digest: str
    results: tuple[EvaluationResult, ...]
    summary: ExperimentSummary

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def evaluate_experiment(
    manifest: ExperimentManifest,
    arm: Experiment,
    decisions: tuple[FrozenDecision, ...],
    outcomes: OutcomeBook,
) -> ScoredExperiment:
    """Use the same evaluator-only outcome approval for any experiment arm."""
    if outcomes.experiment_digest != manifest.digest:
        raise ContractError("outcome approval is for a different experiment")
    approved = {row.window.case_id: row for row in outcomes.windows}
    if not approved.keys() <= {row.case_id for row in manifest.cases}:
        raise ContractError("unrecognized opportunity in outcome approval")
    results = tuple(
        evaluate_case(manifest, decision, approved.get(decision.case_id))
        for decision in decisions
    )
    return ScoredExperiment(
        outcomes.digest,
        _ordered_results(manifest, arm, results),
        summarize(manifest, arm, results),
    )


def evaluate_case(
    manifest: ExperimentManifest,
    decision: FrozenDecision,
    outcome: CertifiedOutcome | None,
) -> EvaluationResult:
    """Score a frozen Decision. Outcomes are first accessed at this boundary."""
    case = _research_case(manifest, decision)
    action = _gated_action(manifest, case, decision)
    if action is None:
        result = EvaluationResult(decision, OutcomeStatus.NO_DECISION)
    elif outcome is None:
        result = EvaluationResult(decision, OutcomeStatus.MISSING_ENTRY)
    else:
        try:
            quotes = _certified_quotes(manifest, case, outcome)
            result = _score(
                manifest.fills,
                decision,
                action,
                quotes,
                outcome.approved_digest,
            )
        except ContractError:
            result = EvaluationResult(decision, OutcomeStatus.INVALID_OUTCOME)
    return replace(result, digest=fingerprint(asdict(result)))


def _research_case(
    manifest: ExperimentManifest, decision: FrozenDecision
) -> EvaluationCase:
    if manifest.schema_version == PORTFOLIO_VERSION:
        raise ContractError("portfolio-v2 requires position-aware scoring")
    return _check_decision(manifest, decision)


def _check_decision(
    manifest: ExperimentManifest, decision: FrozenDecision
) -> EvaluationCase:
    if (
        decision.experiment_digest != manifest.digest
        or type(decision.arm) is not Experiment
    ):
        raise ContractError("frozen decision is from a different experiment")
    case = manifest.opportunity(decision.case_id)
    if decision.gate is not None and (
        decision.gate.manifest
        != manifest.run_manifest(case.case_id, decision.arm)
        or decision.gate.target != case.target
    ):
        raise ContractError(
            "frozen gate has incompatible run manifest or target"
        )
    _check_explanation_action(decision)
    return case


def _check_explanation_action(decision: FrozenDecision) -> None:
    explanation = decision.explanation
    if explanation is None:
        return
    run = decision.gate
    proposal = run.proposal if run else None
    expected = proposal.action if proposal else Action.ABSTAIN
    if (
        explanation.action is not expected
        or not explanation.primary_reason.strip()
        or explanation.risk != decision.risk
        or explanation.proposed_quantity
        != proposed_quantity(proposal, decision.risk)
        or explanation.position_order
        != (proposal.position_order if proposal else None)
    ):
        raise ContractError(
            "Decision explanation is inconsistent with the frozen action"
        )


def _gated_action(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    decision: FrozenDecision,
) -> Action | None:
    gate, risk = decision.gate, decision.risk
    if (
        gate is None
        or gate.status is not Phase.PASS
        or decision.issue is not None
    ):
        return None
    _check_gate(gate)
    if risk is None or not _approved_risk(manifest, case, decision):
        raise ContractError("incompatible decision risk attestation")
    if (
        decision.arm in (Experiment.E1, Experiment.E2)
        and gate.references != case.references
    ):
        raise ContractError("baseline evidence universe changed")
    assert gate.proposal is not None
    return gate.proposal.action


def _check_gate(gate: RunResult) -> None:
    proposal = gate.proposal
    if (
        gate.stop_reason is not StopReason.GATE_PASSED
        or proposal is None
        or proposal.action is Action.ABSTAIN
        or not gate.trace
        or gate.trace[-1].kind is not EventKind.GATE_PASS
        or gate.trace[-1].reference_ids != proposal.evidence_ids
    ):
        raise ContractError("incompatible decision gate")
    refs = {ref.evidence_id: ref for ref in gate.references}
    if not proposal.evidence_ids or not all(
        key in refs and refs[key].is_admissible(gate.manifest)
        for key in proposal.evidence_ids
    ):
        raise ContractError("frozen proposal citations are not eligible")


def _approved_risk(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    decision: FrozenDecision,
) -> bool:
    risk = decision.risk
    assert risk is not None and decision.gate is not None
    certificate = risk.certification
    return (
        risk.status is RiskStatus.PASS
        and not risk.violations
        and not risk.not_evaluable
        and set(risk.checks) == set(RiskRule)
        and risk.security_id == case.target.security_id
        and risk.portfolio_id == manifest.risk_policy.portfolio_id
        and (risk.policy_id, risk.policy_version)
        == (manifest.risk_policy.policy_id, manifest.risk_policy.version)
        and _approved_quantity(manifest, case, decision, risk)
        and certificate is not None
        and certificate.policy_digest
        == fingerprint(asdict(manifest.risk_policy))
        and _verified_certificate(decision, risk)
    )


def _approved_quantity(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    decision: FrozenDecision,
    risk: RiskAssessment,
) -> bool:
    if manifest.schema_version != PORTFOLIO_VERSION:
        return risk.quantity == Decimal(manifest.fills.shares)
    gate = decision.gate
    assert gate is not None and gate.proposal is not None
    order = gate.proposal.position_order
    if gate.proposal.action is Action.AVOID:
        return order is None
    return (
        order is not None
        and order == risk.position_order
        and order.action is gate.proposal.action
        and order.change == risk.quantity
        and order.portfolio_id == risk.portfolio_id
        and order.currency == manifest.fills.currency
        and order.admissible(gate.manifest, case.target)
    )


def _verified_certificate(
    decision: FrozenDecision, risk: RiskAssessment
) -> bool:
    assert risk.certification is not None and decision.gate is not None
    return risk.digest == fingerprint(asdict(replace(risk, digest=""))) and (
        decision.arm not in (Experiment.E1, Experiment.E2)
        or risk.certification.manifest_digest
        == fingerprint(asdict(decision.gate.manifest))
    )


def _certified_quotes(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    certified: CertifiedOutcome,
) -> tuple[OutcomeQuote | None, OutcomeQuote | None]:
    window = certified.window
    if (
        certified.approved_digest != window.digest
        or window.case_id != case.case_id
        or window.security_id != case.target.security_id
        or window.currency != manifest.fills.currency
        or window.origin is not manifest.origin
    ):
        raise ContractError("unapproved outcome window")
    sessions = _schedule(case, manifest.fills, window)
    quotes = {row.session: row for row in window.quotes}
    if not quotes.keys() <= sessions.keys():
        raise ContractError("outcome quote outside approved calendar")
    _verify_quotes(manifest, case, sessions, quotes)
    first, last = window.schedule[0], window.schedule[-1]
    return quotes.get(first.session), quotes.get(last.session)


def _verify_quotes(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    sessions: dict[date, TradingSession],
    quotes: dict[date, OutcomeQuote],
) -> None:
    locators = set()
    for day, quote in quotes.items():
        _quote_provenance(manifest, case, sessions[day], quote)
        ref = quote.reference
        identity = (ref.source_id, ref.record_locator)
        if identity in locators:
            raise ContractError("conflicting outcome source identities")
        locators.add(identity)


def _schedule(
    case: EvaluationCase, fills: FillPolicy, window: OutcomeWindow
) -> dict[date, TradingSession]:
    calendar = window.schedule
    if (
        len(calendar) != fills.horizon_sessions
        or fingerprint(tuple(asdict(row) for row in calendar))
        != case.calendar_digest
        or calendar[0].session <= case.signal_session
        or calendar[0].opens_at <= case.as_of
        or any(
            left.session >= right.session or left.closes_at >= right.opens_at
            for left, right in zip(calendar, calendar[1:])
        )
    ):
        raise ContractError(
            "outcome horizon differs from the approved exchange calendar"
        )
    return {row.session: row for row in calendar}


def _quote_provenance(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    session: TradingSession,
    quote: OutcomeQuote,
) -> None:
    ref = quote.reference
    first_visible = (
        session.closes_at
        if quote.close_price is not None
        else session.opens_at
    )
    if (
        not ref.revision_verified
        or ref.pit_status is not PitStatus.PIT_ELIGIBLE
        or ref.identity_status is not IdentityStatus.VERIFIED
        or ref.known_at is None
        or ref.known_at < first_visible
        or ref.security_id != case.target.security_id
        or ref.issuer_cik != case.target.issuer_cik
        or (ref.dataset_manifest_id, ref.dataset_digest)
        != (manifest.dataset_manifest_id, manifest.dataset_digest)
        or _decision_reference_conflict(case, ref)
    ):
        raise ContractError("unverified or overlapping outcome provenance")


def _decision_reference_conflict(
    case: EvaluationCase, ref: EvidenceRef
) -> bool:
    return any(
        (item.source_id, item.record_locator)
        == (ref.source_id, ref.record_locator)
        or item.evidence_id == ref.evidence_id
        for item in case.references
    )


def _score(
    policy: FillPolicy,
    decision: FrozenDecision,
    action: Action,
    quotes: tuple[OutcomeQuote | None, OutcomeQuote | None],
    digest: str,
) -> EvaluationResult:
    entry, exit_ = quotes
    if entry is None or entry.open_price is None:
        return EvaluationResult(
            decision, OutcomeStatus.MISSING_ENTRY, outcome_digest=digest
        )
    if exit_ is None or exit_.close_price is None:
        return EvaluationResult(
            decision, OutcomeStatus.MISSING_EXIT, outcome_digest=digest
        )
    return _score_filled_window(policy, decision, action, entry, exit_, digest)


def _score_filled_window(
    policy: FillPolicy,
    decision: FrozenDecision,
    action: Action,
    entry: OutcomeQuote,
    exit_: OutcomeQuote,
    digest: str,
) -> EvaluationResult:
    assert entry.open_price is not None and exit_.close_price is not None
    expected = {Action.BUY: 1, Action.HOLD: 0, Action.AVOID: -1}[action]
    direction = (exit_.close_price > entry.open_price) - (
        exit_.close_price < entry.open_price
    )
    trade = _trade(policy, entry, exit_) if action is Action.BUY else None
    status = (
        OutcomeStatus.CAPITAL_LIMIT
        if action is Action.BUY and trade is None
        else OutcomeStatus.SCORED
    )
    return EvaluationResult(
        decision,
        status,
        expected == direction,
        trade,
        digest,
        outcome_refs=tuple(dict.fromkeys((entry.reference, exit_.reference))),
    )


def _trade(
    policy: FillPolicy, entry: OutcomeQuote, exit_: OutcomeQuote
) -> SimulatedTrade | None:
    assert entry.open_price is not None and exit_.close_price is not None
    with localcontext(PRECISION):
        buy = execution_price(policy, entry.open_price, buying=True)
        sell = execution_price(policy, exit_.close_price, buying=False)
        shares = policy.shares
        fees = 2 * policy.fee_per_side
        if buy * shares + fees > policy.capital:
            return None
        friction = (
            (buy - entry.open_price) + (exit_.close_price - sell)
        ) * shares + fees
        net = ((sell - buy) * shares - fees) / policy.capital
    return SimulatedTrade(entry, exit_, buy, sell, shares, friction, net)


def summarize(
    manifest: ExperimentManifest,
    arm: Experiment,
    results: tuple[EvaluationResult, ...],
) -> ExperimentSummary:
    rows = _ordered_results(manifest, arm, results)
    actions = tuple(
        _gated_action(manifest, case, row.decision)
        for case, row in zip(manifest.cases, rows, strict=True)
    )
    returns = tuple(
        row.trade.net_return for row in rows if row.trade is not None
    )
    return _summarize(manifest, arm, rows, actions, returns)


def _ordered_results(
    manifest: ExperimentManifest,
    arm: Experiment,
    results: tuple[EvaluationResult, ...],
) -> tuple[EvaluationResult, ...]:
    by_case = {row.decision.case_id: row for row in results}
    if len(results) != len(manifest.cases) or by_case.keys() != {
        case.case_id for case in manifest.cases
    }:
        raise ContractError("one evaluation result required per opportunity")
    for row in results:
        _check_decision(manifest, row.decision)
        if row.decision.arm is not arm or row.digest != fingerprint(
            asdict(replace(row, digest=""))
        ):
            raise ContractError("mixed arms or changed results")
    return tuple(by_case[case.case_id] for case in manifest.cases)


def _counts(
    rows: tuple[EvaluationResult, ...], actions: tuple[Action | None, ...]
) -> EvaluationCounts:
    issues = Counter(row.decision.issue for row in rows)
    execution = (
        issues[DecisionIssue.EXECUTION_FAILURE]
        + issues[DecisionIssue.RISK_ERROR]
    )
    covered = sum(action is not None for action in actions)
    return EvaluationCounts(
        covered,
        len(rows) - covered - execution,
        sum(row.directional_hit is not None for row in rows),
        sum(row.directional_hit is True for row in rows),
        _violations(rows),
        issues[DecisionIssue.INVALID_EVIDENCE],
        execution,
        sum(row.status in _INCOMPLETE for row in rows),
    )


_INCOMPLETE = {
    OutcomeStatus.MISSING_ENTRY,
    OutcomeStatus.MISSING_EXIT,
    OutcomeStatus.INVALID_OUTCOME,
    OutcomeStatus.CAPITAL_LIMIT,
}


def _violations(rows: tuple[EvaluationResult, ...]) -> int:
    return sum(
        len(row.decision.risk.violations)
        for row in rows
        if row.decision.risk is not None
    )


def _summarize(
    manifest: ExperimentManifest,
    arm: Experiment,
    rows: tuple[EvaluationResult, ...],
    actions: tuple[Action | None, ...],
    returns: tuple[Decimal, ...],
) -> ExperimentSummary:
    counts = _counts(rows, actions)
    with localcontext(PRECISION):
        cumulative, drawdown = _return_index(returns)
        result = _summary_row(
            manifest, arm, rows, counts, returns, cumulative, drawdown
        )
    return replace(result, digest=fingerprint(asdict(result)))


def _summary_row(
    manifest: ExperimentManifest,
    arm: Experiment,
    rows: tuple[EvaluationResult, ...],
    counts: EvaluationCounts,
    returns: tuple[Decimal, ...],
    cumulative: Decimal,
    drawdown: Decimal,
) -> ExperimentSummary:
    total = len(rows)
    accuracy = (
        Decimal(counts.hits) / counts.directional
        if counts.directional
        else None
    )
    return ExperimentSummary(
        manifest.digest,
        arm,
        total,
        counts,
        len(returns),
        Decimal(counts.covered) / total,
        Decimal(counts.abstentions) / total,
        accuracy,
        cumulative,
        drawdown,
        _volatility(returns),
        tuple(row.digest for row in rows),
    )


def _return_index(returns: tuple[Decimal, ...]) -> tuple[Decimal, Decimal]:
    equity = peak = Decimal(1)
    worst = Decimal(0)
    for earned in returns:
        equity *= 1 + earned
        peak = max(peak, equity)
        worst = max(worst, (peak - equity) / peak)
    return equity - 1, worst


def _volatility(returns: tuple[Decimal, ...]) -> Decimal | None:
    count = len(returns)
    if count < 2:
        return None
    mean = sum(returns, Decimal(0)) / count
    variance = sum(((value - mean) ** 2 for value in returns), Decimal(0)) / (
        count - 1
    )
    return variance.sqrt()


def freeze_revision(
    manifest: ExperimentManifest, case_id: str, revision: RevisionResult
) -> FrozenDecision:
    """Adapt the selected E4 Decision without reading outcome data."""
    _check_revision_artifact(manifest, case_id, revision)
    selected = revision.final
    decision = FrozenDecision(
        manifest.digest,
        case_id,
        Experiment.E4,
        _revision_gate(selected),
        _revision_risk(manifest, case_id, revision),
        _revision_issue(revision, selected),
        revision.status.value,
        fingerprint(asdict(revision.audit)),
        _revision_explanation(revision),
    )
    case = _check_decision(manifest, decision)
    if selected is not None and selected.execution.result.proposal is not None:
        _check_specialist_pass(manifest, case, selected, decision)
    return decision


def _revision_explanation(
    revision: RevisionResult,
) -> DecisionExplanation | None:
    if revision.final is not None:
        return revision.final.finding.explanation
    original = revision.request.original.finding.explanation
    blockers = (
        revision.status.value,
        *((revision.reason.value,) if revision.reason else ()),
    )
    explanation = explain(
        None,
        original.risk if original else None,
        original.evidence if original else (),
        blockers,
        "abstain",
    )

    return replace(explanation, gate_status=revision.reason)


def _check_revision_artifact(
    manifest: ExperimentManifest, case_id: str, revision: RevisionResult
) -> None:
    expected = manifest.run_manifest(case_id, Experiment.E4)
    if (
        revision.digest != fingerprint(asdict(replace(revision, digest="")))
        or revision.request.original.execution.result.manifest != expected
    ):
        raise ContractError(
            "revised decision artifact changed or out of scope"
        )


def _revision_gate(
    selected: DecisionInterpretation | None,
) -> RunResult | None:
    if selected is None or selected.execution.result.target is None:
        return None
    return selected.execution.result


def _revision_risk(
    manifest: ExperimentManifest, case_id: str, revision: RevisionResult
) -> RiskAssessment | None:
    selected = revision.final or revision.request.original
    readiness = selected.readiness
    if readiness is None or readiness.bundle is None:
        return None
    case = manifest.opportunity(case_id)
    bundle = readiness.bundle
    _check_specialist_universe(case, bundle)
    return readiness.bundle.risk_assessment


def _revision_issue(
    revision: RevisionResult, selected: DecisionInterpretation | None
) -> DecisionIssue | None:
    original = revision.request.original
    readiness = original.readiness
    risk = (
        readiness.bundle.risk_assessment
        if readiness and readiness.bundle
        else None
    )
    if original.execution.result.status is not Phase.PASS:
        return _specialist_issue(original, risk)
    return DecisionIssue.EXECUTION_FAILURE if selected is None else None


def _check_revision_risk_source(bundle: DecisionEvidenceBundle) -> None:
    assessment = bundle.risk_assessment
    risk = next(
        (item for item in bundle.specialists if item.role is Role.RISK), None
    )
    if (
        assessment is None
        or risk is None
        or assessment.certification is None
        or assessment.run_id != risk.manifest.request.run_id
        or assessment.certification.manifest_digest
        != fingerprint(asdict(risk.manifest))
    ):
        raise ContractError("E4 risk certificate has incompatible scope")


def _verify_revision_citations(selected: DecisionInterpretation) -> None:
    run, readiness = selected.execution.result, selected.readiness
    assert readiness is not None and run.proposal is not None
    context = restore_decision_context(run.manifest, run.target, readiness)
    verify_published_proposal(context, selected.finding.claims, run.proposal)
    if run.references != tuple(option.citation for option in context.options):
        raise ContractError("E4 citation mapping changed")


def freeze_specialist_decision(
    manifest: ExperimentManifest,
    case_id: str,
    selected: DecisionInterpretation,
) -> FrozenDecision:
    """Freeze a published E3 Decision without opening evaluator outcomes."""
    gate, readiness = selected.execution.result, selected.readiness
    bundle = readiness.bundle if readiness else None
    risk = bundle.risk_assessment if bundle else None
    if gate.manifest != manifest.run_manifest(case_id, Experiment.E3):
        raise ContractError("E3 Decision manifest mismatch")
    decision = FrozenDecision(
        manifest.digest,
        case_id,
        Experiment.E3,
        _revision_gate(selected),
        risk,
        _specialist_issue(selected, risk),
        selected.finding.status.value,
        selected.finding.digest,
        selected.finding.explanation,
    )
    _validate_specialist_selection(manifest, decision, selected, bundle)
    return decision


def _validate_specialist_selection(
    manifest: ExperimentManifest,
    decision: FrozenDecision,
    selected: DecisionInterpretation,
    bundle: DecisionEvidenceBundle | None,
) -> None:
    case = _check_decision(manifest, decision)
    if bundle is not None:
        _check_specialist_universe(case, bundle)
    if selected.execution.result.status is Phase.PASS:
        _check_specialist_pass(manifest, case, selected, decision)


def _check_specialist_pass(
    manifest: ExperimentManifest,
    case: EvaluationCase,
    selected: DecisionInterpretation,
    decision: FrozenDecision,
) -> None:
    from stock_radar.agents.decision.validation import seal_finding

    readiness = selected.readiness
    if (
        readiness is None
        or readiness.bundle is None
        or selected.finding
        != seal_finding(replace(selected.finding, digest=""))
        or selected.finding.proposal != selected.execution.result.proposal
        or _gated_action(manifest, case, decision) is None
    ):
        raise ContractError("E3 has no validated actionable Decision")
    _check_published_explanation(selected)
    _check_revision_risk_source(readiness.bundle)
    _verify_revision_citations(selected)


def _check_published_explanation(selected: DecisionInterpretation) -> None:
    from stock_radar.agents.decision.validation import published_explanation

    finding = selected.finding
    if (
        finding.explanation is not None
        and finding.explanation
        != published_explanation(
            selected.execution.result, finding, selected.readiness
        )
    ):
        raise ContractError("published Decision explanation changed")


def _specialist_issue(
    selected: DecisionInterpretation, risk: RiskAssessment | None
) -> DecisionIssue | None:
    gate = selected.execution.result
    if risk is not None and risk.status is not RiskStatus.PASS:
        return {
            RiskStatus.VETO: DecisionIssue.RISK_VETO,
            RiskStatus.ABSTAIN: DecisionIssue.RISK_UNAVAILABLE,
            RiskStatus.ERROR: DecisionIssue.RISK_ERROR,
        }[risk.status]
    if gate.status is Phase.PASS:
        return None
    if gate.stop_reason is StopReason.INVALID_EVIDENCE:
        return DecisionIssue.INVALID_EVIDENCE
    if gate.stop_reason in (
        StopReason.RETRIEVAL_ONLY,
        StopReason.EVIDENCE_UNAVAILABLE,
    ):
        return DecisionIssue.INSUFFICIENT_EVIDENCE
    return DecisionIssue.EXECUTION_FAILURE


def _check_specialist_universe(
    case: EvaluationCase, bundle: DecisionEvidenceBundle
) -> None:
    approved = set(map(source_reference, case.references))
    sources = {ref for row in bundle.specialists for ref in row.references}
    sources.update(
        ref for metric in bundle.risk_metrics for ref in metric.evidence
    )
    if not set(map(source_reference, sources)) <= approved:
        raise ContractError("E3 changed the approved evidence universe")


def execution_price(
    policy: FillPolicy, price: Decimal, *, buying: bool
) -> Decimal:
    return price * (1 + policy.slippage if buying else 1 - policy.slippage)


def certified_portfolio_window(
    manifest: ExperimentManifest,
    decision: FrozenDecision,
    outcome: CertifiedOutcome,
) -> tuple[Action, Decimal, Decimal]:
    case = _check_decision(manifest, decision)
    if decision.explanation is None:
        raise ContractError(
            "portfolio simulation requires the published explanation"
        )
    action = _gated_action(manifest, case, decision) or Action.ABSTAIN
    entry, exit_ = _certified_quotes(manifest, case, outcome)
    if (
        entry is None
        or entry.open_price is None
        or exit_ is None
        or exit_.close_price is None
    ):
        raise ContractError(
            "portfolio simulation requires a complete price window"
        )
    return action, entry.open_price, exit_.close_price
