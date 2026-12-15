"""Deterministic validation of evidence-scoped Decision proposals."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import StrEnum
import re

from stock_radar.agents.harness.bundles import bundle_scope
from stock_radar.agents.harness.contracts import Role, RunManifest
from stock_radar.agents.harness.evidence import (
    Action,
    PORTFOLIO_VERSION,
    PositionOrder,
    REDUCTIONS,
    DecisionProposal,
    EvidenceRef,
    FindingStatus,
    IdentityStatus,
    PitStatus,
    TargetVerification,
)
from stock_radar.agents.harness.model import InferenceError, strict_json
from stock_radar.agents.harness.state import RunResult, RunState, StopReason
from stock_radar.agents.risk.contracts import RiskRule, RiskStatus
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from . import research_policy
from .explanation import DecisionExplanation, ExplanationEvidence, explain
from .synthesis import (
    DecisionEvidenceBundle,
    DecisionReadiness,
    DecisionReadinessResult,
    SpecialistEvidence,
)

PROMPT_ID = "decision-6b-v2"
LEGACY_PROMPT_ID = "decision-6b-v1"
VERSION = "6c-v2"
LEGACY_VERSION = "6c-v1"
_REQUIRED = frozenset({Role.FUNDAMENTAL, Role.TECHNICAL, Role.RISK})


class DecisionValidationStatus(StrEnum):
    VALIDATED_ACTIONABLE = "validated_actionable"
    VALIDATED_DESCRIPTIVE = "validated_descriptive"
    BLOCKED = "blocked"
    ABSTAIN = "abstain"
    ERROR = "error"


class Stance(StrEnum):
    SUPPORT = "support"
    DISSENT = "dissent"
    CONTEXT = "context"


@dataclass(frozen=True, slots=True)
class DecisionScope:
    run: str
    security: str | None
    issuer_cik: str | None
    manifest: str
    context: str
    model: str
    prompt: str
    risk_policy: str


@dataclass(frozen=True, slots=True)
class ClaimOption:
    citation: EvidenceRef
    role: Role
    text: str
    source_ids: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DecisionContext:
    scope: DecisionScope
    bundle: DecisionEvidenceBundle
    options: tuple[ClaimOption, ...]
    missing: tuple[str, ...]
    checks: tuple[str, ...]
    portfolio: bool = False


@dataclass(frozen=True, slots=True)
class DecisionClaim:
    citation_id: str
    role: Role
    stance: Stance
    text: str
    source_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ValidatedDecisionFinding:
    status: DecisionValidationStatus
    readiness_digest: str
    proposal: DecisionProposal | None = None
    claims: tuple[DecisionClaim, ...] = ()
    reason: StopReason | None = None
    context_digest: str | None = None
    prompt_digest: str | None = None
    limitations: tuple[str, ...] = ()
    version: str = VERSION
    digest: str = ""
    explanation: DecisionExplanation | None = None
    model_reason: str | None = None

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class ResearchDecisionFinding(ValidatedDecisionFinding):
    """Extra research fields exist only on the opt-in policy's artifacts."""

    reasoning: research_policy.ResearchReasoning | None = None


def build_context(
    state: RunState, ready: DecisionReadinessResult
) -> DecisionContext:
    return restore_decision_context(state.manifest, state.target, ready)


