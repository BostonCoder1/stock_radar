"""Single-operation E2 research on the shared evaluation protocol."""

from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from time import monotonic_ns
from typing import Callable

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
    RESEARCH_ACTIONS,
    PORTFOLIO_VERSION,
    PositionOrder,
    AgentFinding,
    DecisionProposal,
    EvidenceRef,
    FindingStatus,
)
from stock_radar.agents.harness.memory import WithinRunMemory
from stock_radar.agents.harness.model import (
    InferenceError,
    Model,
    ModelCallDiagnostic,
    ModelConfig,
    ModelRequest,
    OpenAIModel,
    authorize_model,
    strict_json,
)
from stock_radar.agents.harness.orchestration import (
    MODEL_PREPARER,
    GatedDecision,
    ModelStep,
    RunExecution,
    run_generalist_script,
)
from stock_radar.agents.harness.state import (
    CLOCK,
    Phase,
    RunResult,
    RunState,
    StopReason,
)
from stock_radar.agents.risk.contracts import RiskAssessment, RiskStatus
from stock_radar.agents.tools.contracts import canonical_json, fingerprint
from stock_radar.agents.technical.indicators import IndicatorId

from .baseline import (
    BaselineInputs,
    assess_case_risk,
    case_risk_references,
    certified_eps_growth,
    certified_return5,
    risk_decision_issue,
)
from .contracts import (
    VERSION,
    DecisionIssue,
    EvaluationCase,
    ExperimentManifest,
    FrozenDecision,
)

PROMPT_ID = "e2-generalist-8b-v2"


@dataclass(frozen=True, slots=True)
class GeneralistRequest:
    manifest: ExperimentManifest
    case_id: str
    inputs: BaselineInputs
    config: ModelConfig


@dataclass(frozen=True, slots=True)
class GeneralistMetric:
    name: str
    value: Decimal
    unit: str
    evidence_ids: tuple[str, ...]
    meaning: str | None = None
    observation_start: date | None = None
    observation_end: date | None = None

    def claim(self) -> dict[str, object]:
        claim: dict[str, object] = {
            "name": self.name,
            "value": str(self.value),
            "unit": self.unit,
            "evidence_ids": list(self.evidence_ids),
        }
        if self.meaning is not None:
            claim["meaning"] = self.meaning
            claim["observation_start"] = (
                self.observation_start.isoformat()
                if self.observation_start
                else None
            )
            claim["observation_end"] = (
                self.observation_end.isoformat()
                if self.observation_end
                else None
            )
        return claim


@dataclass(frozen=True, slots=True)
class ValidatedGeneralistDecision:
    action: Action
    reason: str
    claims: tuple[GeneralistMetric, ...]
    proposal: DecisionProposal | None
    context_digest: str
    prompt_digest: str


@dataclass(frozen=True, slots=True)
class GeneralistAudit:
    model_id: str
    prompt_version: str
    inputs_digest: str
    execution_digest: str
    reserved_tokens: int
    attempts: int
    citations: tuple[str, ...]
    stop_reason: StopReason
    model_diagnostic: ModelCallDiagnostic | None = None


@dataclass(frozen=True, slots=True)
class GeneralistResult:
    decision: FrozenDecision
    execution: RunExecution
    audit: GeneralistAudit
    finding: ValidatedGeneralistDecision | None

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class _Scope:
    run: str
    case: str
    security: str | None
    issuer_cik: str | None
    as_of: str
    experiment: str
    manifest: str
    model: str
    prompt: str
    risk_policy: str
    input_digest: str


@dataclass(frozen=True, slots=True)
class _Context:
    scope: _Scope
    metrics: tuple[GeneralistMetric, ...]
    refs: tuple[EvidenceRef, ...]
    missing: tuple[str, ...]
    optional_metrics: tuple[str, ...]
    checks: tuple[str, ...]
    risk_digest: str
    portfolio: bool = False
    order: PositionOrder | None = None

    @property
    def digest(self) -> str:
        return fingerprint(asdict(self))


@dataclass(slots=True)
class _Prepared:
    risk: RiskAssessment | None = None
    issue: DecisionIssue | None = None
    finding: ValidatedGeneralistDecision | None = None


def _active() -> bool:
    return False


