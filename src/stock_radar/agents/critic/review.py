"""Immutable evidence preparation for Critic review of a completed Decision."""

from dataclasses import asdict, dataclass, replace
from enum import StrEnum

from stock_radar.agents.decision.interpretation import (
    DecisionInterpretation,
    descriptive_claims,
)
from stock_radar.agents.decision.synthesis import (
    VERSION as EVIDENCE_VERSION,
    DecisionEvidenceBundle,
    DecisionReadinessResult,
    ReadinessReason,
    SpecialistEvidence,
    bundle_reference_problem,
)
from stock_radar.agents.decision import research_policy
from stock_radar.agents.decision.validation import (
    LEGACY_PROMPT_ID,
    LEGACY_VERSION as LEGACY_DECISION_VERSION,
    PROMPT_ID,
    VERSION as DECISION_VERSION,
    ClaimOption,
    DecisionClaim,
    DecisionContext,
    DecisionValidationStatus,
    Stance,
    ValidatedDecisionFinding,
    restore_decision_context,
    verify_published_proposal,
    published_explanation,
    verify_published_claims,
    verify_policy_reasoning,
)
from stock_radar.agents.harness.bundles import MemoryLimits, bundle_scope
from stock_radar.agents.harness.contracts import (
    Experiment,
    ResearchRunRequest,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.evidence import (
    EvidenceRef,
    TargetVerification,
)
from stock_radar.agents.harness.model import InferenceError
from stock_radar.agents.harness.state import (
    EventKind,
    Phase,
    RunResult,
    StepEvent,
    StopReason,
)
from stock_radar.agents.risk.contracts import RiskStatus
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

VERSION = "7a-v1"
_LIMITS = MemoryLimits()


class ReviewAvailability(StrEnum):
    READY = "ready"
    ABSTAIN = "abstain"
    ERROR = "error"


class ReviewOutcome(StrEnum):
    ACCEPT = "accept"
    CHALLENGE = "challenge"
    ABSTAIN = "abstain"
    ERROR = "error"


class ReviewCategory(StrEnum):
    CITATION = "unsupported_or_missing_citation"
    CONTRADICTION = "evidence_contradiction"
    NUMERIC = "numeric_inconsistency"
    DISSENT = "ignored_dissent"
    RISK = "risk_policy_inconsistency"
    PROVENANCE = "pit_or_provenance_violation"
    MISSING_EVIDENCE = "missing_required_evidence"


class ReviewSeverity(StrEnum):
    WARNING = "warning"
    ERROR = "error"


class ReviewIssueCode(StrEnum):
    PERMISSION_DENIED = "permission_denied"
    SCOPE_MISMATCH = "scope_mismatch"
    INVALID_ARTIFACT = "invalid_artifact"
    INVALID_FINDING = "invalid_finding"
    MISSING_DECISION = "missing_decision"
    MISSING_BUNDLE = "missing_bundle"
    MISSING_GATE = "missing_gate"
    GATE_MISMATCH = "gate_mismatch"
    REVISION_CONFLICT = "revision_conflict"
    INELIGIBLE_EVIDENCE = "ineligible_evidence"
    INVALID_CITATION = "invalid_citation"
    ALTERED_STATEMENT = "altered_statement"
    CONTRADICTORY_PROPOSAL = "contradictory_proposal"
    MISSING_SUPPORT = "missing_support"
    OMITTED_DISSENT = "omitted_dissent"
    EVIDENCE_TENSION = "evidence_tension"
    SPECIALIST_CONFLICT = "specialist_conflict"
    NON_ACTIONABLE = "non_actionable"
    RISK_NOT_PASSED = "risk_not_passed"
    CONTEXT_LIMIT = "context_limit"


_CATEGORIES = {
    ReviewIssueCode.SCOPE_MISMATCH: ReviewCategory.PROVENANCE,
    ReviewIssueCode.MISSING_DECISION: ReviewCategory.MISSING_EVIDENCE,
    ReviewIssueCode.INVALID_FINDING: ReviewCategory.PROVENANCE,
    ReviewIssueCode.CONTRADICTORY_PROPOSAL: ReviewCategory.CONTRADICTION,
    ReviewIssueCode.PERMISSION_DENIED: ReviewCategory.PROVENANCE,
    ReviewIssueCode.INVALID_ARTIFACT: ReviewCategory.PROVENANCE,
    ReviewIssueCode.MISSING_BUNDLE: ReviewCategory.MISSING_EVIDENCE,
    ReviewIssueCode.INVALID_CITATION: ReviewCategory.CITATION,
    ReviewIssueCode.GATE_MISMATCH: ReviewCategory.RISK,
    ReviewIssueCode.RISK_NOT_PASSED: ReviewCategory.RISK,
    ReviewIssueCode.MISSING_GATE: ReviewCategory.RISK,
    ReviewIssueCode.INELIGIBLE_EVIDENCE: ReviewCategory.PROVENANCE,
    ReviewIssueCode.ALTERED_STATEMENT: ReviewCategory.NUMERIC,
    ReviewIssueCode.OMITTED_DISSENT: ReviewCategory.DISSENT,
    ReviewIssueCode.MISSING_SUPPORT: ReviewCategory.MISSING_EVIDENCE,
    ReviewIssueCode.CONTEXT_LIMIT: ReviewCategory.PROVENANCE,
    ReviewIssueCode.REVISION_CONFLICT: ReviewCategory.PROVENANCE,
}


@dataclass(frozen=True, slots=True)
class ReviewIssue:
    code: ReviewIssueCode
    category: ReviewCategory
    severity: ReviewSeverity
    evidence_ids: tuple[str, ...] = ()


class _Rejected(ValueError):
    def __init__(
        self,
        code: ReviewIssueCode,
        evidence_ids: tuple[str, ...] = (),
        *,
        severity: ReviewSeverity = ReviewSeverity.ERROR,
    ) -> None:
        super().__init__(code.value)
        self.issue = ReviewIssue(
            code, _CATEGORIES[code], severity, evidence_ids
        )


@dataclass(frozen=True, slots=True)
class CriticReviewRequest:
    manifest: RunManifest
    target: TargetVerification
    decision: DecisionInterpretation | None


@dataclass(frozen=True, slots=True)
class ReviewCitation:
    alias: EvidenceRef | None
    role: Role
    source_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReviewProvenance:
    manifest_digest: str
    execution_digest: str
    readiness_digest: str
    decision_digest: str
    gate_event_id: str | None
    gate_status: Phase
    stop_reason: StopReason


@dataclass(frozen=True, slots=True)
class CriticReviewContext:
    manifest: RunManifest
    target: TargetVerification
    evidence: DecisionEvidenceBundle
    finding: ValidatedDecisionFinding
    citations: tuple[ReviewCitation, ...]
    provenance: ReviewProvenance
    maximum_revisions: int
    version: str = VERSION
    digest: str = ""

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class CriticReviewResult:
    availability: ReviewAvailability
    outcome: ReviewOutcome | None
    issues: tuple[ReviewIssue, ...]
    context: CriticReviewContext | None
    version: str = VERSION
    digest: str = ""

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def prepare_critic_review(request: CriticReviewRequest) -> CriticReviewResult:
    """Verify the existing Decision handoff without changing its gate outcome."""
    try:
        context = _assemble(request)
        result = _availability(context)
    except _Rejected as error:
        if error.issue.severity is ReviewSeverity.WARNING:
            result = CriticReviewResult(
                ReviewAvailability.ABSTAIN,
                ReviewOutcome.ABSTAIN,
                (error.issue,),
                None,
            )
        else:
            result = CriticReviewResult(
                ReviewAvailability.ERROR,
                ReviewOutcome.ERROR,
                (error.issue,),
                None,
            )
    return replace(result, digest=fingerprint(asdict(result)))


def _assemble(request: CriticReviewRequest) -> CriticReviewContext:
    decision = _decision(request)
    run = decision.execution.result
    manifest_digest = fingerprint(asdict(request.manifest))
    _artifact(decision, manifest_digest)
    bundle, ready = _bundle(decision, manifest_digest)
    gate = _gate(run, decision.finding, bundle)
    _verify_context_trace(decision, bundle, gate)
    citations = _validated_citations(decision, ready)
    provenance = _provenance(decision, ready, manifest_digest, gate)
    return _bounded(
        CriticReviewContext(
            request.manifest,
            request.target,
            bundle,
            decision.finding,
            citations,
            provenance,
            _revision_allowance(run, gate),
        )
    )


def _validated_citations(
    decision: DecisionInterpretation, ready: DecisionReadinessResult
) -> tuple[ReviewCitation, ...]:
    run, finding = decision.execution.result, decision.finding
    citations = _citations(run, ready, finding)
    explanation = finding.explanation
    if explanation is not None and explanation != published_explanation(
        run, finding, decision.readiness
    ):
        raise _Rejected(ReviewIssueCode.CONTRADICTORY_PROPOSAL)
    return citations


def _provenance(
    decision: DecisionInterpretation,
    ready: DecisionReadinessResult,
    manifest_digest: str,
    gate: StepEvent | None,
) -> ReviewProvenance:
    run = decision.execution.result
    return ReviewProvenance(
        manifest_digest,
        decision.execution.digest,
        ready.digest,
        decision.finding.digest,
        gate.event_id if gate else None,
        run.status,
        run.stop_reason,
    )


def _decision(request: CriticReviewRequest) -> DecisionInterpretation:
    _check_request(request)
    manifest, decision = request.manifest, request.decision
    _authorize(manifest)
    if decision is None:
        raise _Rejected(
            ReviewIssueCode.MISSING_DECISION,
            severity=ReviewSeverity.WARNING,
        )
    if type(decision) is not DecisionInterpretation:
        raise _Rejected(ReviewIssueCode.INVALID_FINDING)
    run = decision.execution.result
    if (run.manifest, run.target) != (manifest, request.target):
        raise _Rejected(ReviewIssueCode.SCOPE_MISMATCH)
    return decision


def _check_request(request: CriticReviewRequest) -> None:
    if (
        type(request) is not CriticReviewRequest
        or type(request.manifest) is not RunManifest
        or type(request.target) is not TargetVerification
    ):
        raise _Rejected(ReviewIssueCode.SCOPE_MISMATCH)


def _authorize(manifest: RunManifest) -> None:
    request = manifest.request
    if Role.CRITIC not in manifest.policy.allowed_roles or (
        isinstance(request, ResearchRunRequest)
        and request.experiment_id is not Experiment.E4
    ):
        raise _Rejected(ReviewIssueCode.PERMISSION_DENIED)


def _artifact(decision: DecisionInterpretation, manifest_digest: str) -> None:
    execution = decision.execution
    artifact, run = execution.artifact, execution.result
    if artifact is None or (
        artifact.artifact_id != execution.digest
        or artifact.artifact_id
        != fingerprint(asdict(replace(artifact, artifact_id="")))
        or artifact.manifest_digest != manifest_digest
        or artifact.scope != bundle_scope(run.manifest)
        or artifact.preflight_target != run.target
        or (artifact.status, artifact.reason) != (run.status, run.stop_reason)
    ):
        raise _Rejected(ReviewIssueCode.INVALID_ARTIFACT)


def _verify_context_trace(
    decision: DecisionInterpretation,
    bundle: DecisionEvidenceBundle,
    gate: StepEvent | None,
) -> None:
    execution = decision.execution
    if gate is None and not execution.result.references:
        return
    artifact = execution.artifact
    assert artifact is not None
    if (
        bundle.digest not in execution.context_ids
        or bundle.digest not in artifact.context_ids
    ):
        raise _Rejected(ReviewIssueCode.INVALID_ARTIFACT)
    if gate is not None and not any(
        (row.sequence, row.kind, row.event_ref)
        == (gate.sequence, gate.kind, fingerprint(gate.event_id))
        for row in artifact.trace
    ):
        raise _Rejected(ReviewIssueCode.INVALID_ARTIFACT)


def _bundle(
    decision: DecisionInterpretation, manifest_digest: str
) -> tuple[DecisionEvidenceBundle, DecisionReadinessResult]:
    ready, finding = decision.readiness, decision.finding
    if ready is None or ready.bundle is None:
        severity = (
            ReviewSeverity.ERROR
            if finding.status is DecisionValidationStatus.ERROR
            else ReviewSeverity.WARNING
        )
        raise _Rejected(
            ReviewIssueCode.MISSING_BUNDLE,
            severity=severity,
        )
    bundle = ready.bundle
    _check_products(decision, ready, bundle, manifest_digest)
    problem = bundle_reference_problem(bundle)
    if problem is not None:
        raise _Rejected(_reference_error(problem))
    _check_specialists(bundle, decision.execution.result.manifest)
    return bundle, ready


def _check_products(
    decision: DecisionInterpretation,
    ready: DecisionReadinessResult,
    bundle: DecisionEvidenceBundle,
    manifest_digest: str,
) -> None:
    finding, run = decision.finding, decision.execution.result
    if (
        bundle.scope != bundle_scope(run.manifest)
        or bundle.manifest_digest != manifest_digest
        or bundle.target != run.target
        or finding.context_digest != bundle.digest
        or finding.readiness_digest != ready.digest
    ):
        raise _Rejected(ReviewIssueCode.SCOPE_MISMATCH)
    if (
        finding.version
        not in (
            DECISION_VERSION,
            LEGACY_DECISION_VERSION,
            research_policy.VERSION,
        )
        or bundle.version != EVIDENCE_VERSION
        or ready.version != EVIDENCE_VERSION
        or bundle.digest != fingerprint(asdict(replace(bundle, digest="")))
        or finding.digest != fingerprint(asdict(replace(finding, digest="")))
        or ready.digest != fingerprint(asdict(replace(ready, digest="")))
    ):
        raise _Rejected(ReviewIssueCode.INVALID_FINDING)


def _reference_error(problem: ReadinessReason) -> ReviewIssueCode:
    if problem is ReadinessReason.REVISION_CONFLICT:
        return ReviewIssueCode.REVISION_CONFLICT
    if problem is ReadinessReason.CONTEXT_LIMIT:
        return ReviewIssueCode.CONTEXT_LIMIT
    return ReviewIssueCode.INELIGIBLE_EVIDENCE


def _check_specialists(
    bundle: DecisionEvidenceBundle, manifest: RunManifest
) -> None:
    seen = set()
    for row in bundle.specialists:
        upstream = row.manifest
        if (
            row.role in seen
            or row.role not in upstream.policy.allowed_roles
            or replace(upstream.request, run_id=manifest.request.run_id)
            != manifest.request
            or upstream.dataset_digest != manifest.dataset_digest
            or upstream.strategy_digest != manifest.strategy_digest
            or (upstream.schema_version, upstream.code_version)
            != (manifest.schema_version, manifest.code_version)
        ):
            raise _Rejected(ReviewIssueCode.SCOPE_MISMATCH)
        seen.add(row.role)
        if row.finding is not None:
            _check_upstream_claim(row, bundle)


def _check_upstream_claim(
    row: SpecialistEvidence, bundle: DecisionEvidenceBundle
) -> None:
    finding = row.finding
    assert finding is not None
    if finding.role is not row.role or finding.as_of != bundle.scope.cutoff:
        raise _Rejected(ReviewIssueCode.SCOPE_MISMATCH)
    refs = {ref.evidence_id: ref for ref in row.references}
    if len(refs) != len(row.references):
        raise _Rejected(ReviewIssueCode.INVALID_CITATION)
    for citation in finding.evidence_ids:
        ref = refs.get(citation)
        if ref is None or not ref.is_admissible(row.manifest):
            raise _Rejected(
                ReviewIssueCode.INVALID_CITATION,
                (citation,),
            )


def _gate(
    run: RunResult,
    finding: ValidatedDecisionFinding,
    bundle: DecisionEvidenceBundle,
) -> StepEvent | None:
    if finding.status is not DecisionValidationStatus.VALIDATED_ACTIONABLE:
        if (
            run.status is Phase.PASS
            or finding.proposal is not None
            or run.proposal is not None
        ):
            raise _Rejected(ReviewIssueCode.GATE_MISMATCH)
        return None
    return _actionable_gate(run, finding, bundle)


def _actionable_gate(
    run: RunResult,
    finding: ValidatedDecisionFinding,
    bundle: DecisionEvidenceBundle,
) -> StepEvent:
    if (
        bundle.risk_assessment is None
        or bundle.risk_assessment.status is not RiskStatus.PASS
    ):
        raise _Rejected(ReviewIssueCode.RISK_NOT_PASSED)
    if (
        bundle.scope.descriptive_only
        or run.status is not Phase.PASS
        or finding.proposal is None
    ):
        raise _Rejected(ReviewIssueCode.MISSING_GATE)
    if (
        run.stop_reason is not StopReason.GATE_PASSED
        or run.proposal != finding.proposal
    ):
        raise _Rejected(ReviewIssueCode.GATE_MISMATCH)
    return _gate_event(run, finding.proposal.evidence_ids)


def _gate_event(run: RunResult, evidence_ids: tuple[str, ...]) -> StepEvent:
    gates = tuple(
        event for event in run.trace if event.kind is EventKind.GATE_PASS
    )
    if len(gates) != 1 or run.trace[-1] != gates[0]:
        raise _Rejected(ReviewIssueCode.MISSING_GATE)
    complete = run.trace[-2] if len(run.trace) >= 2 else None
    if (
        gates[0].reference_ids != evidence_ids
        or complete is None
        or complete.kind is not EventKind.COMPLETE
        or complete.role is not Role.DECISION
        or complete.reference_ids != evidence_ids
    ):
        raise _Rejected(ReviewIssueCode.GATE_MISMATCH)
    return gates[0]


def _citations(
    run: RunResult,
    ready: DecisionReadinessResult,
    finding: ValidatedDecisionFinding,
) -> tuple[ReviewCitation, ...]:
    if finding.status is DecisionValidationStatus.VALIDATED_DESCRIPTIVE:
        return _descriptive_citations(run, ready, finding)
    if finding.proposal is None and not finding.claims:
        return ()
    if (
        run.manifest.prompt_id
        not in (PROMPT_ID, LEGACY_PROMPT_ID, research_policy.PROMPT_ID)
        or finding.prompt_digest is None
    ):
        raise _Rejected(ReviewIssueCode.SCOPE_MISMATCH)
    try:
        context = restore_decision_context(run.manifest, run.target, ready)
        verify_policy_reasoning(context, finding)
    except InferenceError as error:
        raise _Rejected(ReviewIssueCode.INELIGIBLE_EVIDENCE) from error
    citations = _alias_citations(run, context, finding)
    if finding.proposal is not None:
        _check_published(context, finding)
    else:
        _check_abstention(context, finding)
    return citations


def _alias_citations(
    run: RunResult, context: DecisionContext, finding: ValidatedDecisionFinding
) -> tuple[ReviewCitation, ...]:
    aliases = tuple(option.citation for option in context.options)
    ids = tuple(ref.evidence_id for ref in aliases)
    if (
        run.references != aliases
        or len(run.findings) != 1
        or run.findings[0].role is not Role.DECISION
        or run.findings[0].evidence_ids != ids
        or run.findings[0].as_of != context.bundle.scope.cutoff
    ):
        raise _Rejected(ReviewIssueCode.INVALID_CITATION)
    if len(finding.claims) != len(ids) or set(ids) != {
        claim.citation_id for claim in finding.claims
    }:
        raise _Rejected(ReviewIssueCode.INVALID_CITATION)
    claims = {claim.citation_id: claim for claim in finding.claims}
    return tuple(
        _check_claim(option, claims[option.citation.evidence_id])
        for option in context.options
    )


def _check_claim(option: ClaimOption, claim: DecisionClaim) -> ReviewCitation:
    evidence_ids = (option.citation.evidence_id,)
    if claim.role is not option.role or claim.source_ids != option.source_ids:
        raise _Rejected(
            ReviewIssueCode.INVALID_CITATION,
            evidence_ids,
        )
    if claim.text != option.text:
        raise _Rejected(
            ReviewIssueCode.ALTERED_STATEMENT,
            evidence_ids,
        )
    return ReviewCitation(option.citation, claim.role, claim.source_ids)


def _check_published(
    context: DecisionContext, finding: ValidatedDecisionFinding
) -> None:
    proposal = finding.proposal
    assert proposal is not None
    dissent = tuple(
        row.citation_id
        for row in finding.claims
        if row.stance is Stance.DISSENT
    )
    if proposal.dissent != dissent:
        raise _Rejected(ReviewIssueCode.OMITTED_DISSENT, dissent)
    if not any(
        row.stance is Stance.SUPPORT
        and row.role in (Role.FUNDAMENTAL, Role.TECHNICAL)
        for row in finding.claims
    ):
        raise _Rejected(ReviewIssueCode.MISSING_SUPPORT)
    try:
        verify_published_proposal(context, finding.claims, proposal)
    except InferenceError as error:
        raise _Rejected(ReviewIssueCode.CONTRADICTORY_PROPOSAL) from error


def _check_abstention(
    context: DecisionContext, finding: ValidatedDecisionFinding
) -> None:
    try:
        verify_published_claims(context, finding.claims)
    except InferenceError as error:
        raise _Rejected(ReviewIssueCode.CONTRADICTORY_PROPOSAL) from error


def _descriptive_citations(
    run: RunResult,
    ready: DecisionReadinessResult,
    finding: ValidatedDecisionFinding,
) -> tuple[ReviewCitation, ...]:
    bundle = ready.bundle
    assert bundle is not None
    if not bundle.scope.descriptive_only or run.references:
        raise _Rejected(ReviewIssueCode.SCOPE_MISMATCH)
    expected = descriptive_claims(ready)
    if finding.claims != expected:
        raise _Rejected(ReviewIssueCode.INVALID_CITATION)
    return tuple(
        ReviewCitation(None, claim.role, claim.source_ids)
        for claim in expected
    )


def _revision_allowance(run: RunResult, gate: StepEvent | None) -> int:
    if gate is None or run.descriptive_only:
        return 0
    used = sum(event.kind is EventKind.CRITIC_REVISION for event in run.trace)
    return max(0, run.manifest.policy.max_critic_revisions - used)


def _bounded(context: CriticReviewContext) -> CriticReviewContext:
    context = replace(context, digest=fingerprint(asdict(context)))
    if len(context.to_json().encode("utf-8")) > _LIMITS.artifact_bytes:
        raise _Rejected(ReviewIssueCode.CONTEXT_LIMIT)
    return context


def _availability(context: CriticReviewContext) -> CriticReviewResult:
    if context.finding.status is DecisionValidationStatus.VALIDATED_ACTIONABLE:
        return CriticReviewResult(ReviewAvailability.READY, None, (), context)
    if context.finding.status is DecisionValidationStatus.ERROR:
        issue = ReviewIssue(
            ReviewIssueCode.INVALID_FINDING,
            ReviewCategory.PROVENANCE,
            ReviewSeverity.ERROR,
        )
        return CriticReviewResult(
            ReviewAvailability.ERROR, ReviewOutcome.ERROR, (issue,), context
        )
    issue = _non_actionable_issue(context)
    return CriticReviewResult(
        ReviewAvailability.ABSTAIN, ReviewOutcome.ABSTAIN, (issue,), context
    )


def _non_actionable_issue(context: CriticReviewContext) -> ReviewIssue:
    risk = context.evidence.risk_assessment
    if risk is not None and risk.status in (
        RiskStatus.VETO,
        RiskStatus.ABSTAIN,
    ):
        return ReviewIssue(
            ReviewIssueCode.RISK_NOT_PASSED,
            ReviewCategory.RISK,
            ReviewSeverity.WARNING,
        )
    return ReviewIssue(
        ReviewIssueCode.NON_ACTIONABLE,
        ReviewCategory.MISSING_EVIDENCE,
        ReviewSeverity.WARNING,
    )