def restore_decision_context(
    manifest: RunManifest,
    target: TargetVerification | None,
    ready: DecisionReadinessResult,
) -> DecisionContext:
    """Rebuild the exact 6C options from a trusted, possibly completed run."""
    bundle = ready.bundle
    digest = fingerprint(asdict(manifest))
    if (
        bundle is None
        or ready.status is not DecisionReadiness.READY
        or bundle.scope != bundle_scope(manifest)
        or bundle.manifest_digest != digest
        or bundle.target != target
        or bundle.digest != fingerprint(asdict(replace(bundle, digest="")))
        or ready.digest != fingerprint(asdict(replace(ready, digest="")))
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return _context(manifest, ready, bundle, _scope(manifest, bundle))


def _scope(
    manifest: RunManifest, bundle: DecisionEvidenceBundle
) -> DecisionScope:
    return DecisionScope(
        manifest.request.run_id,
        bundle.target.security_id,
        bundle.target.issuer_cik,
        bundle.manifest_digest,
        bundle.digest,
        manifest.model_id,
        manifest.prompt_id,
        _authorize_historical(bundle),
    )


def _authorize_historical(bundle: DecisionEvidenceBundle) -> str:
    assessment = bundle.risk_assessment
    if (
        bundle.scope.descriptive_only
        or bundle.scope.cutoff is None
        or assessment is None
        or assessment.status is not RiskStatus.PASS
        or assessment.security_id != bundle.target.security_id
        or assessment.certification is None
        or assessment.violations
        or assessment.not_evaluable
        or set(assessment.checks) != set(RiskRule)
    ):
        raise InferenceError(StopReason.GATE_VETO)
    return assessment.certification.policy_digest


def _context(
    manifest: RunManifest,
    ready: DecisionReadinessResult,
    bundle: DecisionEvidenceBundle,
    scope: DecisionScope,
) -> DecisionContext:
    assessment = bundle.risk_assessment
    assert assessment is not None
    order = assessment.position_order
    options = tuple(
        _option(manifest, scope, bundle.target, row, order)
        for row in bundle.specialists
        if row.finding is not None
        and row.finding.status is FindingStatus.AVAILABLE
    )
    if not _REQUIRED <= {option.role for option in options}:
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)
    return DecisionContext(
        scope,
        bundle,
        options,
        tuple(reason.value for reason in ready.reasons),
        tuple(sorted(check.value for check in assessment.checks)),
        manifest.schema_version == PORTFOLIO_VERSION,
    )


def _option(
    manifest: RunManifest,
    scope: DecisionScope,
    target: TargetVerification,
    row: SpecialistEvidence,
    order: PositionOrder | None,
) -> ClaimOption:
    finding = row.finding
    assert finding is not None
    alias = _alias(manifest, scope, target, row)
    if row.role is Role.RISK and order is not None:
        alias = replace(
            alias, evidence_id=order.citation_id(alias.revision_id)
        )
    ids = tuple(sorted({ref.evidence_id for ref in row.references}))
    return ClaimOption(
        alias, row.role, finding.rationale, ids, finding.warnings
    )


def _alias(
    manifest: RunManifest,
    scope: DecisionScope,
    target: TargetVerification,
    row: SpecialistEvidence,
) -> EvidenceRef:
    cutoff = bundle_scope(manifest).cutoff
    if cutoff is None or not row.references:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    times = []
    for ref in row.references:
        if (
            ref.identity_status is not IdentityStatus.VERIFIED
            or not ref.revision_verified
            or ref.pit_status is not PitStatus.PIT_ELIGIBLE
            or ref.known_at is None
            or ref.known_at > cutoff
        ):
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        times.append(ref.known_at)
    return _derived_alias(manifest, scope, target, row.role, max(times))


def _derived_alias(
    manifest: RunManifest,
    scope: DecisionScope,
    target: TargetVerification,
    role: Role,
    known_at: datetime,
) -> EvidenceRef:
    return EvidenceRef(
        fingerprint((asdict(scope), role)),
        "decision_context",
        scope.context,
        role.value,
        manifest.dataset_manifest_id,
        manifest.dataset_digest,
        manifest.policy.policy_id,
        manifest.policy.version,
        target.security_id,
        target.issuer_cik,
        True,
        target.identity_status,
        PitStatus.PIT_ELIGIBLE,
        known_at,
    )


def permitted_actions(context: DecisionContext) -> tuple[Action, ...]:
    if context.scope.prompt == research_policy.PROMPT_ID:
        return research_policy.actions(context)
    assessment = context.bundle.risk_assessment
    assert assessment is not None
    if context.portfolio:
        hold = (
            (Action.HOLD,) if assessment.current_position is not None else ()
        )
        trade = (
            (assessment.position_order.action,)
            if assessment.position_order
            else ()
        )
        return (*trade, Action.AVOID, Action.ABSTAIN)
    if assessment.quantity is not None and assessment.quantity > 0:
        return (Action.BUY, Action.HOLD, Action.AVOID, Action.ABSTAIN)
    return (Action.HOLD, Action.AVOID, Action.ABSTAIN)


