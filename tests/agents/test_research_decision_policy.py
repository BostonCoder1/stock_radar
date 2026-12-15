"""The opt-in policy preserves mandatory gates and scopes all model reasoning."""

from dataclasses import asdict, replace
import json
import pytest

from stock_radar.agents.decision import research_policy as policy
from stock_radar.agents.decision.interpretation import _model_request
from stock_radar.agents.decision.validation import (
    ResearchDecisionFinding,
    permitted_actions,
    restore_decision_context,
    validate_decision,
    verify_policy_reasoning,
)
from stock_radar.agents.evaluation.policy_research import with_research_policy
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.harness.evidence import Action
from stock_radar.agents.harness.model import InferenceError, ModelConfig
from stock_radar.application import ExecutionMode, ExecutionRequest, execute
from policy_scenarios import SPECS, EvidenceScript, factory


@pytest.fixture(scope="module")
def context():
    request = ExecutionRequest(
        Experiment.E3, ExecutionMode.FIXTURE, max_output_tokens=1024
    )
    with factory(request, SPECS[0]) as (original, book):
        scenario = with_research_policy(original)
        result = execute(
            request,
            scenario,
            lambda: replace(
                book(), experiment_digest=scenario.manifest.digest
            ),
        )
    item = result.executions[0].interpretation
    manifest = item.execution.result.manifest
    ctx = restore_decision_context(
        manifest, item.execution.result.target, item.readiness
    )
    config = ModelConfig(
        manifest.model_id, manifest.prompt_id, manifest.seed, 1000, 1024
    )
    reply = EvidenceScript().generate(_model_request(ctx, config), 1000)
    return ctx, reply, item.finding


def test_optional_disclosures_do_not_replace_mandatory_readiness(context):
    ctx, reply, finding = context
    assert ctx.missing == ("sector_macro_unavailable",)
    payload = policy.payload(ctx)
    assert payload["evidence_classification"]["mandatory_available"] == (
        "fundamental",
        "technical",
        "risk",
    )
    assert "sector_macro_unavailable" in payload["missing_information"]
    assert isinstance(finding, ResearchDecisionFinding)
    assert finding.version == policy.VERSION
    assert finding.reasoning.policy_id == policy.POLICY_ID
    verify_policy_reasoning(ctx, finding)
    result = validate_decision(
        reply, ctx, finding.readiness_digest, finding.prompt_digest
    )
    assert result.proposal.action is Action.BUY
    assert (
        result.explanation is None
    )  # explanation is published only after the final gate


def test_new_research_fields_are_not_injected_into_legacy_manifests():
    request = ExecutionRequest(Experiment.E3, ExecutionMode.FIXTURE)
    with factory(request, SPECS[0]) as (original, book):
        changed = with_research_policy(original)
        assert changed.manifest.digest != original.manifest.digest
        assert changed.inputs == original.inputs
        assert changed.manifest.risk_policy == original.manifest.risk_policy
        assert changed.manifest.cases == original.manifest.cases
        for arm in (Experiment.E1, Experiment.E2):
            assert next(
                row for row in changed.manifest.arms if row.arm is arm
            ) == next(row for row in original.manifest.arms if row.arm is arm)


@pytest.mark.parametrize(
    "defect",
    [
        "missing_disclosure",
        "invented_condition",
        "invented_support",
        "risk_support",
        "invented_action",
        "copy_scope",
        "missing_reasoning",
    ],
)
def test_invalid_model_outputs_fail_closed(context, defect):
    ctx, reply, finding = context
    data = json.loads(reply)
    if defect == "missing_disclosure":
        data["material_uncertainty"] = []
    if defect == "invented_condition":
        data["change_conditions"] = ["profit_guaranteed"]
    if defect == "invented_support":
        data["supporting_evidence"].append("fabricated")
    if defect == "risk_support":
        next(
            row
            for row in data["claims"]
            if row["id"]
            == next(
                o.citation.evidence_id
                for o in ctx.options
                if o.role.value == "risk"
            )
        )["stance"] = "support"
    if defect == "invented_action":
        data["action"] = "SELL"
    if defect == "copy_scope":
        data["scope"] = asdict(ctx.scope)
    if defect == "missing_reasoning":
        del data["change_conditions"]
    with pytest.raises(InferenceError):
        validate_decision(
            json.dumps(data),
            ctx,
            finding.readiness_digest,
            finding.prompt_digest,
        )


