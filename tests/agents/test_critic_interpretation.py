"""Grounded Critic review through the genuine compiled specialist workflow."""

from dataclasses import replace
import json
import socket
from typing import Callable

import pytest

from stock_radar.agents.critic.interpretation import (
    CriticInterpretation,
    interpret_critic,
)
from stock_radar.agents.critic.review import (
    VERSION,
    CriticReviewRequest,
    ReviewIssueCode,
    ReviewOutcome,
)
from stock_radar.agents.critic.validation import PROMPT_ID, CorrectionCategory
from stock_radar.agents.decision.interpretation import DecisionInterpretation
from stock_radar.agents.harness.contracts import (
    ResearchRunRequest,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.evidence import PitStatus
from stock_radar.agents.harness.model import (
    InferenceError,
    ModelConfig,
    ModelRequest,
)
from stock_radar.agents.harness.state import (
    CLOCK,
    EventKind,
    Phase,
    StopReason,
)
from stock_radar.agents.risk.contracts import RiskStatus
from test_critic_review import (
    _critic_state,
    _review_request,
    _with_bundle,
    gated,
)
from test_decision_interpretation import (
    _Model as DecisionModel,
    _Timing,
    _execute,
)
from test_decision_synthesis import _offline, _request, _required, _risk
from test_tool_gateway import clock


_CONFIG = ModelConfig("fixture:local", PROMPT_ID, 1, 10, 512)


class _Model:
    def __init__(
        self, defect: str = "", after: Callable[[], None] | None = None
    ) -> None:
        self.defect = defect
        self.after = after
        self.calls: list[ModelRequest] = []

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        self.calls.append(request)
        assert 0 < timeout_ms <= _CONFIG.timeout_ms
        if self.after:
            self.after()
        if self.defect in ("timeout", "unavailable"):
            raise InferenceError(
                StopReason.TIMEOUT
                if self.defect == "timeout"
                else StopReason.EVIDENCE_UNAVAILABLE
            )
        if self.defect == "json":
            return '{"scope":'
        data = json.loads(request.prompt.split("\n", 1)[1])
        return json.dumps(_reply(data, self.defect))


def _reply(data: dict[str, object], defect: str) -> dict[str, object]:
    scope, options = data["scope"], data["challenge_options"]
    assert isinstance(scope, dict) and isinstance(options, list)
    if defect == "accept":
        return {"scope": scope, "outcome": "accept", "issues": []}
    if defect == "inconclusive":
        return {"scope": scope, "outcome": "challenge", "issues": []}
    if defect in {
        "context",
        "manifest",
        "run",
        "security",
        "model",
        "prompt",
        "gate_event",
    }:
        scope[defect] = "invented"
    issue = options[0]
    _modify_issue(issue, defect)
    return {"scope": scope, "outcome": "challenge", "issues": [issue]}


def _modify_issue(issue: dict[str, object], defect: str) -> None:
    if defect in {
        "code",
        "severity",
        "statement",
        "justification",
        "correction",
        "id",
    }:
        issue[defect] = "override"
    elif defect == "policy":
        issue["allow_trade"] = True
    elif defect in ("numeric", "citation"):
        sources = issue["sources"]
        assert isinstance(sources, list)
        if defect == "numeric":
            sources[0]["text"] += " 99.1 USD/share"
        else:
            sources[0]["id"] = "other-scope"


def _manifest(
    request: CriticReviewRequest, tokens: int = 16000
) -> RunManifest:
    original = request.manifest
    policy = replace(
        original.policy,
        allowed_roles=(Role.CRITIC,),
        max_critic_revisions=0,
        max_tokens=tokens,
    )
    return replace(
        original,
        request=replace(original.request, run_id="critic"),
        policy=policy,
        model_id=_CONFIG.model,
        prompt_id=PROMPT_ID,
        seed=_CONFIG.seed,
        calculator_version=VERSION,
    )


def _run(
    decision: DecisionInterpretation,
    model: _Model,
    *,
    tokens: int = 16000,
    tick: CLOCK = clock,
    cancelled: Callable[[], bool] = lambda: False,
) -> CriticInterpretation:
    request = _review_request(decision)
    return interpret_critic(
        _manifest(request, tokens),
        request,
        _CONFIG,
        model,
        clock=tick,
        cancelled=cancelled,
    )


def test_challenge_preserves_dissent_and_gate_without_revising(
    monkeypatch: pytest.MonkeyPatch, gated: DecisionInterpretation
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    model = _Model()
    result = _run(gated, model)
    _assert_challenge(result, gated)
    assert result.review.to_json() == _run(gated, _Model()).review.to_json()
    assert (
        result.execution is not None
        and result.execution.tokens == model.calls[0].reservation
    )


def _assert_challenge(
    result: CriticInterpretation, gated: DecisionInterpretation
) -> None:
    assert result.review.outcome is ReviewOutcome.CHALLENGE
    (issue,) = result.review.issues
    assert issue.issue.code is ReviewIssueCode.EVIDENCE_TENSION
    assert issue.correction is CorrectionCategory.EXPLAIN_DISSENT
    assert gated.finding.proposal is not None
    assert issue.statement == gated.finding.proposal.rationale
    assert set(gated.finding.proposal.dissent) <= set(issue.issue.evidence_ids)
    assert all(row in gated.finding.claims for row in issue.sources)
    assert result.review.maximum_revisions == 1
    _assert_review_trace(result)
    assert gated.execution.result.status is Phase.PASS


def _assert_review_trace(result: CriticInterpretation) -> None:
    assert result.execution is not None
    execution = result.execution
    assert execution.result.proposal is None
    forbidden = (EventKind.CRITIC_REVISION, EventKind.GATE_PASS)
    assert all(row.kind not in forbidden for row in execution.result.trace)
    assert execution.artifact is not None
    assert result.review.context_digest in execution.artifact.context_ids


@pytest.mark.parametrize(
    "choice,outcome",
    [
        ("accept", ReviewOutcome.ACCEPT),
        ("inconclusive", ReviewOutcome.ABSTAIN),
    ],
)
def test_accept_and_inconclusive_remain_reviewer_outcomes(
    gated: DecisionInterpretation, choice: str, outcome: ReviewOutcome
) -> None:
    result = _run(gated, _Model(choice))
    assert result.review.outcome is outcome
    assert result.review.inconclusive == (choice == "inconclusive")
    assert not result.review.issues and result.review.maximum_revisions == 1
    assert (
        result.execution is not None
        and result.execution.result.proposal is None
    )


@pytest.mark.parametrize(
    "defect",
    [
        "code",
        "severity",
        "statement",
        "justification",
        "correction",
        "id",
        "numeric",
        "citation",
        "policy",
        "context",
        "manifest",
        "run",
        "security",
        "model",
        "prompt",
        "gate_event",
        "json",
        "timeout",
        "unavailable",
    ],
)
def test_invalid_or_unsupported_review_never_publishes(
    gated: DecisionInterpretation, defect: str
) -> None:
    result = _run(gated, _Model(defect))
    assert (
        result.review.outcome is ReviewOutcome.ERROR
        and not result.review.issues
    )
    assert (
        result.execution is not None and not result.execution.result.findings
    )


@pytest.mark.parametrize(
    "reason", ["veto", "abstain", "error", "archive", "no-context"]
)
def test_non_ready_preparation_is_propagated_without_model(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    request = _non_ready(monkeypatch, reason)
    model = _Model()
    result = interpret_critic(
        _manifest(request), request, _CONFIG, model, clock=clock
    )
    outcome = (
        ReviewOutcome.ERROR if reason == "error" else ReviewOutcome.ABSTAIN
    )
    assert result.review.outcome is outcome
    assert result.execution is None and not model.calls
    assert result.review.maximum_revisions == 0


def _non_ready(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> CriticReviewRequest:
    state = _critic_state(
        historical=reason != "archive", cap=int(reason != "archive")
    )
    if reason == "no-context":
        assert state.target is not None
        return CriticReviewRequest(state.manifest, state.target, None)
    if reason == "archive":
        evidence = _required(monkeypatch, state)
    else:
        risk = RiskStatus(reason)
        evidence = _request(_risk(monkeypatch, state, risk))
    return _review_request(_execute(state, evidence, DecisionModel()))


@pytest.mark.parametrize("revision_conflict", [False, True])
def test_ineligible_evidence_never_reaches_model(
    gated: DecisionInterpretation, revision_conflict: bool
) -> None:
    modified = _ineligible(gated, revision_conflict)
    model = _Model()
    result = _run(modified, model)
    assert result.review.outcome is ReviewOutcome.ERROR
    assert result.execution is None and not model.calls
    code = (
        ReviewIssueCode.REVISION_CONFLICT
        if revision_conflict
        else ReviewIssueCode.INELIGIBLE_EVIDENCE
    )
    assert result.preparation.issues[0].code is code


def _ineligible(
    gated: DecisionInterpretation, revision_conflict: bool
) -> DecisionInterpretation:
    assert gated.readiness is not None and gated.readiness.bundle is not None
    bundle = gated.readiness.bundle
    first, *remaining = bundle.specialists
    ref, *refs = first.references
    if revision_conflict:
        refs.append(
            replace(
                ref,
                evidence_id="conflicting",
                revision_id="conflicting-version",
            )
        )
    else:
        ref = replace(ref, pit_status=PitStatus.PIT_UNKNOWN, known_at=None)
    first = replace(first, references=(ref, *refs))
    return _with_bundle(
        gated, replace(bundle, specialists=(first, *remaining))
    )


@pytest.mark.parametrize(
    "defect", ["run", "target", "dataset", "prompt", "role"]
)
def test_wrong_execution_scope_is_denied_before_inference(
    gated: DecisionInterpretation, defect: str
) -> None:
    request = _review_request(gated)
    manifest = _wrong_manifest(_manifest(request), request, defect)
    model = _Model()
    result = interpret_critic(manifest, request, _CONFIG, model, clock=clock)
    assert result.review.outcome is ReviewOutcome.ERROR
    assert not model.calls


def _wrong_manifest(
    manifest: RunManifest, request: CriticReviewRequest, defect: str
) -> RunManifest:
    if defect == "run":
        return replace(manifest, request=request.manifest.request)
    if defect == "target":
        assert isinstance(manifest.request, ResearchRunRequest)
        return replace(
            manifest,
            request=replace(manifest.request, security_id="other-security"),
        )
    if defect == "dataset":
        return replace(manifest, dataset_digest="b" * 64)
    if defect == "prompt":
        return replace(manifest, prompt_id="stale")
    return replace(
        manifest,
        policy=replace(manifest.policy, allowed_roles=(Role.DECISION,)),
    )


def test_budget_exhaustion_does_not_invoke_model(
    gated: DecisionInterpretation,
) -> None:
    model = _Model()
    result = _run(gated, model, tokens=1)
    assert result.review.reason is StopReason.BUDGET_EXHAUSTED
    assert not model.calls


@pytest.mark.parametrize("cancel", [False, True])
def test_late_reply_or_cancellation_prevents_publication(
    gated: DecisionInterpretation, cancel: bool
) -> None:
    timing = _Timing(cancel)
    model = _Model(after=timing.finish)
    result = _run(gated, model, tick=timing.clock, cancelled=timing.cancelled)
    assert len(model.calls) == 1
    assert result.review.outcome is ReviewOutcome.ERROR
    assert result.review.reason is (
        StopReason.CANCELLED if cancel else StopReason.TIMEOUT
    )
    assert (
        result.execution is not None and not result.execution.result.findings
    )
