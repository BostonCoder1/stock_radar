"""Authorize one evidence-bound Decision revision from a completed Critic review."""

from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from typing import Callable

from stock_radar.agents.decision.interpretation import (
    DecisionInterpretation,
    DecisionRevisionFeedback,
    DecisionRevisionTicket,
    interpret_decision_revision,
)
from stock_radar.agents.decision.validation import DecisionValidationStatus
from stock_radar.agents.harness.contracts import Role, RunManifest
from stock_radar.agents.harness.model import InferenceError, Model
from stock_radar.agents.harness.state import EventKind, Phase, StopReason
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from .interpretation import (
    CriticInterpretation,
    critic_finding,
    critic_reference,
    critic_scope,
    matches_critic_manifest,
)
from .review import (
    VERSION as CALCULATOR_VERSION,
    CriticReviewContext,
    CriticReviewRequest,
    CriticReviewResult,
    ReviewAvailability,
    ReviewOutcome,
    prepare_critic_review,
)
from .validation import (
    PROMPT_ID,
    VERSION as REVIEW_VERSION,
    GroundedCriticIssue,
    ValidatedCriticReview,
    challenge_options,
)

VERSION = "7c-v1"


class RevisionStatus(StrEnum):
    RETAINED = "retained"
    REVISED = "revised"
    ABSTAIN = "abstain"
    REJECTED = "rejected"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class CriticRevisionRequest:
    original: DecisionInterpretation
    critique: CriticInterpretation


@dataclass(frozen=True, slots=True)
class RevisionAudit:
    original_digest: str
    review_digest: str
    context_digest: str | None
    attempt_digest: str | None
    original_gate: StopReason
    final_gate: StopReason | None
    revision_count: int


@dataclass(frozen=True, slots=True)
class RevisionResult:
    status: RevisionStatus
    request: CriticRevisionRequest
    audit: RevisionAudit
    attempt: DecisionInterpretation | None = None
    reason: StopReason | None = None
    version: str = VERSION
    digest: str = ""

    @property
    def final(self) -> DecisionInterpretation | None:
        if self.status is RevisionStatus.RETAINED:
            return self.request.original
        return self.attempt if self.status is RevisionStatus.REVISED else None

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def _active() -> bool:
    return False


def revise_decision(
    request: CriticRevisionRequest,
    model: Model,
    *,
    ticket: DecisionRevisionTicket | None = None,
    cancelled: Callable[[], bool] = _active,
) -> RevisionResult:
    """Retain, reject, or perform one authorized revision in the existing graph."""
    try:
        context = _verified_review(request)
        disposition = _before_attempt(request, context, ticket)
        if disposition is not None:
            return disposition
        assert ticket is not None
        attempt = interpret_decision_revision(
            request.original,
            ticket,
            _feedback(request),
            model,
            cancelled=cancelled,
        )
    except InferenceError as error:
        return _result(request, RevisionStatus.REJECTED, reason=error.reason)
    return _finalize(request, attempt)


def _before_attempt(
    request: CriticRevisionRequest,
    context: CriticReviewContext | None,
    ticket: DecisionRevisionTicket | None,
) -> RevisionResult | None:
    if request.critique.review.outcome in (
        ReviewOutcome.ACCEPT,
        ReviewOutcome.ABSTAIN,
    ):
        return _result(request, RevisionStatus.RETAINED)
    if context is None or context.maximum_revisions != 1 or ticket is None:
        return _result(
            request, RevisionStatus.ABSTAIN, reason=StopReason.BUDGET_EXHAUSTED
        )
    return None


def _verified_review(
    request: CriticRevisionRequest,
) -> CriticReviewContext | None:
    original, critique = request.original, request.critique
    evidence = _prepare(original)
    review = critique.review
    _check_review_types(review)
    if (
        review.outcome is ReviewOutcome.ERROR
        or critique.preparation != evidence
        or review.preparation_digest != evidence.digest
        or review.version != REVIEW_VERSION
        or review.digest != fingerprint(asdict(replace(review, digest="")))
    ):
        raise InferenceError(review.reason or StopReason.INVALID_EVIDENCE)
    if evidence.availability is not ReviewAvailability.READY:
        _verify_restricted(critique, evidence)
        return None
    context = evidence.context
    assert context is not None
    _check_review(critique, context)
    return context


