"""Compact research wire contract and safe local diagnostics, all offline."""

from dataclasses import replace
import json
import pytest
from stock_radar.agents.decision import research_policy as policy
from stock_radar.agents.decision.interpretation import _model_request
from stock_radar.agents.decision.validation import (
    restore_decision_context,
    validate_decision,
)
from stock_radar.agents.evaluation.policy_research import with_research_policy
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.harness.model import ModelConfig, OpenAIModel
from stock_radar.application import ExecutionMode, ExecutionRequest, execute
from policy_scenarios import SPECS, factory
from test_openai_model import FakeClient, FakeResponses, _response


class CompactModel:
    def __init__(self, delegate):
        self.delegate = delegate

    def generate(self, request, timeout_ms):
        reply = self.delegate.generate(request, timeout_ms)
        if request.config.prompt_id == policy.PROMPT_ID:
            return json.dumps(compact(json.loads(reply)))
        return reply


def compact(data):
    return {
        k: data[k] for k in ("action", "reason", "claims", "change_conditions")
    }


@pytest.fixture(scope="module")
def ready_context():
    request = ExecutionRequest(
        Experiment.E3, ExecutionMode.FIXTURE, max_output_tokens=1024
    )
    with factory(request, SPECS[0]) as (scenario, book):
        scenario = with_research_policy(scenario)
        result = execute(
            request,
            scenario,
            lambda: replace(
                book(), experiment_digest=scenario.manifest.digest
            ),
        )
        item = result.executions[0].interpretation
        manifest = item.execution.result.manifest
        context = restore_decision_context(
            manifest, item.execution.result.target, item.readiness
        )
        config = ModelConfig(
            manifest.model_id, manifest.prompt_id, manifest.seed, 60000, 1024
        )
        reply = json.loads(
            scenario.fixture_model.generate(
                _model_request(context, config), 60000
            )
        )
        return context, compact(reply), item.finding


@pytest.mark.parametrize(
    "reason", ["First. Second. Third.", "Two lines\nwith evidence."]
)
def test_schema_and_python_allow_formatted_concise_reason(
    ready_context, reason
):
    context, data, finding = ready_context
    result = validate_decision(
        json.dumps({**data, "reason": reason}),
        context,
        finding.readiness_digest,
        finding.prompt_digest,
    )
    assert result.reasoning.supporting_evidence
    assert (
        result.reasoning.material_uncertainty == policy.disclosures(context)[0]
    )


@pytest.mark.parametrize(
    "field,value,path",
    [
        ("reason", "   ", "$.reason"),
        ("reason", 42, "$.reason"),
        ("reason", "x" * 301, "$.reason"),
        ("action", "FREE_MONEY", "$.action"),
        ("change_conditions", ["invented"], "$.change_conditions"),
    ],
)
def test_bad_compact_fields_have_safe_diagnostic_paths(
    ready_context, field, value, path
):
    context, data, finding = ready_context
    with pytest.raises(policy.ResearchResponseError) as caught:
        validate_decision(
            json.dumps({**data, field: value}),
            context,
            finding.readiness_digest,
            finding.prompt_digest,
        )
    assert caught.value.path == path
    assert caught.value.actual == type(value).__name__


def test_schema_only_requests_reasoning_fields(ready_context):
    context, _, _ = ready_context
    schema = json.loads(
        _model_request(
            context,
            ModelConfig("gpt-6-luna", policy.PROMPT_ID, 7, 60000, 1024),
        ).schema_json
    )
    assert set(schema["required"]) == {
        "action",
        "reason",
        "claims",
        "change_conditions",
    }
    assert schema["additionalProperties"] is False
    assert schema["properties"]["reason"]["minLength"] == 1


@pytest.mark.parametrize(
    "key,action",
    [
        ("strong_both", "BUY"),
        ("existing_mixed", "HOLD"),
        ("existing_partial_deterioration", "TRIM"),
        ("existing_deteriorating", "SELL"),
        ("weak_both", "AVOID"),
        ("missing_technical", "ABSTAIN"),
    ],
)
def test_existing_actions_preserved(key, action):
    request = ExecutionRequest(
        Experiment.E4, ExecutionMode.FIXTURE, max_output_tokens=1024
    )
    with factory(request, next(s for s in SPECS if s.key == key)) as (
        scenario,
        book,
    ):
        scenario = with_research_policy(scenario)
        scenario = replace(
            scenario, fixture_model=CompactModel(scenario.fixture_model)
        )
        result = execute(
            request,
            scenario,
            lambda: replace(
                book(), experiment_digest=scenario.manifest.digest
            ),
        )
    assert result.executions[0].decision.explanation.action.value == action


@pytest.mark.parametrize("exhausted", [False, True])
def test_openai_failure_diagnostic_and_portfolio_status(
    monkeypatch, ready_context, exhausted
):
    import stock_radar.application as application

    _, data, _ = ready_context
    response = _response(
        json.dumps({**data, "reason": 42}),
        status="incomplete" if exhausted else "completed",
        reason="max_output_tokens" if exhausted else None,
    )
    model = OpenAIModel(FakeClient(FakeResponses(response)))
    monkeypatch.setattr(application, "_provider_model", lambda mode: model)
    request = ExecutionRequest(
        Experiment.E4,
        ExecutionMode.OPENAI,
        model="gpt-6-luna",
        max_output_tokens=1024,
    )
    with factory(
        request,
        next(s for s in SPECS if s.key == "existing_partial_deterioration"),
    ) as (scenario, book):
        scenario = with_research_policy(scenario)
        result = execute(
            request,
            scenario,
            lambda: replace(
                book(), experiment_digest=scenario.manifest.digest
            ),
        )
    assert result.status.value == "incomplete"
    original = result.executions[0].revision.request.original
    diagnostic = original.model_diagnostic
    assert diagnostic.response_status == (
        "incomplete" if exhausted else "completed"
    )
    assert diagnostic.output_tokens is not None
    if exhausted:
        assert original.finding.reason.value == "budget_exhausted"
    else:
        assert diagnostic.schema_path == "$.reason"
        assert diagnostic.validation == "local_failed"
        assert diagnostic.actual_type == "int"
    assert result.executions[0].revision.request.critique.execution is None


def test_intentional_abstention_is_valid_and_not_execution_failure(
    ready_context,
):
    context, data, finding = ready_context
    data = {
        **data,
        "action": "ABSTAIN",
        "reason": "Material uncertainty prevents a supported recommendation.",
        "claims": [{**c, "stance": "context"} for c in data["claims"]],
    }
    result = validate_decision(
        json.dumps(data),
        context,
        finding.readiness_digest,
        finding.prompt_digest,
    )
    assert result.status.value == "abstain"
    assert result.reason is None


def test_unknown_evidence_rejected_at_exact_path(ready_context):
    context, data, finding = ready_context
    data = {
        **data,
        "claims": [
            {**c, "id": "invented"} if index == 0 else c
            for index, c in enumerate(data["claims"])
        ],
    }
    with pytest.raises(policy.ResearchResponseError) as caught:
        validate_decision(
            json.dumps(data),
            context,
            finding.readiness_digest,
            finding.prompt_digest,
        )
    assert caught.value.path == "$.claims[0].id"
    assert caught.value.reason.value == "invalid_evidence"
