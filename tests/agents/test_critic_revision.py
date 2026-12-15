"""One-use E4 revisions through the original harness state and Decision validator."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
import socket

import pytest

from stock_radar.agents.critic.review import ReviewOutcome
from stock_radar.agents.decision.validation import (
    LEGACY_PROMPT_ID,
    seal_finding,
)
from stock_radar.agents.critic.revision import (
    CriticRevisionRequest,
    RevisionResult,
    RevisionStatus,
    revise_decision,
)
from stock_radar.agents.critic.validation import seal_review
from stock_radar.agents.decision.interpretation import (
    DecisionInterpretation,
    DecisionRevisionTicket,
    interpret_decision,
)
from stock_radar.agents.harness.contracts import RunManifest
from stock_radar.agents.harness.evidence import Action
from stock_radar.agents.harness.model import ModelRequest
from stock_radar.agents.harness.state import (
    CLOCK,
    EventKind,
    Phase,
    RunState,
    StopReason,
)
from stock_radar.agents.risk.contracts import RiskStatus
from test_critic_interpretation import (
    _Model as CriticModel,
    _run as run_critic,
)
from test_critic_review import _critic_state, _with_bundle
from test_decision_interpretation import (
    _CONFIG,
    _Model as DecisionModel,
    _Timing,
    _reply,
)
from test_decision_synthesis import _offline, _request, _required, _risk
from test_tool_gateway import CUTOFF, clock


class _RevisionModel(DecisionModel):
    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        self.calls.append(request)
        if self.after:
            self.after()
        payload = json.loads(request.prompt.split("\n", 1)[1])
        feedback = payload["revision_feedback"]
        assert feedback["issues"] and feedback["original_proposal"]["dissent"]
        reply = _reply(payload, self.defect)
        if self.defect == "text":
            reply["claims"][0]["text"] += " with unsupported value 99.1"
        if self.defect == "context":
            reply["scope"]["context"] = "invented-context"
        if self.defect == "erase":
            for row in reply["claims"]:
                if row["stance"] == "dissent":
                    row["stance"] = "context"
        reply["action"] = "ABSTAIN" if self.defect == "abstain" else "HOLD"
        return json.dumps(reply)


def _original(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cap: int = 1,
    tokens: int = 16000,
    tick: CLOCK = clock,
) -> tuple[DecisionInterpretation, DecisionRevisionTicket | None]:
    state = _critic_state(cap=cap)
    assert state.target is not None
    manifest = _decision_manifest(state, tokens)
    tickets: list[DecisionRevisionTicket] = []
    original = interpret_decision(
        manifest,
        state.target,
        _required(monkeypatch, state),
        replace(_CONFIG, prompt_id=LEGACY_PROMPT_ID),
        DecisionModel(),
        clock=tick,
        capture_revision=tickets.append,
    )
    assert original.execution.result.status is Phase.PASS
    return original, tickets[0] if tickets else None


def _decision_manifest(state: RunState, tokens: int) -> RunManifest:
    return replace(
        state.manifest,
        prompt_id=LEGACY_PROMPT_ID,
        model_id=_CONFIG.model,
        seed=_CONFIG.seed,
        policy=replace(state.policy, max_tokens=tokens),
    )


def _challenge(original: DecisionInterpretation) -> CriticRevisionRequest:
    return CriticRevisionRequest(original, run_critic(original, CriticModel()))


def test_supported_challenge_reuses_original_scope_and_passes_both_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    original, ticket = _original(monkeypatch)
    old = original.execution.result.to_json()
    request = _challenge(original)
    model = _RevisionModel()
    result = revise_decision(request, model, ticket=ticket)
    _assert_revision(result, original)
    assert original.execution.result.to_json() == old
    assert len(model.calls) == 1
    assert model.calls[0].config == replace(
        _CONFIG, prompt_id=LEGACY_PROMPT_ID
    )


def _assert_revision(
    result: RevisionResult, original: DecisionInterpretation
) -> None:
    assert (
        result.status is RevisionStatus.REVISED
        and result.final is result.attempt
    )
    assert result.final is not None
    run, previous = result.final.execution.result, original.execution.result
    assert (run.manifest, run.target, run.references) == (
        previous.manifest,
        previous.target,
        previous.references,
    )
    assert result.final.readiness == original.readiness
    assert run.trace[: len(previous.trace) - 1] == previous.trace[:-1]
    assert (
        run.trace[-1].kind is EventKind.GATE_PASS
        and run.trace[-1].event_id != previous.trace[-1].event_id
    )
    _assert_actions(result.final, original)
    assert result.audit.revision_count == 1


def _assert_actions(
    final: DecisionInterpretation, original: DecisionInterpretation
) -> None:
    run, previous = final.execution.result, original.execution.result
    assert run.proposal is not None and run.proposal.action is Action.HOLD
    assert (
        previous.proposal is not None
        and previous.proposal.action is Action.BUY
    )
    assert final.execution.tool_calls == original.execution.tool_calls
    assert final.execution.steps == original.execution.steps + 2


@pytest.mark.parametrize("review", ["accept", "inconclusive"])
def test_non_challenges_retain_original_without_using_ticket(
    monkeypatch: pytest.MonkeyPatch, review: str
) -> None:
    original, ticket = _original(monkeypatch)
    request = CriticRevisionRequest(
        original, run_critic(original, CriticModel(review))
    )
    model = _RevisionModel()
    result = revise_decision(request, model, ticket=ticket)
    assert (
        result.status is RevisionStatus.RETAINED and result.final is original
    )
    assert not model.calls and result.audit.revision_count == 0


def test_repeated_revision_is_rejected_by_single_use_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, ticket = _original(monkeypatch)
    request, model = _challenge(original), _RevisionModel()
    assert (
        revise_decision(request, model, ticket=ticket).status
        is RevisionStatus.REVISED
    )
    denied = revise_decision(request, model, ticket=ticket)
    assert denied.reason is StopReason.BUDGET_EXHAUSTED
    assert denied.status is RevisionStatus.REJECTED and denied.final is None
    assert len(model.calls) == 1


def test_zero_allowance_does_not_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, ticket = _original(monkeypatch, cap=0)
    assert ticket is None
    model = _RevisionModel()
    result = revise_decision(_challenge(original), model)
    assert result.status is RevisionStatus.ABSTAIN and not model.calls


def test_resealed_unsupported_challenge_cannot_authorize_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, ticket = _original(monkeypatch)
    request = _challenge(original)
    (issue,) = request.critique.review.issues
    alternate = replace(issue, justification="Unsupported price forecast.")
    review = seal_review(
        replace(request.critique.review, issues=(alternate,), digest="")
    )
    request = replace(
        request, critique=replace(request.critique, review=review)
    )
    model = _RevisionModel()
    result = revise_decision(request, model, ticket=ticket)
    assert result.status is RevisionStatus.REJECTED and not model.calls


@pytest.mark.parametrize(
    "defect", ["numeric", "citation", "context", "erase", "abstain"]
)
def test_failed_replacement_keeps_audit_without_actionable_final(
    monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    original, ticket = _original(monkeypatch)
    request = _challenge(original)
    model = _RevisionModel("text" if defect == "numeric" else defect)
    result = revise_decision(request, model, ticket=ticket)
    assert result.status is RevisionStatus.FAILED and result.final is None
    assert (
        result.attempt is not None
        and result.attempt.execution.result.proposal is None
    )
    assert result.audit.revision_count == 1
    assert len(model.calls) == 1
    assert (
        revise_decision(request, model, ticket=ticket).reason
        is StopReason.BUDGET_EXHAUSTED
    )


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_and_cancellation_fail_closed(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    timing = _Timing(cancel)
    original, ticket = _original(monkeypatch, tick=timing.clock)
    result = revise_decision(
        _challenge(original),
        _RevisionModel(after=timing.finish),
        ticket=ticket,
        cancelled=timing.cancelled,
    )
    assert result.reason is (
        StopReason.CANCELLED if cancel else StopReason.TIMEOUT
    )
    assert result.final is None and result.audit.revision_count == 1


@pytest.mark.parametrize("mode", ["veto", "abstain", "archive"])
def test_non_actionable_source_cannot_be_upgraded(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from test_decision_interpretation import _execute

    state = _critic_state(
        historical=mode != "archive", cap=0 if mode == "archive" else 1
    )
    evidence = (
        _required(monkeypatch, state)
        if mode == "archive"
        else _request(_risk(monkeypatch, state, RiskStatus(mode)))
    )
    original = _execute(state, evidence, DecisionModel())
    model = _RevisionModel()
    case = CriticRevisionRequest(original, run_critic(original, CriticModel()))
    result = revise_decision(case, model)
    assert result.status is RevisionStatus.RETAINED
    assert result.final is not None and result.final.finding.proposal is None
    assert not model.calls


def test_replay_is_byte_stable_on_fresh_originals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, ticket = _original(monkeypatch)
    first = revise_decision(
        _challenge(original), _RevisionModel(), ticket=ticket
    )
    duplicate, other = _original(monkeypatch)
    second = revise_decision(
        _challenge(duplicate), _RevisionModel(), ticket=other
    )
    assert first.status is second.status is RevisionStatus.REVISED
    assert first.to_json() == second.to_json()


def test_revision_spends_remaining_original_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline, _ = _original(monkeypatch)
    original, ticket = _original(monkeypatch, tokens=baseline.execution.tokens)
    model = _RevisionModel()
    result = revise_decision(_challenge(original), model, ticket=ticket)
    assert result.status is RevisionStatus.FAILED and result.final is None
    assert result.reason is StopReason.BUDGET_EXHAUSTED and not model.calls
    assert result.attempt is not None
    assert result.attempt.execution.tokens == original.execution.tokens
    assert result.audit.revision_count == 1


def test_continuation_cannot_be_imported_from_another_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, _ = _original(monkeypatch)
    _, unrelated = _original(monkeypatch)
    model = _RevisionModel()
    result = revise_decision(_challenge(original), model, ticket=unrelated)
    assert result.status is RevisionStatus.REJECTED and result.final is None
    assert result.reason is StopReason.INVALID_EVIDENCE and not model.calls


def test_post_cutoff_mutation_invalidates_original_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, ticket = _original(monkeypatch)
    request = _challenge(original)
    modified = _late_original(original)
    model = _RevisionModel()
    result = revise_decision(
        replace(request, original=modified),
        model,
        ticket=ticket,
    )
    assert result.status is RevisionStatus.REJECTED
    assert result.final is None and not model.calls


def _late_original(original: DecisionInterpretation) -> DecisionInterpretation:
    assert (
        original.readiness is not None
        and original.readiness.bundle is not None
    )
    bundle = original.readiness.bundle
    first, *others = bundle.specialists
    ref, *refs = first.references
    late = replace(ref, known_at=CUTOFF + timedelta(seconds=1))
    changed = replace(
        bundle, specialists=(replace(first, references=(late, *refs)), *others)
    )
    return _with_bundle(original, changed)


def test_critic_rejects_a_resealed_invented_explanation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original, _ = _original(monkeypatch)
    finding = original.finding
    assert finding.explanation is not None
    fabricated = replace(finding.explanation, proposed_quantity=Decimal(999))
    finding = seal_finding(replace(finding, explanation=fabricated, digest=""))
    critic = CriticModel()
    review = run_critic(replace(original, finding=finding), critic)
    assert review.review.outcome is ReviewOutcome.ERROR
    assert not critic.calls
