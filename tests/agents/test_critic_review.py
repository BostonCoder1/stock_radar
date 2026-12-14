"""Offline review preparation from compiled Decision graph executions."""

from copy import copy
from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from stock_radar.agents.critic import review
from stock_radar.agents.critic.review import (
    CriticReviewContext,
    CriticReviewRequest,
    ReviewAvailability,
    ReviewIssueCode,
    ReviewOutcome,
    prepare_critic_review,
)
from stock_radar.agents.decision.interpretation import DecisionInterpretation
from stock_radar.agents.decision.synthesis import (
    DecisionEvidenceBundle,
    SpecialistEvidence,
)
from stock_radar.agents.decision.validation import Stance, seal_finding
from stock_radar.agents.harness.bundles import MemoryLimits
from stock_radar.agents.harness.contracts import (
    Experiment,
    ResearchRunRequest,
    Role,
)
from stock_radar.agents.harness.evidence import PitStatus
from stock_radar.agents.harness.state import (
    EventKind,
    Phase,
    RunState,
    StepEvent,
    advance,
    plan_run,
)
from stock_radar.agents.risk.contracts import RiskStatus
from stock_radar.agents.tools.contracts import fingerprint
from test_decision_interpretation import _Model, _execute
from test_decision_synthesis import _decision_state, _request, _required, _risk
from test_tool_gateway import CUTOFF, clock


def _critic_state(historical: bool = True, cap: int = 1) -> RunState:
    base = _decision_state(historical=historical)
    policy = replace(
        base.policy,
        allowed_roles=(*base.policy.allowed_roles, Role.CRITIC),
        max_critic_revisions=cap,
    )
    manifest = replace(base.manifest, policy=policy)
    planned = plan_run(manifest.request, policy, manifest, clock=clock)
    event = StepEvent(
        planned.request.run_id, "preflight", 1, EventKind.PREFLIGHT
    )
    return advance(planned, event, target=base.target, clock=clock)


def _review_request(decision: DecisionInterpretation) -> CriticReviewRequest:
    result = decision.execution.result
    assert result.target is not None
    return CriticReviewRequest(result.manifest, result.target, decision)


@pytest.fixture
def gated(monkeypatch: pytest.MonkeyPatch) -> DecisionInterpretation:
    state = _critic_state()
    return _execute(state, _required(monkeypatch, state), _Model())


def test_complete_review_preserves_claims_dissent_and_replays(
    gated: DecisionInterpretation,
) -> None:
    request = _review_request(gated)
    first = prepare_critic_review(request)
    assert (
        first.availability is ReviewAvailability.READY
        and first.outcome is None
    )
    assert first.context is not None and gated.readiness is not None
    _assert_review_context(first.context, gated)
    assert first.to_json() == prepare_critic_review(request).to_json()


def _assert_review_context(
    context: CriticReviewContext, gated: DecisionInterpretation
) -> None:
    assert gated.readiness is not None
    assert (
        context.finding == gated.finding
        and context.evidence == gated.readiness.bundle
    )
    assert context.maximum_revisions == 1
    assert context.provenance.gate_status is Phase.PASS
    assert (
        context.provenance.gate_event_id
        == gated.execution.result.trace[-1].event_id
    )
    assert (
        gated.finding.proposal is not None and gated.finding.proposal.dissent
    )
    assert {item.alias for item in context.citations} == set(
        gated.execution.result.references
    )


@pytest.mark.parametrize("field", ["run", "target", "manifest"])
def test_expected_review_scope_is_authoritative(
    gated: DecisionInterpretation, field: str
) -> None:
    request = _review_request(gated)
    if field == "target":
        request = replace(
            request, target=replace(request.target, issuer_cik="0000000042")
        )
    elif field == "run":
        source = replace(request.manifest.request, run_id="other-run")
        request = replace(
            request, manifest=replace(request.manifest, request=source)
        )
    else:
        request = replace(
            request,
            manifest=replace(request.manifest, strategy_digest="c" * 64),
        )
    result = prepare_critic_review(request)
    assert result.availability is ReviewAvailability.ERROR
    assert result.issues[0].code is ReviewIssueCode.SCOPE_MISMATCH


def test_missing_decision_abstains(gated: DecisionInterpretation) -> None:
    result = prepare_critic_review(
        replace(_review_request(gated), decision=None)
    )
    assert result.outcome is ReviewOutcome.ABSTAIN and result.context is None
    assert result.issues[0].code is ReviewIssueCode.MISSING_DECISION


def test_e3_and_unauthorized_critic_are_denied(
    gated: DecisionInterpretation,
) -> None:
    request = _review_request(gated)
    assert isinstance(request.manifest.request, ResearchRunRequest)
    source = replace(request.manifest.request, experiment_id=Experiment.E3)
    policy = replace(
        request.manifest.policy,
        allowed_roles=(Role.DECISION,),
        max_critic_revisions=0,
    )
    request = replace(
        request,
        manifest=replace(request.manifest, request=source, policy=policy),
    )
    assert (
        prepare_critic_review(request).issues[0].code
        is ReviewIssueCode.PERMISSION_DENIED
    )


def test_missing_actual_gate_is_error(gated: DecisionInterpretation) -> None:
    original = gated.execution.result
    run = copy(original)
    object.__setattr__(
        run,
        "trace",
        tuple(
            event
            for event in run.trace
            if event.kind is not EventKind.GATE_PASS
        ),
    )
    corrupted = replace(gated, execution=replace(gated.execution, result=run))
    result = prepare_critic_review(_review_request(corrupted))
    assert result.context is None and result.outcome is ReviewOutcome.ERROR
    assert result.issues[0].code is ReviewIssueCode.MISSING_GATE