def _check_review_types(review: ValidatedCriticReview) -> None:
    if (
        type(review) is not ValidatedCriticReview
        or type(review.outcome) is not ReviewOutcome
        or type(review.issues) is not tuple
        or len(review.issues) > 4
        or any(
            type(issue) is not GroundedCriticIssue for issue in review.issues
        )
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _prepare(original: DecisionInterpretation) -> CriticReviewResult:
    result = original.execution.result
    if result.target is None:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return prepare_critic_review(
        CriticReviewRequest(result.manifest, result.target, original)
    )


def _verify_restricted(
    critique: CriticInterpretation, prepared: CriticReviewResult
) -> None:
    review, context = critique.review, prepared.context
    if (
        prepared.outcome is not ReviewOutcome.ABSTAIN
        or review.outcome is not ReviewOutcome.ABSTAIN
        or review.issues
        or critique.execution is not None
        or review.maximum_revisions
        or review.context_digest != (context.digest if context else None)
        or review.prompt_digest is not None
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _check_review(
    critique: CriticInterpretation, context: CriticReviewContext
) -> None:
    review = critique.review
    if (
        review.context_digest != context.digest
        or review.prompt_digest is None
        or review.maximum_revisions != context.maximum_revisions
        or review.reason is not None
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    _check_issues(critique, context)
    _check_execution(critique, context)


def _check_issues(
    critique: CriticInterpretation, context: CriticReviewContext
) -> None:
    review = critique.review
    if review.outcome is not ReviewOutcome.CHALLENGE:
        if review.issues or review.inconclusive != (
            review.outcome is ReviewOutcome.ABSTAIN
        ):
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        return
    options = {issue.issue_id: issue for issue in challenge_options(context)}
    keys = tuple(row.issue_id for row in review.issues)
    if (
        review.inconclusive
        or not keys
        or len(keys) > 4
        or keys != tuple(sorted(set(keys)))
        or any(options.get(row.issue_id) != row for row in review.issues)
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _check_execution(
    critique: CriticInterpretation, context: CriticReviewContext
) -> None:
    execution = critique.execution
    if execution is None or execution.artifact is None:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    run, artifact = execution.result, execution.artifact
    if (
        run.target != context.target
        or run.stop_reason is not StopReason.RETRIEVAL_ONLY
        or run.status is not Phase.ABSTAIN
        or run.proposal is not None
        or artifact.artifact_id != execution.digest
        or artifact.artifact_id
        != fingerprint(asdict(replace(artifact, artifact_id="")))
        or artifact.manifest_digest != fingerprint(asdict(run.manifest))
        or artifact.preflight_target != run.target
        or context.digest not in execution.context_ids
        or context.digest not in artifact.context_ids
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    _check_critic_finding(critique, context)


def _check_critic_finding(
    critique: CriticInterpretation, context: CriticReviewContext
) -> None:
    assert critique.execution is not None
    run = critique.execution.result
    manifest = run.manifest
    _check_critic_manifest(manifest, context)
    reference = critic_reference(
        manifest, critic_scope(manifest, context), context
    )
    expected = critic_finding(context, reference, critique.review)
    if (
        run.references != (reference,)
        or run.findings != (expected,)
        or not any(
            event.kind is EventKind.COMPLETE
            and event.role is Role.CRITIC
            and event.operation_id == "critic.interpretation"
            and event.reference_ids == expected.evidence_ids
            for event in run.trace
        )
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _check_critic_manifest(
    manifest: RunManifest, context: CriticReviewContext
) -> None:
    if (
        not matches_critic_manifest(manifest, context.manifest)
        or manifest.prompt_id != PROMPT_ID
        or manifest.calculator_version != CALCULATOR_VERSION
        or Role.CRITIC not in manifest.policy.allowed_roles
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _feedback(request: CriticRevisionRequest) -> DecisionRevisionFeedback:
    proposal = request.original.finding.proposal
    assert proposal is not None
    issues = request.critique.review.issues
    cited = {key for row in issues for key in row.issue.evidence_ids}
    return DecisionRevisionFeedback(
        canonical_json(
            {
                "original_proposal": asdict(proposal),
                "review_digest": request.critique.review.digest,
                "issues": tuple(row.reply_fields() for row in issues),
            }
        ),
        tuple(key for key in proposal.dissent if key in cited),
    )


def _finalize(
    request: CriticRevisionRequest, attempt: DecisionInterpretation
) -> RevisionResult:
    run = attempt.execution.result
    if (
        run.status is Phase.PASS
        and run.stop_reason is StopReason.GATE_PASSED
        and attempt.finding.status
        is DecisionValidationStatus.VALIDATED_ACTIONABLE
        and _revision_count(attempt) == 1
        and attempt.execution.artifact is not None
    ):
        return _result(request, RevisionStatus.REVISED, attempt=attempt)
    reason = (
        StopReason.EVIDENCE_UNAVAILABLE
        if run.stop_reason is StopReason.RETRIEVAL_ONLY
        else run.stop_reason
    )
    return _result(
        request, RevisionStatus.FAILED, attempt=attempt, reason=reason
    )


def _revision_count(attempt: DecisionInterpretation) -> int:
    return sum(
        event.kind is EventKind.CRITIC_REVISION
        and event.responds_to is not None
        for event in attempt.execution.result.trace
    )


def _result(
    request: CriticRevisionRequest,
    status: RevisionStatus,
    *,
    attempt: DecisionInterpretation | None = None,
    reason: StopReason | None = None,
) -> RevisionResult:
    final = request.original if status is RevisionStatus.RETAINED else None
    if status is RevisionStatus.REVISED:
        final = attempt
    audit = RevisionAudit(
        request.original.finding.digest,
        request.critique.review.digest,
        request.critique.review.context_digest,
        attempt.execution.digest if attempt else None,
        request.original.execution.result.stop_reason,
        final.execution.result.stop_reason if final else None,
        _revision_count(attempt) if attempt else 0,
    )
    result = RevisionResult(status, request, audit, attempt, reason)
    return replace(result, digest=fingerprint(asdict(result)))