def run_generalist(
    request: GeneralistRequest,
    model: Model,
    *,
    clock: CLOCK = monotonic_ns,
    cancelled: Callable[[], bool] = _active,
) -> GeneralistResult:
    """Use the shared harness without accepting any outcome data."""
    _validate_request(request)
    manifest = request.manifest
    case = manifest.opportunity(request.case_id)
    profile = manifest.run_manifest(case.case_id, Experiment.E2)
    prepared = _Prepared()
    execution = run_generalist_script(
        profile,
        case.target,
        case.references,
        _preparer(request, case, model, prepared),
        clock=clock,
        cancelled=cancelled,
    )
    return _result(request, execution, prepared, model)


def _validate_request(request: GeneralistRequest) -> None:
    if (
        type(request) is not GeneralistRequest
        or type(request.manifest) is not ExperimentManifest
        or type(request.inputs) is not BaselineInputs
        or type(request.config) is not ModelConfig
    ):
        raise ContractError("typed E2 controller request required")


def _preparer(
    request: GeneralistRequest,
    case: EvaluationCase,
    model: Model,
    prepared: _Prepared,
) -> MODEL_PREPARER:
    def prepare(state: RunState, memory: WithinRunMemory) -> ModelStep:
        if Role.GENERALIST not in state.policy.allowed_roles:
            raise InferenceError(StopReason.PERMISSION_DENIED)
        authorize_model(state.manifest, request.config, PROMPT_ID, VERSION)
        context = _certified_context(state, request, case, prepared)
        memory.record_generalist_context(state, context.digest, context.refs)
        return _model_step(state, context, request.config, model, prepared)

    return prepare


def _certified_context(
    state: RunState,
    request: GeneralistRequest,
    case: EvaluationCase,
    prepared: _Prepared,
) -> _Context:
    if (
        request.inputs.digest != case.inputs_digest
        or state.references != case.references
    ):
        prepared.issue = DecisionIssue.INVALID_EVIDENCE
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    risk = assess_case_risk(state, request.manifest, request.inputs)
    prepared.risk = risk
    if risk.status is not RiskStatus.PASS:
        prepared.issue = risk_decision_issue(risk.status)
        raise InferenceError(_risk_stop(risk.status))
    try:
        return _metrics(state, request, case, risk)
    except ContractError as error:
        prepared.issue = DecisionIssue.INVALID_EVIDENCE
        raise InferenceError(StopReason.INVALID_EVIDENCE) from error
    except InferenceError:
        prepared.issue = DecisionIssue.INSUFFICIENT_EVIDENCE
        raise


def _risk_stop(status: RiskStatus) -> StopReason:
    return {
        RiskStatus.VETO: StopReason.GATE_VETO,
        RiskStatus.ABSTAIN: StopReason.EVIDENCE_UNAVAILABLE,
        RiskStatus.ERROR: StopReason.INVALID_INPUT,
    }[status]


def _metrics(
    state: RunState,
    request: GeneralistRequest,
    case: EvaluationCase,
    risk: RiskAssessment,
) -> _Context:
    inputs, manifest = request.inputs, request.manifest
    features = inputs.technical
    technical = certified_return5(case, manifest, features)
    if technical is None:
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)
    assert features is not None
    indicator = next(
        row
        for row in features.indicators
        if row.indicator is IndicatorId.RETURN5
    )
    metrics: tuple[GeneralistMetric, ...] = (
        _claim(
            "return5",
            "fraction",
            technical,
            meaning=(
                "five-trading-session price return over six closing "
                "observations; decimal fraction, not annualized"
            ),
            observation_start=indicator.first_session,
            observation_end=indicator.last_session,
        ),
    )
    refs = (*technical[1], *case_risk_references(inputs.risk))
    missing: tuple[str, ...] = ()
    optional_metrics: tuple[str, ...] = ("diluted_eps_yoy_not_configured",)
    if manifest.baseline.minimum_eps_yoy_pct is not None:
        eps = certified_eps_growth(case, manifest, inputs.financial)
        if eps is None:
            raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)
        metrics = (*metrics, _claim("diluted_eps_yoy", "%", eps))
        refs += eps[1]
        optional_metrics = ()
    return _context(
        state,
        request,
        case,
        risk,
        metrics,
        refs,
        missing,
        optional_metrics,
    )


def _claim(
    name: str,
    unit: str,
    measurement: tuple[Decimal, tuple[EvidenceRef, ...]],
    *,
    meaning: str | None = None,
    observation_start: date | None = None,
    observation_end: date | None = None,
) -> GeneralistMetric:
    value, refs = measurement
    return GeneralistMetric(
        name,
        value,
        unit,
        tuple(ref.evidence_id for ref in refs),
        meaning,
        observation_start,
        observation_end,
    )


