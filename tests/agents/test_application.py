"""Exercise the certified CLI and application execution boundary."""

from dataclasses import replace
from decimal import Decimal
import json
import socket

import pytest

from stock_radar import application
from stock_radar.__main__ import main
from stock_radar.agents.critic.review import ReviewOutcome
from stock_radar.agents.evaluation.contracts import OutcomeBook
from stock_radar.agents.evaluation.critic_arm import CriticArmResult
from stock_radar.agents.harness.contracts import ContractError, Experiment
from stock_radar.agents.harness.model import (
    InferenceError,
    Model,
    ModelRequest,
)
from stock_radar.agents.harness.state import StopReason
from stock_radar.application import (
    ExecutionMode,
    ExecutionRequest,
    ExecutionStatus,
    execute,
)
from stock_radar_scenario import accept, abstain, challenge
from test_decision_synthesis import _offline
from test_evaluation_baseline import _outcome
from test_evaluation_generalist import _Model as GeneralistModel
from test_risk_evaluation import _tight_exposure_policy


@pytest.mark.parametrize("arm", tuple(Experiment))
def test_cli_dispatches_each_certified_arm(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arm: Experiment,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    assert main([arm.value, "--scenario", "stock_radar_scenario:accept"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["label"] == "SIMULATED"
    assert summary["arms"][0]["arm"] == arm.value
    assert summary["arms"][0]["cumulative_return"] == "0.088"
    explanation = summary["explanations"][0]
    assert explanation["action"] == "BUY" and explanation["primary_reason"]
    assert explanation["risk"]["current_position"] is not None
    assert explanation["proposed_quantity"] == "10"
    assert explanation["gate_status"] == "gate_passed"


@pytest.mark.parametrize(
    ("fixture", "review", "net"),
    [
        ("accept", ReviewOutcome.ACCEPT, ".088"),
        ("abstain", ReviewOutcome.ABSTAIN, ".088"),
        ("challenge", ReviewOutcome.CHALLENGE, "0"),
    ],
)
def test_compare_replays_original_and_final_decisions(
    fixture: str, review: ReviewOutcome, net: str
) -> None:
    factory = {"accept": accept, "abstain": abstain, "challenge": challenge}[
        fixture
    ]
    request = ExecutionRequest(None, ExecutionMode.FIXTURE)
    with factory(request) as (scenario, outcomes):
        first = execute(request, scenario, outcomes)
    with factory(request) as (scenario, outcomes):
        again = execute(request, scenario, outcomes)
    assert first.digest == again.digest
    assert first.comparison and first.comparison.cases[0].review is review
    assert first.comparison.e4.summary.cumulative_return == Decimal(net)
    selected = first.executions[-1]
    assert isinstance(selected, CriticArmResult)
    _assert_review_explanations(selected)


def _assert_review_explanations(selected: CriticArmResult) -> None:
    revision = selected.revision
    assert revision.final is not None
    prior, final = revision.request.original.finding, revision.final.finding
    assert prior.explanation is not None and final.explanation is not None
    assert prior.explanation.evidence and final.explanation.evidence
    assert any(row.stance == "dissent" for row in final.explanation.evidence)
    assert selected.decision.explanation == final.explanation


@pytest.mark.parametrize(
    "selector", ["target", "manifest_digest", "policy_id", "model"]
)
def test_invalid_selectors_fail_before_loading_outcomes(selector: str) -> None:
    request = ExecutionRequest(Experiment.E2, ExecutionMode.FIXTURE)
    with accept(request) as (scenario, _):
        with pytest.raises(ContractError):
            execute(
                replace(request, **{selector: "wrong"}),
                scenario,
                _forbid_outcomes,
            )


def _forbid_outcomes() -> OutcomeBook:
    pytest.fail("unexpected evaluator outcome access")


class UnavailableModel:
    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)


def test_local_failure_surfaces_without_fixture_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ExecutionRequest(
        Experiment.E2, ExecutionMode.OLLAMA, model="fixture:local"
    )
    monkeypatch.setattr(application, "OllamaModel", UnavailableModel)
    with accept(request) as (scenario, outcomes):
        result = execute(request, scenario, outcomes)
    assert result.status is ExecutionStatus.INCOMPLETE
    gate = result.executions[0].decision.gate
    assert (
        gate is not None
        and gate.stop_reason is StopReason.EVIDENCE_UNAVAILABLE
    )


def test_openai_mode_dispatches_without_fixture_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ExecutionRequest(
        Experiment.E2, ExecutionMode.OPENAI, model="gpt-6-luna"
    )
    monkeypatch.setattr(application, "OpenAIModel", UnavailableModel)
    with accept(request) as (scenario, outcomes):
        result = execute(request, scenario, outcomes)
    assert result.status is ExecutionStatus.INCOMPLETE
    assert result.executions[0].decision.issue is not None


def test_cli_accepts_openai_mode_and_model(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(application, "OpenAIModel", UnavailableModel)
    result = main(
        [
            "E2",
            "--scenario",
            "stock_radar_scenario:accept",
            "--mode",
            "openai",
            "--model",
            "gpt-6-luna",
        ]
    )
    assert result == 1
    assert json.loads(capsys.readouterr().out)["mode"] == "openai"


def test_ollama_mode_rejects_openai_model_identifier() -> None:
    request = ExecutionRequest(
        Experiment.E2, ExecutionMode.OLLAMA, model="gpt-6-luna"
    )
    with accept(request) as (scenario, outcomes):
        with pytest.raises(ContractError, match="Ollama mode"):
            execute(request, scenario, outcomes)


def test_risk_veto_is_returned_as_unfilled_application_result() -> None:
    request = ExecutionRequest(Experiment.E1, ExecutionMode.FIXTURE)
    with accept(request) as (fixture, _):
        manifest = replace(
            fixture.manifest,
            risk_policy=_tight_exposure_policy(fixture.manifest.risk_policy),
        )
        scenario = replace(fixture, manifest=manifest)
        result = execute(
            request,
            scenario,
            lambda: OutcomeBook(manifest.digest, (_outcome(manifest, "one"),)),
        )
    assert result.status is ExecutionStatus.INCOMPLETE
    assert result.scores[0].summary.trade_count == 0
    assert result.scores[0].summary.counts.violations > 0


def test_cli_reports_missing_model(capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(
            [
                "E2",
                "--scenario",
                "stock_radar_scenario:accept",
                "--mode",
                "ollama",
            ]
        )
        == 2
    )
    assert "explicit model" in capsys.readouterr().err


def test_evaluator_outcomes_load_after_research() -> None:
    request = ExecutionRequest(Experiment.E2, ExecutionMode.FIXTURE)
    with accept(request) as (scenario, outcomes):
        events: list[str] = []
        model = RecordingFixture(scenario.fixture_model, events)
        fixture = replace(scenario, fixture_model=model)

        def load() -> OutcomeBook:
            assert events == ["model"]
            events.append("outcomes")
            return outcomes()

        result = execute(request, fixture, load)
    assert result.status is ExecutionStatus.COMPLETE
    assert events == ["model", "outcomes"]


class RecordingFixture:
    def __init__(self, model: Model, events: list[str]) -> None:
        self.model = model
        self.events = events

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        assert "outcome:" not in request.prompt
        self.events.append("model")
        return self.model.generate(request, timeout_ms)


def test_cancelled_application_has_no_trade() -> None:
    request = ExecutionRequest(Experiment.E2, ExecutionMode.FIXTURE)
    with accept(request) as (scenario, outcomes):
        result = execute(request, scenario, outcomes, cancelled=lambda: True)
    assert result.status is ExecutionStatus.INCOMPLETE
    assert result.scores[0].summary.trade_count == 0


@pytest.mark.parametrize(
    "action", ["HOLD", "AVOID", "ABSTAIN", "SELL", "TRIM"]
)
def test_generalist_explains_approved_outcomes_and_rejects_other_labels(
    action: str,
) -> None:
    request = ExecutionRequest(
        Experiment.E2, ExecutionMode.FIXTURE, timeout_ms=10
    )
    with accept(request) as (scenario, outcomes):
        fixture = replace(scenario, fixture_model=GeneralistModel(action))
        result = execute(request, fixture, outcomes)
    explanation = result.executions[0].decision.explanation
    assert explanation is not None and explanation.proposed_quantity is None
    expected = action if action in ("HOLD", "AVOID") else "ABSTAIN"
    assert explanation.action.value == expected
    if expected == "ABSTAIN":
        assert explanation.limitations and explanation.primary_reason
    else:
        assert all(row.citation_ids for row in explanation.evidence)