def validate_decision(
    reply: str,
    context: DecisionContext,
    readiness_digest: str,
    prompt_digest: str,
) -> ValidatedDecisionFinding:
    """Validate a reply against the trusted, live-run Decision context."""
    _authorize_historical(context.bundle)
    research_data = None
    if context.scope.prompt == research_policy.PROMPT_ID:
        reply, research_data = research_policy.parse_reply(reply)
        research_policy.validate_context_fields(research_data, context)
    action, claims, reason = _reply(reply, context)
    status = DecisionValidationStatus.ABSTAIN
    proposal = None
    if action is not Action.ABSTAIN:
        proposal = _proposal(action, claims, context)
        status = DecisionValidationStatus.VALIDATED_ACTIONABLE
    result = ValidatedDecisionFinding(
        status,
        readiness_digest,
        proposal,
        claims,
        context_digest=context.scope.context,
        prompt_digest=prompt_digest,
        limitations=context.missing,
        version=(
            VERSION if context.scope.prompt == PROMPT_ID else LEGACY_VERSION
        ),
        model_reason=reason,
    )
    if research_data is not None:
        result = ResearchDecisionFinding(
            status,
            readiness_digest,
            proposal,
            claims,
            context_digest=context.scope.context,
            prompt_digest=prompt_digest,
            limitations=context.missing,
            version=research_policy.VERSION,
            model_reason=reason,
            reasoning=research_policy.reasoning(
                research_data, context, claims
            ),
        )
    return seal_finding(result)


def _reply(
    reply: str, context: DecisionContext
) -> tuple[Action, tuple[DecisionClaim, ...], str | None]:
    if context.scope.prompt in (PROMPT_ID, research_policy.PROMPT_ID):
        action, raw_claims, reason = _parse_compact_reply(
            reply,
            permitted_actions(context),
            research=context.scope.prompt == research_policy.PROMPT_ID,
        )
        return action, _compact_claims(raw_claims, context.options), reason
    action, claims = parse_scoped_reply(
        reply,
        asdict(context.scope),
        context.missing,
        context.checks,
        permitted_actions(context),
    )
    return action, _claims(claims, context.options), None


def _parse_compact_reply(
    reply: str, actions: tuple[Action, ...], *, research: bool = False
) -> tuple[Action, object, str]:
    data = strict_json(reply)
    if type(data) is not dict or data.keys() != {"action", "reason", "claims"}:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    label, reason = data["action"], data["reason"]
    if type(label) is not str or label not in actions:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    if (
        not (
            isinstance(reason, str)
            and bool(reason.strip())
            and 1 <= len(reason) <= 300
        )
        if research
        else not _concise_reason(reason)
    ):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    return Action(label), data["claims"], reason


def _concise_reason(value: object) -> bool:
    if (
        type(value) is not str
        or not value.strip()
        or len(value) > 300
        or "\n" in value
    ):
        return False
    sentences = re.split(r"(?<=[.!?])\s+", value.strip())
    return 1 <= len(sentences) <= 2 and all(row.strip() for row in sentences)


def _compact_claims(
    data: object, options: tuple[ClaimOption, ...]
) -> tuple[DecisionClaim, ...]:
    if type(data) is not list or len(data) != len(options):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    remaining = {option.citation.evidence_id: option for option in options}
    claims = []
    for item in data:
        if type(item) is not dict or item.keys() != {"id", "stance"}:
            raise InferenceError(StopReason.MALFORMED_RESULT)
        key = item["id"]
        option = remaining.pop(key, None) if type(key) is str else None
        if option is None:
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        claims.append(_claim(option, item["stance"]))
    if remaining:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return tuple(sorted(claims, key=lambda claim: claim.role))