def _context(
    state: RunState,
    request: GeneralistRequest,
    case: EvaluationCase,
    risk: RiskAssessment,
    metrics: tuple[GeneralistMetric, ...],
    refs: tuple[EvidenceRef, ...],
    missing: tuple[str, ...],
    optional_metrics: tuple[str, ...],
) -> _Context:
    scope = _scope(state, request, case, risk)
    ordered = tuple(sorted(set(refs), key=lambda ref: ref.evidence_id))
    return _Context(
        scope,
        metrics,
        ordered,
        missing,
        optional_metrics,
        tuple(sorted(rule.value for rule in risk.checks)),
        risk.digest,
        state.manifest.schema_version == PORTFOLIO_VERSION,
        risk.position_order,
    )


def _scope(
    state: RunState,
    request: GeneralistRequest,
    case: EvaluationCase,
    risk: RiskAssessment,
) -> _Scope:
    certificate = risk.certification
    assert certificate is not None
    return _Scope(
        state.request.run_id,
        case.case_id,
        case.target.security_id,
        case.target.issuer_cik,
        case.as_of.isoformat(),
        request.manifest.digest,
        fingerprint(asdict(state.manifest)),
        state.manifest.model_id,
        state.manifest.prompt_id,
        certificate.policy_digest,
        case.inputs_digest,
    )


def _model_step(
    state: RunState,
    context: _Context,
    config: ModelConfig,
    model: Model,
    prepared: _Prepared,
) -> ModelStep:
    request = _model_request(context, config)
    prompt_digest = fingerprint(asdict(request))
    ids = tuple(ref.evidence_id for ref in context.refs)

    def invoke(timeout: int) -> AgentFinding | GatedDecision:
        reply = model.generate(request, timeout)
        return _grounded_outcome(
            state, context, prepared, reply, prompt_digest, ids
        )

    return ModelStep(
        context.digest,
        ids,
        request.reservation,
        config.timeout_ms,
        invoke,
        Role.GENERALIST,
    )


def _grounded_outcome(
    state: RunState,
    context: _Context,
    prepared: _Prepared,
    reply: str,
    prompt_digest: str,
    ids: tuple[str, ...],
) -> AgentFinding | GatedDecision:
    validated = _validate_reply(reply, context, prompt_digest, ids)
    prepared.finding = validated
    finding = _finding(state, context, validated, ids)
    return (
        GatedDecision(finding, validated.proposal)
        if validated.proposal
        else finding
    )


def _model_request(context: _Context, config: ModelConfig) -> ModelRequest:
    payload = {
        "actions": _actions(context),
        "missing_required_evidence": context.missing,
        "metrics": tuple(row.claim() for row in context.metrics),
        "optional_metrics": context.optional_metrics,
    }
    prompt = (
        "Choose an allowed research action from the supplied certified "
        "metrics. Metric definitions, units, and observation dates are "
        "authoritative; do not reinterpret a five-session return as a "
        "multi-year return. Optional metrics marked not configured are not "
        "missing required evidence. Risk has passed and cannot be overridden. "
        "Explain briefly using supplied evidence. Return only the requested JSON.\n"
    )
    return ModelRequest(
        config, prompt + canonical_json(payload), _schema(context)
    )


def _actions(context: _Context) -> tuple[Action, ...]:
    if not context.portfolio:
        return RESEARCH_ACTIONS
    trade = (context.order.action,) if context.order else ()
    return (*trade, Action.AVOID, Action.ABSTAIN)


def _schema(context: _Context) -> str:
    return canonical_json(
        _object(
            {
                "action": {"type": "string", "enum": _actions(context)},
                "reason": {"type": "string"},
            }
        )
    )


def _object(fields: dict[str, object]) -> dict[str, object]:
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def _validate_reply(
    reply: str, context: _Context, prompt_digest: str, ids: tuple[str, ...]
) -> ValidatedGeneralistDecision:
    action, reason = _parse_model_decision(reply, context)
    proposal = (
        _proposal(action, reason, context, ids)
        if action is not Action.ABSTAIN
        else None
    )
    return ValidatedGeneralistDecision(
        action,
        reason,
        context.metrics,
        proposal,
        context.digest,
        prompt_digest,
    )


def _parse_model_decision(reply: str, context: _Context) -> tuple[Action, str]:
    data = strict_json(reply)
    if type(data) is not dict or data.keys() != {"action", "reason"}:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    label, reason = data["action"], data["reason"]
    if type(label) is not str or label not in _actions(context):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    if not _valid_reason(reason):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    return Action(label), reason


