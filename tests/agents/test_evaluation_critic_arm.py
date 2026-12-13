"""E4 replays the certified E3 opportunity through the existing Critic."""

from dataclasses import replace
from decimal import Decimal
from functools import partial
import json
import socket

import pytest

from stock_radar.agents.critic.review import ReviewOutcome
from stock_radar.agents.critic.revision import RevisionStatus
from stock_radar.agents.evaluation.baseline import run_baseline
from stock_radar.agents.evaluation.comparison import (
    CriticComparison,
    compare_critic_arm,
    _research_signature,
)
from stock_radar.agents.evaluation.contracts import OutcomeBook
from stock_radar.agents.evaluation.critic_arm import (
    CriticArmRequest,
    CriticArmResult,
    run_critic_arm,
)
from stock_radar.agents.evaluation.multi_agent import (
    MultiAgentRequest,
    run_multi_agent,
)
from stock_radar.agents.evaluation.scoring import evaluate_experiment
from stock_radar.agents.harness.contracts import Experiment, Role
from stock_radar.agents.harness.model import ModelRequest
from stock_radar.agents.decision.validation import LEGACY_PROMPT_ID
from test_critic_interpretation import _CONFIG, _Model as CriticModel
from test_critic_revision import _RevisionModel
from test_decision_interpretation import _Model as DecisionModel
from test_decision_synthesis import _offline
from test_evaluation_baseline import _outcome
from test_evaluation_generalist import _Model as GeneralistModel, _run
from test_evaluation_multi_agent import _operation, _operations, _request
from test_risk_evaluation import _tight_exposure_policy
from stock_radar.agents.risk.contracts import RiskStatus
from stock_radar.agents.harness.state import StopReason
from test_tool_gateway import clock


class DecisionAndRevisionModel(DecisionModel):
    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        payload = json.loads(request.prompt.split("\n", 1)[1])
        if "revision_feedback" in payload:
            return _RevisionModel(self.defect).generate(request, timeout_ms)
        return DecisionModel().generate(request, timeout_ms)


def _paired(monkeypatch: pytest.MonkeyPatch) -> MultiAgentRequest:
    request, _ = _request(monkeypatch)
    manifest = request.manifest
    e3 = next(arm for arm in manifest.arms if arm.arm is Experiment.E3)
    e4 = replace(
        e3,
        arm=Experiment.E4,
        prompt=LEGACY_PROMPT_ID,
        policy=replace(
            e3.policy,
            allowed_roles=(*e3.policy.allowed_roles, Role.CRITIC),
            max_critic_revisions=1,
        ),
    )
    manifest = replace(
        manifest,
        arms=tuple(
            e4 if arm.arm is Experiment.E4 else arm for arm in manifest.arms
        ),
    )
    return replace(request, manifest=manifest)


def _e4_request(
    monkeypatch: pytest.MonkeyPatch, pair: MultiAgentRequest
) -> CriticArmRequest:
    manifest = pair.manifest.run_manifest(pair.case_id, Experiment.E4)
    return CriticArmRequest(
        replace(pair, specialists=_operations(monkeypatch, manifest)),
        _CONFIG,
    )


