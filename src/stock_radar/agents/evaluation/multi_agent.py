"""Coordinate E3 research and freeze its Decision before outcome scoring."""

from dataclasses import asdict, dataclass, replace
from time import monotonic_ns
from typing import Callable, TypeVar

from stock_radar.agents.decision.interpretation import (
    DecisionInterpretation,
    DecisionRevisionTicket,
    interpret_decision,
)
from stock_radar.agents.decision.synthesis import (
    DecisionEvidenceRequest,
    SpecialistHandoff,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.model import InferenceError, Model, ModelConfig
from stock_radar.agents.harness.orchestration import (
    CERTIFIED_REFERENCES,
    source_reference,
)
from stock_radar.agents.harness.state import CLOCK, StopReason
from stock_radar.agents.harness.evidence import (
    Action,
    EvidenceRef,
    PORTFOLIO_VERSION,
)
from stock_radar.agents.risk.contracts import (
    PortfolioSnapshot,
    MarketSnapshot,
    SectorSnapshot,
    RiskInputs,
    RiskStatus,
)
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from .baseline import BaselineInputs
from .contracts import (
    EvaluationCase,
    ExperimentManifest,
    FrozenDecision,
)
from .scoring import freeze_specialist_decision


SNAPSHOT = TypeVar(
    "SNAPSHOT", PortfolioSnapshot, MarketSnapshot, SectorSnapshot
)


@dataclass(frozen=True, slots=True)
class SpecialistOperation:
    role: Role
    manifest: RunManifest
    run: Callable[
        [RunManifest, EvaluationCase, CLOCK, Callable[[], bool]],
        SpecialistHandoff,
    ]


@dataclass(frozen=True, slots=True)
class MultiAgentRequest:
    manifest: ExperimentManifest
    case_id: str
    inputs: BaselineInputs
    config: ModelConfig
    specialists: tuple[SpecialistOperation, ...]


@dataclass(frozen=True, slots=True)
class MultiAgentResult:
    decision: FrozenDecision
    handoffs: tuple[SpecialistHandoff, ...]
    interpretation: DecisionInterpretation

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def _active() -> bool:
    return False


def run_multi_agent(
    request: MultiAgentRequest,
    model: Model,
    *,
    clock: CLOCK = monotonic_ns,
    cancelled: Callable[[], bool] = _active,
) -> MultiAgentResult:
    coordination, result = execute_research(
        request, model, ResearchExecution(Experiment.E3, clock, cancelled)
    )
    decision = freeze_specialist_decision(
        request.manifest, request.case_id, result
    )
    return MultiAgentResult(decision, coordination, result)


@dataclass(frozen=True, slots=True)
class ResearchExecution:
    arm: Experiment
    clock: CLOCK
    cancelled: Callable[[], bool]
    capture: Callable[[DecisionRevisionTicket], None] | None = None


def execute_research(
    request: MultiAgentRequest, model: Model, runtime: ResearchExecution
) -> tuple[tuple[SpecialistHandoff, ...], DecisionInterpretation]:
    manifest = request.manifest.run_manifest(request.case_id, runtime.arm)
    case = request.manifest.opportunity(request.case_id)
    _validate(request, case, manifest)
    coordination = _Coordination(
        request, case, runtime.clock, runtime.cancelled, []
    )
    lease = CERTIFIED_REFERENCES.set(
        frozenset(map(source_reference, case.references))
    )
    try:
        result = _interpret(manifest, coordination, model, runtime.capture)
    finally:
        CERTIFIED_REFERENCES.reset(lease)
    return tuple(coordination.handoffs), result


def _interpret(
    manifest: RunManifest,
    coordination: "_Coordination",
    model: Model,
    capture: Callable[[DecisionRevisionTicket], None] | None,
) -> DecisionInterpretation:
    return interpret_decision(
        manifest,
        coordination.case.target,
        coordination.evidence,
        coordination.request.config,
        model,
        clock=coordination.clock,
        cancelled=coordination.cancelled,
        specialists=coordination.dispatch,
        capture_revision=capture,
    )


def _validate(
    request: MultiAgentRequest, case: EvaluationCase, decision: RunManifest
) -> None:
    roles = tuple(item.role for item in request.specialists)
    if request.inputs.digest != case.inputs_digest or len(set(roles)) != len(
        roles
    ):
        raise ContractError("invalid E3 case certification")
    if not set(roles) <= {
        Role.FUNDAMENTAL,
        Role.TECHNICAL,
        Role.SECTOR_MACRO,
        Role.RISK,
    }:
        raise ContractError("invalid E3 specialist role")
    if any(not ref.is_admissible(decision) for ref in case.references):
        raise ContractError("invalid E3 historical evidence")
    for item in request.specialists:
        _validate_manifest(item, decision)


def _validate_manifest(
    item: SpecialistOperation, decision: RunManifest
) -> None:
    manifest = item.manifest
    normalized = replace(
        manifest,
        request=replace(manifest.request, run_id=decision.request.run_id),
        model_id=decision.model_id,
        prompt_id=decision.prompt_id,
        calculator_version=decision.calculator_version,
        seed=decision.seed,
        policy=replace(
            manifest.policy,
            allowed_roles=decision.policy.allowed_roles,
            max_critic_revisions=decision.policy.max_critic_revisions,
        ),
    )
    if (
        normalized != decision
        or manifest.request.run_id != specialist_run_id(decision, item.role)
        or not _approved_role(item, decision)
    ):
        raise ContractError("specialist manifest differs from the E3 protocol")


def specialist_run_id(decision: RunManifest, role: Role) -> str:
    return fingerprint((decision.request.run_id, role.value))


def _approved_role(item: SpecialistOperation, decision: RunManifest) -> bool:
    manifest = item.manifest
    roles = set(manifest.policy.allowed_roles)
    allowed = (
        {Role.RISK, Role.TECHNICAL} if item.role is Role.RISK else {item.role}
    )
    return (
        manifest.policy.max_critic_revisions == 0
        and item.role in roles
        and roles <= allowed
        and roles <= set(decision.policy.allowed_roles)
        and manifest.seed == decision.seed
        and manifest.model_id == decision.model_id
    )


@dataclass(slots=True)
class _Coordination:
    request: MultiAgentRequest
    case: EvaluationCase
    clock: CLOCK
    cancelled: Callable[[], bool]
    handoffs: list[SpecialistHandoff]

    def dispatch(self, role: Role) -> None:
        item = next(
            (row for row in self.request.specialists if row.role is role), None
        )
        if item is None:
            return
        handoff = item.run(
            item.manifest, self.case, self.clock, self.cancelled
        )
        self._record(item, handoff)

    def _record(
        self, item: SpecialistOperation, handoff: SpecialistHandoff
    ) -> None:
        result = handoff.execution.result
        if (
            handoff.role is not item.role
            or result.manifest != item.manifest
            or result.target != self.case.target
            or not set(map(source_reference, result.references))
            <= set(map(source_reference, self.case.references))
        ):
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        _check_risk_inputs(self.request.inputs, handoff)
        self.handoffs.append(handoff)
        if result.stop_reason not in (
            StopReason.RETRIEVAL_ONLY,
            StopReason.EVIDENCE_UNAVAILABLE,
        ):
            raise InferenceError(result.stop_reason)

    def evidence(self) -> DecisionEvidenceRequest:
        return DecisionEvidenceRequest(
            tuple(
                (item.role, item.manifest) for item in self.request.specialists
            ),
            tuple(self.handoffs),
            fingerprint(asdict(self.request.manifest.risk_policy)),
        )


def _check_risk_inputs(
    inputs: BaselineInputs, handoff: SpecialistHandoff
) -> None:
    if handoff.risk is None or handoff.risk.assessment.status not in (
        RiskStatus.PASS,
        RiskStatus.VETO,
    ):
        return
    assessment = handoff.risk.assessment
    _check_position_intent(inputs, handoff)
    expected = _scoped_risk_inputs(inputs.risk, handoff)
    if (
        assessment.certification is None
        or assessment.certification.inputs_digest
        != fingerprint(asdict(expected))
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _check_position_intent(
    inputs: BaselineInputs, handoff: SpecialistHandoff
) -> None:
    if handoff.execution.result.manifest.schema_version != PORTFOLIO_VERSION:
        return
    assert handoff.risk is not None
    assessment = handoff.risk.assessment
    order = assessment.position_order
    if assessment.status is RiskStatus.PASS and (
        assessment.quantity != inputs.position_quantity
        or (order.action if order else None) != _trade_intent(inputs)
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _trade_intent(inputs: BaselineInputs) -> Action | None:
    action = inputs.position_action
    return None if action in (Action.AVOID, Action.ABSTAIN) else action


def _scoped_risk_inputs(
    inputs: RiskInputs, handoff: SpecialistHandoff
) -> RiskInputs:
    run = handoff.execution.result
    refs = {source_reference(ref): ref for ref in run.references}
    return replace(
        inputs,
        run_id=run.manifest.request.run_id,
        portfolio=_rebound(inputs.portfolio, refs),
        market=_rebound(inputs.market, refs),
        sectors=_rebound(inputs.sectors, refs),
    )


def _rebound(
    snapshot: SNAPSHOT | None, refs: dict[EvidenceRef, EvidenceRef]
) -> SNAPSHOT | None:
    if snapshot is None:
        return None
    ref = refs.get(source_reference(snapshot.stamp.reference))
    if ref is None:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return replace(snapshot, stamp=replace(snapshot.stamp, reference=ref))