def _valid_reason(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= 4096
        and all(
            ord(character) >= 32 and ord(character) != 127
            for character in value
        )
    )


def _proposal(
    action: Action, reason: str, context: _Context, ids: tuple[str, ...]
) -> DecisionProposal:
    return DecisionProposal(
        action,
        reason,
        ids,
        "The certified inputs do not establish future performance.",
        missing_evidence=context.missing,
        position_order=(
            context.order
            if context.order and context.order.action is action
            else None
        ),
    )


def _finding(
    state: RunState,
    context: _Context,
    result: ValidatedGeneralistDecision,
    ids: tuple[str, ...],
) -> AgentFinding:
    request = state.request
    assert isinstance(request, ResearchRunRequest)
    status = (
        FindingStatus.AVAILABLE
        if result.proposal
        else FindingStatus.UNAVAILABLE
    )
    return AgentFinding(
        Role.GENERALIST,
        status,
        ids,
        context.missing,
        f"Grounded generalist response: {result.action.value}.",
        request.as_of,
    )


def _result(
    request: GeneralistRequest,
    execution: RunExecution,
    prepared: _Prepared,
    model: Model,
) -> GeneralistResult:
    finding = _completed(execution, prepared.finding)
    run = execution.result
    issue = _terminal_issue(run, prepared, finding)
    decision = FrozenDecision(
        request.manifest.digest,
        request.case_id,
        Experiment.E2,
        run if run.target is not None else None,
        prepared.risk,
        issue,
        selection_digest=fingerprint(asdict(finding)) if finding else None,
        explanation=_explanation(run, prepared.risk, finding, issue),
    )
    return GeneralistResult(
        decision,
        execution,
        _audit(request, execution, finding, model),
        finding,
    )


def _explanation(
    run: RunResult,
    risk: RiskAssessment | None,
    finding: ValidatedGeneralistDecision | None,
    issue: DecisionIssue | None,
) -> DecisionExplanation:
    claims = finding.claims if finding else ()
    evidence = tuple(map(_metric_statement, claims))
    limitations = (
        run.proposal.missing_evidence
        if run.proposal
        else (run.stop_reason.value, *((issue.value,) if issue else ()))
    )
    return explain(
        run,
        risk,
        evidence,
        (*limitations, "sector_macro_unavailable"),
        run.status.value,
    )


def _metric_statement(row: GeneralistMetric) -> ExplanationEvidence:
    return ExplanationEvidence(
        Role.TECHNICAL if row.name == "return5" else Role.FUNDAMENTAL,
        f"{row.name}: {row.value} {row.unit}.",
        row.evidence_ids,
        "context",
    )


def _terminal_issue(
    run: RunResult,
    prepared: _Prepared,
    finding: ValidatedGeneralistDecision | None,
) -> DecisionIssue | None:
    issue = prepared.issue
    if finding is None and issue is None:
        issue = (
            DecisionIssue.INVALID_EVIDENCE
            if run.stop_reason is StopReason.INVALID_EVIDENCE
            else DecisionIssue.EXECUTION_FAILURE
        )
    return issue


def _audit(
    request: GeneralistRequest,
    execution: RunExecution,
    finding: ValidatedGeneralistDecision | None,
    model: Model,
) -> GeneralistAudit:
    run = execution.result
    citations = run.findings[0].evidence_ids if finding else ()
    return GeneralistAudit(
        run.manifest.model_id,
        run.manifest.prompt_id,
        request.inputs.digest,
        execution.digest,
        execution.tokens,
        execution.attempts,
        citations,
        run.stop_reason,
        model.last_diagnostic if isinstance(model, OpenAIModel) else None,
    )


def _completed(
    execution: RunExecution, finding: ValidatedGeneralistDecision | None
) -> ValidatedGeneralistDecision | None:
    run, artifact = execution.result, execution.artifact
    if (
        finding is None
        or artifact is None
        or finding.context_digest not in artifact.context_ids
        or len(run.findings) != 1
        or run.findings[0].role is not Role.GENERALIST
    ):
        return None
    if finding.proposal is not None:
        return (
            finding
            if run.status is Phase.PASS and run.proposal == finding.proposal
            else None
        )
    if run.stop_reason is StopReason.RETRIEVAL_ONLY and run.proposal is None:
        return finding
    return None