def test_hold_requires_a_positive_verified_position(context):
    ctx, _, _ = context
    risk = ctx.bundle.risk_assessment
    flat = replace(
        ctx,
        bundle=replace(
            ctx.bundle, risk_assessment=replace(risk, current_position=None)
        ),
    )
    assert Action.HOLD not in permitted_actions(flat)
    assert Action.SELL not in permitted_actions(flat)
    assert Action.TRIM not in permitted_actions(flat)
    assert Action.AVOID in permitted_actions(flat)
    assert Action.HOLD in permitted_actions(ctx)


def test_unknown_reasoning_is_not_accepted_by_critic_reread(context):
    ctx, _, finding = context
    invalid = replace(
        finding,
        reasoning=replace(finding.reasoning, opposing_evidence=("invented",)),
    )
    with pytest.raises(InferenceError):
        verify_policy_reasoning(ctx, invalid)


@pytest.mark.parametrize("key", ["missing_technical", "risk_veto"])
def test_mandatory_failures_prevent_decision_and_critic_calls(key):
    spec = next(s for s in SPECS if s.key == key)
    request = ExecutionRequest(
        Experiment.E4, ExecutionMode.FIXTURE, max_output_tokens=1024
    )
    with factory(request, spec) as (base, book):
        scenario = with_research_policy(base)
        result = execute(
            request,
            scenario,
            lambda: replace(
                book(), experiment_digest=scenario.manifest.digest
            ),
        )
    row = result.executions[0]
    assert row.decision.explanation.action is Action.ABSTAIN
    assert row.revision.request.critique.execution is None
    assert row.revision.request.original.model_diagnostic is None
    assert not any(
        c["prompt"] == policy.PROMPT_ID for c in scenario.fixture_model.calls
    )


def test_live_scenario_preparation_does_not_install_an_offline_network_block():
    import socket

    original = socket.socket.connect
    request = ExecutionRequest(
        Experiment.E3, ExecutionMode.OPENAI, model="gpt-test"
    )
    with factory(request, SPECS[0]):
        assert socket.socket.connect is original


def test_grounded_critic_challenge_has_one_validated_bounded_revision():
    request = ExecutionRequest(
        Experiment.E4, ExecutionMode.FIXTURE, max_output_tokens=1024
    )
    with factory(request, SPECS[-1]) as (base, book):
        scenario = with_research_policy(base)
        result = execute(
            request,
            scenario,
            lambda: replace(
                book(), experiment_digest=scenario.manifest.digest
            ),
        )
    row = result.executions[0]
    assert row.revision.request.critique.review.outcome.value == "challenge"
    assert row.revision.status.value == "revised"
    assert row.revision.audit.revision_count == 1
    assert row.decision.gate.status.value == "pass"
    assert row.decision.explanation.action is Action.HOLD
    assert (
        sum(
            call["prompt"] == policy.PROMPT_ID
            for call in scenario.fixture_model.calls
        )
        == 2
    )
    assert row.revision.request.critique.execution is not None


def test_e3_never_runs_the_e4_critic():
    request = ExecutionRequest(
        Experiment.E3, ExecutionMode.FIXTURE, max_output_tokens=1024
    )
    with factory(request, SPECS[-1]) as (base, book):
        scenario = with_research_policy(base)
        result = execute(
            request,
            scenario,
            lambda: replace(
                book(), experiment_digest=scenario.manifest.digest
            ),
        )
    assert result.executions[0].decision.explanation.action is Action.HOLD
    assert not any(
        call["prompt"].startswith("critic-")
        for call in scenario.fixture_model.calls
    )


def test_new_policy_cannot_be_smuggled_into_an_original_manifest():
    from stock_radar.agents.decision.interpretation import _authorized_prompt
    from stock_radar.agents.harness.contracts import ContractError

    request = ExecutionRequest(Experiment.E3, ExecutionMode.FIXTURE)
    with factory(request, SPECS[0]) as (scenario, book):
        original = scenario.manifest.run_manifest(
            scenario.manifest.cases[0].case_id, Experiment.E3
        )
        with pytest.raises(ContractError, match="explicit versioned manifest"):
            _authorized_prompt(replace(original, prompt_id=policy.PROMPT_ID))