def parse_scoped_reply(
    reply: str,
    scope: dict[str, object],
    missing: tuple[str, ...],
    checks: tuple[str, ...],
    actions: tuple[Action, ...],
) -> tuple[Action, object]:
    """Validate shared proposal identity before inspecting role-specific claims."""
    data = strict_json(reply)
    if type(data) is not dict or data.keys() != {
        "scope",
        "missing",
        "checks",
        "action",
        "claims",
    }:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    if (data["scope"], data["missing"], data["checks"]) != (
        scope,
        list(missing),
        list(checks),
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    label = data["action"]
    if type(label) is not str or label not in actions:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return Action(label), data["claims"]


def _claims(
    data: object, options: tuple[ClaimOption, ...]
) -> tuple[DecisionClaim, ...]:
    if type(data) is not list or len(data) != len(options):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    remaining = {option.citation.evidence_id: option for option in options}
    claims = []
    for item in data:
        if type(item) is not dict or item.keys() != {"id", "text", "stance"}:
            raise InferenceError(StopReason.MALFORMED_RESULT)
        key = item["id"]
        option = remaining.pop(key, None) if type(key) is str else None
        if option is None or item["text"] != option.text:
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        claims.append(_claim(option, item["stance"]))
    return tuple(sorted(claims, key=lambda claim: claim.role))


def _claim(option: ClaimOption, stance: object) -> DecisionClaim:
    return DecisionClaim(
        option.citation.evidence_id,
        option.role,
        _stance(stance, option),
        option.text,
        option.source_ids,
    )


def _stance(value: object, option: ClaimOption) -> Stance:
    if type(value) is not str or value not in tuple(Stance):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    stance = Stance(value)
    if option.role is Role.RISK and stance is not Stance.CONTEXT:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    if stance is Stance.SUPPORT and any(
        "conflict" in warning for warning in option.warnings
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return stance


def verify_published_proposal(
    context: DecisionContext,
    claims: tuple[DecisionClaim, ...],
    proposal: DecisionProposal,
) -> None:
    """Recheck a completed proposal against the same exact Decision options."""
    verify_published_claims(context, claims)
    if (
        proposal.action not in permitted_actions(context)
        or proposal.action is Action.ABSTAIN
        or proposal != _proposal(proposal.action, claims, context)
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def verify_published_claims(
    context: DecisionContext, claims: tuple[DecisionClaim, ...]
) -> None:
    options = {option.role: option for option in context.options}
    if (
        len(claims) != len(options)
        or {claim.role for claim in claims} != options.keys()
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    for claim in claims:
        if type(claim.stance) is not Stance or claim != _claim(
            options[claim.role], claim.stance.value
        ):
            raise InferenceError(StopReason.INVALID_EVIDENCE)


def _proposal(
    action: Action, claims: tuple[DecisionClaim, ...], context: DecisionContext
) -> DecisionProposal:
    if not any(
        row.stance is Stance.SUPPORT
        and row.role in (Role.FUNDAMENTAL, Role.TECHNICAL)
        for row in claims
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    support = ", ".join(
        row.role.value for row in claims if row.stance is Stance.SUPPORT
    )
    return DecisionProposal(
        action,
        f"Supporting specialist evidence: {support}. See the linked statements.",
        tuple(option.citation.evidence_id for option in context.options),
        "The selected evidence does not establish future performance.",
        tuple(
            row.citation_id for row in claims if row.stance is Stance.DISSENT
        ),
        context.missing,
        _position_order(action, context),
    )


def _position_order(
    action: Action, context: DecisionContext
) -> PositionOrder | None:
    if not context.portfolio or action not in (
        *REDUCTIONS,
        Action.BUY,
        Action.HOLD,
    ):
        return None
    assessment = context.bundle.risk_assessment
    order = assessment.position_order if assessment else None
    sources = _risk_sources(context)
    if (
        order is None
        or order.action is not action
        or not order.valid()
        or order.reference not in sources
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return order


def _risk_sources(context: DecisionContext) -> set[EvidenceRef]:
    return {
        ref
        for row in context.bundle.specialists
        if row.role is Role.RISK
        for ref in row.references
    }


def seal_finding(result: ValidatedDecisionFinding) -> ValidatedDecisionFinding:
    return replace(result, digest=fingerprint(asdict(result)))


def published_explanation(
    run: RunResult,
    finding: ValidatedDecisionFinding,
    readiness: DecisionReadinessResult | None,
) -> DecisionExplanation:
    bundle = readiness.bundle if readiness else None
    evidence = tuple(
        ExplanationEvidence(
            row.role, row.text, row.source_ids, row.stance.value
        )
        for row in finding.claims
    )
    limitations = finding.limitations
    if run.proposal is None:
        limitations = (*limitations, (finding.reason or run.stop_reason).value)
    explanation = explain(
        run,
        bundle.risk_assessment if bundle else None,
        evidence,
        limitations,
        finding.status.value,
    )
    if finding.model_reason:
        explanation = replace(explanation, primary_reason=finding.model_reason)
    return explanation


def verify_policy_reasoning(
    context: DecisionContext, finding: ValidatedDecisionFinding
) -> None:
    """Bind opt-in reasoning to the same claims when a Critic rereads it."""
    if context.scope.prompt != research_policy.PROMPT_ID:
        if finding.version == research_policy.VERSION:
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        return
    if (
        not isinstance(finding, ResearchDecisionFinding)
        or finding.reasoning is None
        or finding.version != research_policy.VERSION
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    if (
        research_policy.reasoning(
            {
                k: list(v) if isinstance(v, tuple) else v
                for k, v in asdict(finding.reasoning).items()
            },
            context,
            finding.claims,
        )
        != finding.reasoning
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