@pytest.mark.parametrize(
    ("critic", "revision", "outcome", "status", "trades"),
    [
        ("accept", "", ReviewOutcome.ACCEPT, RevisionStatus.RETAINED, 1),
        (
            "inconclusive",
            "",
            ReviewOutcome.ABSTAIN,
            RevisionStatus.RETAINED,
            1,
        ),
        ("", "", ReviewOutcome.CHALLENGE, RevisionStatus.REVISED, 0),
        ("", "abstain", ReviewOutcome.CHALLENGE, RevisionStatus.FAILED, 0),
        ("timeout", "", ReviewOutcome.ERROR, RevisionStatus.REJECTED, 0),
    ],
)
def test_e4_executes_review_and_scores_selected_decision(
    monkeypatch: pytest.MonkeyPatch,
    critic: str,
    revision: str,
    outcome: ReviewOutcome,
    status: RevisionStatus,
    trades: int,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    pair = _paired(monkeypatch)
    request = _e4_request(monkeypatch, pair)
    result = run_critic_arm(
        request,
        DecisionAndRevisionModel(revision),
        CriticModel(critic),
        clock=clock,
    )
    _assert_result(result, outcome, status)
    book = OutcomeBook(
        pair.manifest.digest, (_outcome(pair.manifest, pair.case_id),)
    )
    report = evaluate_experiment(
        pair.manifest, Experiment.E4, (result.decision,), book
    )
    assert report.summary.trade_count == trades


def _assert_result(
    result: CriticArmResult, outcome: ReviewOutcome, status: RevisionStatus
) -> None:
    assert result.revision.request.critique.review.outcome is outcome
    assert result.revision.status is status
    assert result.revision.audit.revision_count == int(
        outcome is ReviewOutcome.CHALLENGE
    )
    if status is RevisionStatus.RETAINED:
        assert result.revision.final is result.revision.request.original


@pytest.mark.parametrize(
    ("critic", "expected"), [("accept", "0"), ("", "-.088")]
)
def test_e4_paired_common_scoring_and_replay(
    monkeypatch: pytest.MonkeyPatch, critic: str, expected: str
) -> None:
    pair = _paired(monkeypatch)
    request = _e4_request(monkeypatch, pair)
    first = _four_arms(monkeypatch, pair, request, critic)
    second = _four_arms(monkeypatch, pair, request, critic)
    assert first.to_json() == second.to_json()
    assert first.cases[0].net_return_delta == Decimal(expected)
    assert first.baseline.e3.summary.cumulative_return == Decimal(".088")
    assert (
        first.revision_attempts == first.revisions_succeeded == int(not critic)
    )
    assert dict(first.usage)[Experiment.E4].reservations == 4 + int(not critic)


def test_e2_prompt_version_does_not_change_e3_e4_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pair = _paired(monkeypatch)
    changed = _with_e2_prompt(pair, "e2-generalist-independent-v1")
    assert changed.manifest.digest != pair.manifest.digest
    original_signatures = _original_signatures(monkeypatch, pair)
    changed_signatures = _original_signatures(monkeypatch, changed)
    assert original_signatures[0] == original_signatures[1]
    assert changed_signatures[0] == changed_signatures[1]
    assert original_signatures[0] == changed_signatures[0]


def _with_e2_prompt(pair: MultiAgentRequest, prompt: str) -> MultiAgentRequest:
    manifest = pair.manifest
    arms = tuple(
        replace(arm, prompt=prompt) if arm.arm is Experiment.E2 else arm
        for arm in manifest.arms
    )
    return replace(pair, manifest=replace(manifest, arms=arms))


def _original_signatures(
    monkeypatch: pytest.MonkeyPatch, pair: MultiAgentRequest
) -> tuple[tuple[object, ...], tuple[object, ...]]:
    e3_manifest = pair.manifest.run_manifest(pair.case_id, Experiment.E3)
    e3_request = replace(
        pair, specialists=_operations(monkeypatch, e3_manifest)
    )
    e3 = run_multi_agent(e3_request, DecisionModel(), clock=clock)
    e4 = run_critic_arm(
        _e4_request(monkeypatch, pair),
        DecisionAndRevisionModel(),
        CriticModel("accept"),
        clock=clock,
    )
    return (
        _research_signature(e3.interpretation),
        _research_signature(e4.revision.request.original),
    )


def _four_arms(
    monkeypatch: pytest.MonkeyPatch,
    pair: MultiAgentRequest,
    request: CriticArmRequest,
    critic: str,
) -> CriticComparison:
    manifest, case_id = pair.manifest, pair.case_id
    configured = replace(
        pair,
        specialists=_operations(
            monkeypatch, manifest.run_manifest(case_id, Experiment.E3)
        ),
    )
    e3 = run_multi_agent(configured, DecisionModel(), clock=clock)
    e4 = run_critic_arm(
        request, DecisionAndRevisionModel(), CriticModel(critic), clock=clock
    )
    e1 = run_baseline(manifest, case_id, pair.inputs).decision
    e2 = _run(manifest, pair.inputs, GeneralistModel()).decision
    book = OutcomeBook(manifest.digest, (_outcome(manifest, case_id),))
    return compare_critic_arm(
        manifest, book, e1=(e1,), e2=(e2,), e3=(e3,), e4=(e4,)
    )


@pytest.mark.parametrize("status", [RiskStatus.VETO, RiskStatus.ABSTAIN])
def test_e4_risk_restrictions_precede_critic_inference(
    monkeypatch: pytest.MonkeyPatch, status: RiskStatus
) -> None:
    pair = _paired(monkeypatch)
    if status is RiskStatus.VETO:
        manifest = replace(
            pair.manifest,
            risk_policy=_tight_exposure_policy(pair.manifest.risk_policy),
        )
        pair = replace(pair, manifest=manifest)
    request = _e4_request(monkeypatch, pair)
    request = _with_risk(monkeypatch, request, status)
    critic = CriticModel()
    result = run_critic_arm(request, DecisionModel(), critic, clock=clock)
    assert not critic.calls and result.decision.risk is not None
    assert result.decision.risk.status is status
    assert (
        result.decision.gate is None or result.decision.gate.proposal is None
    )


def _with_risk(
    monkeypatch: pytest.MonkeyPatch,
    request: CriticArmRequest,
    status: RiskStatus,
) -> CriticArmRequest:
    *specialists, risk = request.research.specialists
    risk = replace(
        risk,
        run=partial(_operation, monkeypatch, Role.RISK, risk_status=status),
    )
    return replace(
        request,
        research=replace(request.research, specialists=(*specialists, risk)),
    )


def test_cancelled_revision_leaves_original_auditable_and_unselected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _e4_request(monkeypatch, _paired(monkeypatch))
    model = CancelRevision()
    result = run_critic_arm(
        request, model, CriticModel(), clock=clock, cancelled=model.cancelled
    )
    assert result.revision.status is RevisionStatus.FAILED
    assert result.revision.reason is StopReason.CANCELLED
    assert result.decision.gate is None
    assert (
        result.revision.request.original.execution.result.proposal is not None
    )


class CancelRevision(DecisionAndRevisionModel):
    def __init__(self) -> None:
        super().__init__()
        self.interrupted = False

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        if "revision_feedback" in json.loads(request.prompt.split("\n", 1)[1]):
            self.interrupted = True
        return super().generate(request, timeout_ms)

    def cancelled(self) -> bool:
        return self.interrupted
