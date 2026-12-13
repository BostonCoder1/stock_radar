"""Publish evidence-linked Risk findings from deterministic policy evaluation."""

from dataclasses import asdict, dataclass, replace

from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import (
    AgentFinding,
    EvidenceRef,
    FindingStatus,
    TargetVerification,
)
from stock_radar.agents.harness.model import InferenceError
from stock_radar.agents.harness.orchestration import ModelStep
from stock_radar.agents.harness.state import Phase, RunState, StopReason
from stock_radar.agents.technical.retrieval import PriceEvidenceBundle
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from .contracts import (
    RiskAssessment,
    RiskCertification,
    RiskInputs,
    RiskPolicy,
    RiskProposal,
    RiskStatus,
)
from .metrics import (
    BenchmarkRiskInput,
    RiskMetricId,
    RiskMetricSet,
    calculate_risk_metrics,
)

VERSION = "5c-v1"
_STATUS = {
    RiskStatus.PASS: FindingStatus.AVAILABLE,
    RiskStatus.VETO: FindingStatus.BLOCKED,
    RiskStatus.ABSTAIN: FindingStatus.UNAVAILABLE,
    RiskStatus.ERROR: FindingStatus.BLOCKED,
}
_RATIONALE = {
    RiskStatus.PASS: "All required risk checks passed.",
    RiskStatus.VETO: "Verified hard risk constraints were breached.",
    RiskStatus.ABSTAIN: "Required risk evidence or policy is unavailable.",
    RiskStatus.ERROR: "The risk inputs failed policy validation.",
}


@dataclass(frozen=True, slots=True)
class RiskFindingRequest:
    policy: RiskPolicy
    proposal: RiskProposal
    inputs: RiskInputs
    certification: RiskCertification | None = None
    prices: tuple[PriceEvidenceBundle, ...] = ()
    benchmark: BenchmarkRiskInput | None = None


@dataclass(frozen=True, slots=True)
class RiskFinding:
    finding: AgentFinding
    metrics: RiskMetricSet
    manifest_digest: str
    target: TargetVerification
    policy_digest: str
    citations: tuple[EvidenceRef, ...]
    version: str = VERSION
    digest: str = ""

    @property
    def assessment(self) -> RiskAssessment:
        return self.metrics.assessment

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def build_risk_finding(
    state: RunState, request: RiskFindingRequest
) -> RiskFinding:
    """Evaluate trusted snapshots and construct a scoped Risk finding."""
    target = _authorize(state, request)
    metrics = calculate_risk_metrics(
        state,
        request.policy,
        request.proposal,
        request.inputs,
        certification=request.certification,
        prices=request.prices,
        benchmark=request.benchmark,
    )
    refs = _citations(state, request.inputs, metrics)
    result = RiskFinding(
        _standard_finding(metrics, refs),
        metrics,
        fingerprint(asdict(state.manifest)),
        target,
        fingerprint(asdict(request.policy)),
        refs,
    )
    return replace(result, digest=fingerprint(asdict(result)))


def _authorize(
    state: RunState, request: RiskFindingRequest
) -> TargetVerification:
    if type(state) is not RunState or type(request) is not RiskFindingRequest:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    if Role.RISK not in state.policy.allowed_roles:
        raise InferenceError(StopReason.PERMISSION_DENIED)
    if (
        state.phase is not Phase.RUNNING
        or state.active is not None
        or state.target is None
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    if (
        type(request.policy) is not RiskPolicy
        or type(request.inputs) is not RiskInputs
        or type(request.proposal) is not RiskProposal
    ):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    return state.target


def _policy_refs(
    inputs: RiskInputs, assessment: RiskAssessment
) -> tuple[EvidenceRef, ...]:
    if not assessment.checks and not assessment.violations:
        return ()
    return tuple(
        snapshot.stamp.reference
        for snapshot in (inputs.portfolio, inputs.market, inputs.sectors)
        if snapshot is not None
    )


def _citations(
    state: RunState, inputs: RiskInputs, metrics: RiskMetricSet
) -> tuple[EvidenceRef, ...]:
    refs = list(_policy_refs(inputs, metrics.assessment))
    registered = {ref.evidence_id: ref for ref in state.references}
    for metric in metrics.metrics:
        for ref in metric.evidence:
            if (
                metric.metric is RiskMetricId.BENCHMARK_VOLATILITY_SPREAD
                and ref.security_id != state.request.security_id
            ):
                continue
            refs.append(ref)
    return _check_citations(state, registered, refs)


def _check_citations(
    state: RunState,
    registered: dict[str, EvidenceRef],
    refs: list[EvidenceRef],
) -> tuple[EvidenceRef, ...]:
    revisions: dict[tuple[str, str], str] = {}
    for ref in refs:
        if registered.get(ref.evidence_id) != ref or not ref.is_admissible(
            state.manifest
        ):
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        key = (ref.source_id, ref.record_locator)
        if revisions.setdefault(key, ref.revision_id) != ref.revision_id:
            raise InferenceError(StopReason.INVALID_EVIDENCE)
    return tuple(sorted(set(refs), key=lambda ref: ref.evidence_id))


def _standard_finding(
    metrics: RiskMetricSet, refs: tuple[EvidenceRef, ...]
) -> AgentFinding:
    status = metrics.assessment.status
    return AgentFinding(
        Role.RISK,
        _STATUS[status],
        tuple(ref.evidence_id for ref in refs),
        _warnings(metrics),
        _RATIONALE[status],
        metrics.scope.cutoff,
    )


def _warnings(metrics: RiskMetricSet) -> tuple[str, ...]:
    warnings = {f"risk.{metrics.assessment.status.value}"}
    if metrics.scope.descriptive_only:
        warnings.add("archive_descriptive_only")
    warnings.update(
        f"risk.{issue.rule or 'policy'}.{issue.reason}"
        for issue in metrics.assessment.not_evaluable
    )
    warnings.update(
        f"risk.{metric.metric}.{metric.reason}"
        for metric in metrics.metrics
        if metric.reason is not None
    )
    return tuple(sorted(warnings))


def validate_risk_finding(
    candidate: RiskFinding, expected: RiskFinding
) -> RiskFinding:
    """Return the trusted result after exact validation of a proposed finding."""
    if type(candidate) is not RiskFinding or type(expected) is not RiskFinding:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    try:
        matches = (
            candidate == expected and candidate.to_json() == expected.to_json()
        )
    except (TypeError, ValueError, ArithmeticError) as error:
        raise InferenceError(StopReason.MALFORMED_RESULT) from error
    if not matches:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return expected


def prepare_risk_finding(
    state: RunState, request: RiskFindingRequest
) -> tuple[RiskFinding, ModelStep]:
    """Prepare one deterministic specialist handoff for the existing graph."""
    result = build_risk_finding(state, request)

    def invoke(timeout: int) -> AgentFinding:
        return result.finding

    return result, ModelStep(
        result.digest,
        result.finding.evidence_ids,
        0,
        state.policy.call_timeout_ms,
        invoke,
        Role.RISK,
    )
