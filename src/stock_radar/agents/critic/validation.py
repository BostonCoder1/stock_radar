"""Ground Critic replies in exact statements and verified review issues."""

from dataclasses import asdict, dataclass, replace
from enum import StrEnum

from stock_radar.agents.decision.validation import DecisionClaim, Stance
from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.model import InferenceError, strict_json
from stock_radar.agents.harness.state import StopReason
from stock_radar.agents.tools.contracts import canonical_json, fingerprint

from .review import (
    CriticReviewContext,
    ReviewCategory,
    ReviewIssue,
    ReviewIssueCode,
    ReviewOutcome,
    ReviewSeverity,
)

PROMPT_ID = "critic-7b-v1"
VERSION = "7b-v1"


class CorrectionCategory(StrEnum):
    EXPLAIN_DISSENT = "explain_dissent"
    CLARIFY_CONFLICT = "clarify_conflict"


@dataclass(frozen=True, slots=True)
class GroundedCriticIssue:
    issue_id: str
    issue: ReviewIssue
    statement: str
    sources: tuple[DecisionClaim, ...]
    justification: str
    correction: CorrectionCategory

    def reply_fields(self) -> dict[str, object]:
        return {
            "id": self.issue_id,
            "code": self.issue.code,
            "severity": self.issue.severity,
            "statement": self.statement,
            "sources": [
                {"id": source.citation_id, "text": source.text}
                for source in self.sources
            ],
            "justification": self.justification,
            "correction": self.correction,
        }


@dataclass(frozen=True, slots=True)
class CriticScope:
    run: str
    security: str
    issuer_cik: str | None
    manifest: str
    context: str
    decision_run: str
    decision_digest: str
    gate_event: str
    model: str
    prompt: str


@dataclass(frozen=True, slots=True)
class ValidatedCriticReview:
    outcome: ReviewOutcome
    preparation_digest: str
    context_digest: str | None = None
    prompt_digest: str | None = None
    issues: tuple[GroundedCriticIssue, ...] = ()
    inconclusive: bool = False
    reason: StopReason | None = None
    maximum_revisions: int = 0
    version: str = VERSION
    digest: str = ""

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def challenge_options(
    context: CriticReviewContext,
) -> tuple[GroundedCriticIssue, ...]:
    """Offer only documented evidence tension and specialist conflict warnings."""
    claims = context.finding.claims
    warnings = {
        row.role: row.finding.warnings
        for row in context.evidence.specialists
        if row.finding is not None
    }
    support = _first_support(claims)
    options = tuple(
        item
        for claim in claims
        if claim.role is not Role.RISK
        for item in _challenge(
            context, claim, support, warnings.get(claim.role, ())
        )
    )
    return tuple(sorted(options, key=lambda item: item.issue_id))


def _first_support(claims: tuple[DecisionClaim, ...]) -> DecisionClaim | None:
    return next(
        (
            row
            for row in claims
            if row.stance is Stance.SUPPORT
            and row.role in (Role.FUNDAMENTAL, Role.TECHNICAL)
        ),
        None,
    )


def _challenge(
    context: CriticReviewContext,
    claim: DecisionClaim,
    support: DecisionClaim | None,
    warnings: tuple[str, ...],
) -> tuple[GroundedCriticIssue, ...]:
    if claim.stance is Stance.DISSENT and support is not None:
        item = _issue(
            context,
            ReviewIssueCode.EVIDENCE_TENSION,
            (support, claim),
            "The cited specialists have opposing recorded stances. Explain how the dissent affects the proposal.",
            CorrectionCategory.EXPLAIN_DISSENT,
        )
        return (item,)
    if any("conflict" in warning for warning in warnings):
        item = _issue(
            context,
            ReviewIssueCode.SPECIALIST_CONFLICT,
            (claim,),
            "The cited specialist reports conflicting observations. Clarify how that conflict affects the proposal.",
            CorrectionCategory.CLARIFY_CONFLICT,
        )
        return (item,)
    return ()


def _issue(
    context: CriticReviewContext,
    code: ReviewIssueCode,
    claims: tuple[DecisionClaim, ...],
    justification: str,
    correction: CorrectionCategory,
) -> GroundedCriticIssue:
    proposal = context.finding.proposal
    assert proposal is not None
    ids = tuple(row.citation_id for row in claims)
    issue = ReviewIssue(
        code, ReviewCategory.CONTRADICTION, ReviewSeverity.WARNING, ids
    )
    return GroundedCriticIssue(
        fingerprint((context.digest, code, ids)),
        issue,
        proposal.rationale,
        claims,
        justification,
        correction,
    )


def validate_review(
    reply: str,
    scope: CriticScope,
    context: CriticReviewContext,
    preparation_digest: str,
    prompt_digest: str,
) -> ValidatedCriticReview:
    """Accept only challenges from the exact trusted catalogue for this run."""
    _verify_scope(scope, context)
    outcome, issues = _reply(reply, scope, challenge_options(context))
    inconclusive = outcome is ReviewOutcome.CHALLENGE and not issues
    return seal_review(
        ValidatedCriticReview(
            ReviewOutcome.ABSTAIN if inconclusive else outcome,
            preparation_digest,
            context.digest,
            prompt_digest,
            issues,
            inconclusive=inconclusive,
            maximum_revisions=context.maximum_revisions,
        )
    )


def _verify_scope(scope: CriticScope, context: CriticReviewContext) -> None:
    if (
        scope.context != context.digest
        or scope.decision_digest != context.finding.digest
        or scope.decision_run != context.manifest.request.run_id
        or scope.gate_event != context.provenance.gate_event_id
        or scope.security != context.target.security_id
        or scope.issuer_cik != context.target.issuer_cik
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _reply(
    reply: str, scope: CriticScope, options: tuple[GroundedCriticIssue, ...]
) -> tuple[ReviewOutcome, tuple[GroundedCriticIssue, ...]]:
    data = strict_json(reply)
    if type(data) is not dict or data.keys() != {"scope", "outcome", "issues"}:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    if data["scope"] != asdict(scope):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    outcome = data["outcome"]
    if type(outcome) is not str or outcome not in (
        ReviewOutcome.ACCEPT,
        ReviewOutcome.CHALLENGE,
    ):
        raise InferenceError(StopReason.MALFORMED_RESULT)
    issues = _issues(data["issues"], options)
    if outcome == ReviewOutcome.ACCEPT and issues:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return ReviewOutcome(outcome), issues


def _issues(
    payload: object, options: tuple[GroundedCriticIssue, ...]
) -> tuple[GroundedCriticIssue, ...]:
    if type(payload) is not list or len(payload) > 4:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    remaining = {row.issue_id: row for row in options}
    accepted = []
    for item in payload:
        if type(item) is not dict:
            raise InferenceError(StopReason.MALFORMED_RESULT)
        key = item.get("id")
        option = remaining.pop(key, None) if type(key) is str else None
        if option is None or item != option.reply_fields():
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        accepted.append(option)
    return tuple(sorted(accepted, key=lambda item: item.issue_id))


def seal_review(review: ValidatedCriticReview) -> ValidatedCriticReview:
    return replace(review, digest=fingerprint(asdict(review)))