@pytest.mark.parametrize(
    "defect, code",
    [
        ("support", ReviewIssueCode.MISSING_SUPPORT),
        ("dissent", ReviewIssueCode.OMITTED_DISSENT),
        ("citation", ReviewIssueCode.INVALID_CITATION),
        ("numeric", ReviewIssueCode.ALTERED_STATEMENT),
    ],
)
def test_review_revalidates_published_claims(
    gated: DecisionInterpretation, defect: str, code: ReviewIssueCode
) -> None:
    corrupted = _modify_claim(gated, defect)
    result = prepare_critic_review(_review_request(corrupted))
    assert result.issues[0].code is code and result.context is None


def _modify_claim(
    gated: DecisionInterpretation, defect: str
) -> DecisionInterpretation:
    finding = gated.finding
    claim = finding.claims[0]
    if defect == "support":
        claim = replace(claim, stance=Stance.CONTEXT)
    elif defect == "dissent":
        claim = replace(claim, stance=Stance.DISSENT)
    elif defect == "citation":
        claim = replace(claim, source_ids=("other-run",))
    else:
        claim = replace(claim, text=claim.text + " 99.7%")
    return replace(
        gated,
        finding=seal_finding(
            replace(
                finding,
                claims=(claim, *finding.claims[1:]),
                digest="",
            )
        ),
    )


def _with_bundle(
    decision: DecisionInterpretation, bundle: DecisionEvidenceBundle
) -> DecisionInterpretation:
    assert decision.readiness is not None
    bundle = replace(
        bundle, digest=fingerprint(asdict(replace(bundle, digest="")))
    )
    ready = replace(decision.readiness, bundle=bundle, digest="")
    ready = replace(ready, digest=fingerprint(asdict(ready)))
    return replace(
        decision,
        readiness=ready,
        finding=seal_finding(
            replace(
                decision.finding,
                readiness_digest=ready.digest,
                context_digest=bundle.digest,
                digest="",
            )
        ),
    )


@pytest.mark.parametrize(
    "defect, code",
    [
        ("unknown", ReviewIssueCode.INELIGIBLE_EVIDENCE),
        ("future", ReviewIssueCode.INELIGIBLE_EVIDENCE),
        ("revision", ReviewIssueCode.REVISION_CONFLICT),
        ("scope", ReviewIssueCode.SCOPE_MISMATCH),
    ],
)
def test_resealed_contaminated_evidence_fails_closed(
    gated: DecisionInterpretation, defect: str, code: ReviewIssueCode
) -> None:
    assert gated.readiness is not None and gated.readiness.bundle is not None
    bundle = gated.readiness.bundle
    row, *other = bundle.specialists
    changed = _contaminate(row, defect)
    corrupted = _with_bundle(
        gated, replace(bundle, specialists=(changed, *other))
    )
    result = prepare_critic_review(_review_request(corrupted))
    assert (
        result.availability is ReviewAvailability.ERROR
        and result.context is None
    )
    assert result.issues[0].code is code


def _contaminate(row: SpecialistEvidence, defect: str) -> SpecialistEvidence:
    ref, *others = row.references
    if defect == "unknown":
        ref = replace(ref, pit_status=PitStatus.PIT_UNKNOWN, known_at=None)
    elif defect == "future":
        ref = replace(ref, known_at=CUTOFF + timedelta(seconds=1))
    elif defect == "revision":
        others.append(
            replace(ref, evidence_id="other-revision", revision_id="other")
        )
    else:
        req = replace(row.manifest.request, security_id="other-security")
        return replace(row, manifest=replace(row.manifest, request=req))
    return replace(row, references=(ref, *others))


@pytest.mark.parametrize("risk", [RiskStatus.VETO, RiskStatus.ABSTAIN])
def test_non_actionable_risk_retains_audit_context(
    monkeypatch: pytest.MonkeyPatch, risk: RiskStatus
) -> None:
    state = _critic_state()
    decision = _execute(
        state, _request(_risk(monkeypatch, state, risk)), _Model()
    )
    result = prepare_critic_review(_review_request(decision))
    assert result.availability is ReviewAvailability.ABSTAIN
    assert result.context is not None and result.context.maximum_revisions == 0
    assert result.context.evidence.risk_assessment is not None
    assert result.context.evidence.risk_assessment.status is risk
    assert result.context.finding.proposal is None


def test_archive_preserves_original_statements_without_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _critic_state(historical=False, cap=0)
    decision = _execute(state, _required(monkeypatch, state), _Model())
    result = prepare_critic_review(_review_request(decision))
    assert result.outcome is ReviewOutcome.ABSTAIN
    assert result.context is not None and result.context.maximum_revisions == 0
    assert result.context.evidence.scope.descriptive_only
    assert result.context.finding.proposal is None
    assert result.context.citations and all(
        row.alias is None for row in result.context.citations
    )


def test_context_byte_limit_rejects_without_truncating(
    monkeypatch: pytest.MonkeyPatch, gated: DecisionInterpretation
) -> None:
    monkeypatch.setattr(review, "_LIMITS", MemoryLimits(artifact_bytes=1))
    result = prepare_critic_review(_review_request(gated))
    assert result.context is None
    assert result.issues[0].code is ReviewIssueCode.CONTEXT_LIMIT


def test_zero_revision_policy_stays_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _critic_state(cap=0)
    decision = _execute(state, _required(monkeypatch, state), _Model())
    result = prepare_critic_review(_review_request(decision))
    assert result.availability is ReviewAvailability.READY
    assert result.context is not None and result.context.maximum_revisions == 0
