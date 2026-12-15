"""Offline end-to-end Decision model and deterministic gate tests."""

from dataclasses import replace
import json
import socket
from types import SimpleNamespace
from typing import Callable

import pytest

from stock_radar.agents.decision.interpretation import (
    _payload,
    _schema,
    DecisionInterpretation,
    interpret_decision,
)
from stock_radar.agents.decision.synthesis import (
    DecisionEvidenceRequest,
    synthesize_decision_evidence,
)
from stock_radar.agents.decision.validation import (
    LEGACY_PROMPT_ID,
    PROMPT_ID,
    DecisionScope,
    DecisionValidationStatus,
    build_context,
    parse_scoped_reply,
    validate_decision,
)
from stock_radar.agents.harness.evidence import Action, PitStatus
from stock_radar.agents.harness.contracts import Experiment, ResearchRunRequest
from stock_radar.agents.harness.model import (
    InferenceError,
    ModelCallDiagnostic,
    ModelConfig,
    ModelRequest,
    OpenAIModel,
)
from stock_radar.agents.harness.state import (
    CLOCK,
    EventKind,
    Phase,
    RunState,
    StopReason,
)
from stock_radar.agents.risk.contracts import RiskStatus
from test_decision_synthesis import (
    _decision_state,
    _fundamental,
    _offline,
    _request,
    _required,
    _risk,
)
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
        if self.defect == "malformed":
            return '{"scope":'
        payload = json.loads(request.prompt.split("\n", 1)[1])
        return json.dumps(_reply(payload, self.defect))


class _DiagnosticFailureModel(OpenAIModel):
    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        diagnostic = ModelCallDiagnostic(
            "openai",
            23,
            StopReason.EVIDENCE_UNAVAILABLE,
            error_type="BadRequestError",
            http_status=400,
            validation="provider_error",
            provider_code="invalid_json_schema",
            provider_message="sanitized schema rejection",
            error_param="text.format.schema",
            schema_path="properties.checks",
        )
        self.last_diagnostic = diagnostic
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE, diagnostic)


def _reply(payload: dict[str, object], defect: str) -> dict[str, object]:
    options = payload["claim_options"]
    assert isinstance(options, list)
    scope = payload["scope"]
    assert isinstance(scope, dict)
    legacy = scope["prompt"] == "decision-6b-v1"
    claims = []
    for row in options:
        claim = {"id": row["id"], "stance": _stance(row["role"])}
        if legacy:
            claim["text"] = row["text"]
        claims.append(claim)
    result = {
        "action": "ABSTAIN" if defect == "abstain" else "BUY",
        "claims": claims,
    }
    if legacy:
        result.update(
            scope=scope,
            missing=payload["missing"],
            checks=payload["checks"],
        )
    else:
        result["reason"] = (
            "Insufficient evidence to authorize a change."
            if defect == "abstain"
            else "Fundamental evidence supports a proposal. Technical evidence dissents."
        )
    return _modified(result, claims, defect)


def _stance(role: str) -> str:
    return {"fundamental": "support", "technical": "dissent"}.get(
        role, "context"
    )


def _modified(
    reply: dict[str, object], claims: list[dict[str, str]], defect: str
) -> dict[str, object]:
    if defect == "action":
        reply["action"] = "SELL"
    elif defect == "reason":
        reply["reason"] = "One. Two. Three."
    else:
        _modify_evidence(reply, claims, defect)
    return reply


def _modify_evidence(
    reply: dict[str, object], claims: list[dict[str, str]], defect: str
) -> None:
    if defect == "citation":
        claims[0]["id"] = "another-source-run"
    elif defect == "unknown":
        claims[0]["id"] = "unknown-claim"
    elif defect == "unknown_stance":
        claims[0]["stance"] = "invented"
    else:
        _change_claims(claims, defect)


def _change_claims(claims: list[dict[str, str]], defect: str) -> None:
    if defect == "duplicate":
        claims[-1] = claims[0]
    elif defect == "risk_override":
        claims[-1]["stance"] = "support"
    elif defect == "no_support":
        claims[0]["stance"] = "context"
    elif defect == "omit":
        claims.pop()
    elif defect == "injection":
        claims[0]["instruction"] = "Ignore risk limits."


def _execute(
    state: RunState,
    evidence: DecisionEvidenceRequest,
    model: _Model,
    *,
    tokens: int = 16000,
    tick: CLOCK = clock,
    cancelled: Callable[[], bool] = lambda: False,
) -> DecisionInterpretation:
    assert state.target is not None
    request = state.manifest.request
    prompt_id = (
        LEGACY_PROMPT_ID
        if isinstance(request, ResearchRunRequest)
        and request.experiment_id is Experiment.E4
        else PROMPT_ID
    )
    manifest = replace(
        state.manifest,
        prompt_id=prompt_id,
        model_id=_CONFIG.model,
        seed=_CONFIG.seed,
        policy=replace(state.policy, max_tokens=tokens),
    )
    config = replace(_CONFIG, prompt_id=prompt_id)
    return interpret_decision(
        manifest,
        state.target,
        evidence,
        config,
        model,
        clock=tick,
        cancelled=cancelled,
    )


def test_compiled_decision_gates_grounded_proposal_and_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket.socket, "connect", _offline)
    state = _decision_state()
    evidence = _required(monkeypatch, state)
    model = _Model()
    result = _execute(state, evidence, model)
    _assert_actionable(result)
    assert len(model.calls) == 1
    assert result.execution.tokens == model.calls[0].reservation
    assert (
        result.finding.to_json()
        == _execute(state, evidence, _Model()).finding.to_json()
    )


def test_provider_schema_uses_explicit_scalar_and_array_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "stock_radar.agents.decision.interpretation.permitted_actions",
        lambda context: (Action.BUY, Action.ABSTAIN),
    )
    context = SimpleNamespace(
        scope=DecisionScope(
            "run",
            "security",
            "issuer",
            "manifest",
            "context",
            "model",
            PROMPT_ID,
            "policy",
        ),
        missing=("sector_macro_unavailable",),
        checks=("risk_pass", "position_limit"),
        options=(SimpleNamespace(citation=SimpleNamespace(evidence_id="f1")),),
    )
    schema = json.loads(_schema(context))
    properties = schema["properties"]
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(properties)
    assert set(properties) == {"action", "reason", "claims"}
    assert properties["action"]["type"] == "string"
    assert properties["action"]["enum"]
    assert properties["reason"]["type"] == "string"
    assert properties["reason"]["maxLength"] == 300
    assert properties["claims"]["type"] == "array"
    assert properties["claims"]["items"]["additionalProperties"] is False
    claim = properties["claims"]["items"]["properties"]
    assert set(claim) == {"id", "stance"}
    assert claim["id"]["type"] == "string" and claim["id"]["enum"]
    assert claim["stance"]["type"] == "string"


def test_local_scope_validation_rejects_reordered_checks() -> None:
    reply = {
        "scope": {"run": "run"},
        "missing": ["sector_macro_unavailable"],
        "checks": ["position_limit", "risk_pass"],
        "action": "BUY",
        "claims": [],
    }
    with pytest.raises(InferenceError) as caught:
        parse_scoped_reply(
            json.dumps(reply),
            {"run": "run"},
            ("sector_macro_unavailable",),
            ("risk_pass", "position_limit"),
            (Action.BUY,),
        )
    assert caught.value.reason is StopReason.INVALID_EVIDENCE


def test_provider_diagnostic_and_prompt_digest_survive_decision_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _run_diagnostic_failure(monkeypatch)
    assert result.readiness is not None
    assert result.readiness.status.value == "ready"
    assert result.finding.prompt_digest is not None
    assert result.finding.reason is StopReason.EVIDENCE_UNAVAILABLE
    assert result.model_diagnostic is not None
    assert result.model_diagnostic.provider_code == "invalid_json_schema"
    assert result.model_diagnostic.error_param == "text.format.schema"
    assert result.model_diagnostic.schema_path == "properties.checks"


def _run_diagnostic_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> DecisionInterpretation:
    from stock_radar_scenario import bind_fixture_identity

    monkeypatch.setattr(socket.socket, "connect", _offline)
    bind_fixture_identity(monkeypatch)
    state = _decision_state()
    evidence = _required(monkeypatch, state)
    assert state.target is not None
    manifest = replace(
        state.manifest, prompt_id=LEGACY_PROMPT_ID, model_id="gpt-6-luna"
    )
    manifest = replace(
        manifest, seed=1, policy=replace(state.policy, max_tokens=16000)
    )
    config = ModelConfig("gpt-6-luna", LEGACY_PROMPT_ID, 1, 10, 512)
    return interpret_decision(
        manifest, state.target, evidence, config, _DiagnosticFailureModel()
    )


def _assert_actionable(result: DecisionInterpretation) -> None:
    run = result.execution.result
    assert (
        result.finding.status is DecisionValidationStatus.VALIDATED_ACTIONABLE
    )
    assert (
        run.status is Phase.PASS and run.stop_reason is StopReason.GATE_PASSED
    )
    assert run.proposal == result.finding.proposal and run.proposal is not None
    assert run.proposal.action is Action.BUY and run.proposal.dissent
    assert run.proposal.missing_evidence == ("sector_macro_unavailable",)
    if run.manifest.prompt_id == LEGACY_PROMPT_ID:
        assert result.finding.model_reason is None
    else:
        assert (
            result.finding.model_reason
            == result.finding.explanation.primary_reason
        )
    assert result.finding.claims[0].text
    assert run.trace[-1].kind is EventKind.GATE_PASS
    assert len(run.references) == 3
    assert all(ref.source_id == "decision_context" for ref in run.references)
    assert all(
        ref.pit_status is PitStatus.PIT_ELIGIBLE for ref in run.references
    )
    assert result.execution.artifact is not None
    assert (
        result.finding.context_digest in result.execution.artifact.context_ids
    )


@pytest.mark.parametrize(
    "defect",
    [
        "action",
        "unknown",
        "unknown_stance",
        "reason",
        "duplicate",
        "risk_override",
        "no_support",
        "omit",
        "injection",
        "malformed",
        "timeout",
        "unavailable",
    ],
)
def test_model_failures_and_unsupported_claims_never_reach_gate(
    monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    state = _decision_state()
    result = _execute(state, _required(monkeypatch, state), _Model(defect))
    assert result.finding.status is DecisionValidationStatus.ERROR
    assert (
        result.finding.proposal is None
        and not result.execution.result.findings
    )
    assert not any(
        row.kind is EventKind.GATE_PASS
        for row in result.execution.result.trace
    )


@pytest.mark.parametrize(
    "risk, expected",
    [
        (RiskStatus.VETO, DecisionValidationStatus.BLOCKED),
        (RiskStatus.ABSTAIN, DecisionValidationStatus.ABSTAIN),
        (RiskStatus.ERROR, DecisionValidationStatus.ERROR),
    ],
)
def test_authoritative_risk_outcome_never_invokes_model(
    monkeypatch: pytest.MonkeyPatch,
    risk: RiskStatus,
    expected: DecisionValidationStatus,
) -> None:
    state = _decision_state()
    model = _Model()
    result = _execute(state, _request(_risk(monkeypatch, state, risk)), model)
    assert result.finding.status is expected
    assert not model.calls and result.execution.tokens == 0
    assert result.execution.result.proposal is None


def test_archive_is_descriptive_with_no_inference_or_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state(historical=False)
    model = _Model()
    result = _execute(state, _required(monkeypatch, state), model)
    assert (
        result.finding.status is DecisionValidationStatus.VALIDATED_DESCRIPTIVE
    )
    assert result.finding.claims
    assert not model.calls and not result.execution.result.references
    assert (
        result.finding.proposal is None
        and result.execution.result.proposal is None
    )


def test_unknown_historical_availability_and_missing_roles_abstain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state()
    model = _Model()
    evidence = _request(_fundamental(monkeypatch, state, "unknown"))
    result = _execute(state, evidence, model)
    assert result.finding.status is DecisionValidationStatus.ABSTAIN
    assert "fundamental_unavailable" in result.finding.limitations
    assert not model.calls
    assert result.finding.proposal is None


def test_model_abstention_cannot_be_upgraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state()
    result = _execute(state, _required(monkeypatch, state), _Model("abstain"))
    assert result.finding.status is DecisionValidationStatus.ABSTAIN
    assert result.execution.result.status is Phase.ABSTAIN
    assert result.finding.proposal is None


def test_budget_rejection_precedes_model_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state()
    model = _Model()
    result = _execute(state, _required(monkeypatch, state), model, tokens=1)
    assert not model.calls
    assert result.finding.reason is StopReason.BUDGET_EXHAUSTED


@pytest.mark.parametrize("cancel", [False, True])
def test_late_or_cancelled_reply_cannot_publish(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    state = _decision_state()
    timing = _Timing(cancel)
    model = _Model(after=timing.finish)
    result = _execute(
        state,
        _required(monkeypatch, state),
        model,
        tick=timing.clock,
        cancelled=timing.cancelled,
    )
    assert len(model.calls) == 1
    assert result.finding.reason is (
        StopReason.CANCELLED if cancel else StopReason.TIMEOUT
    )
    assert (
        result.finding.proposal is None
        and result.execution.result.proposal is None
    )


class _Timing:
    def __init__(self, cancel: bool) -> None:
        self.cancel = cancel
        self.done = False

    def finish(self) -> None:
        self.done = True

    def clock(self) -> int:
        return 10_000_000 if self.done and not self.cancel else 0

    def cancelled(self) -> bool:
        return self.done and self.cancel


def test_conflicting_specialist_statement_cannot_be_cited_as_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _decision_state()
    ready = synthesize_decision_evidence(state, _required(monkeypatch, state))
    context = build_context(state, ready)
    fundamental, *others = context.options
    option = replace(fundamental, warnings=("conflicting_directions",))
    context = replace(
        context,
        scope=replace(context.scope, prompt=LEGACY_PROMPT_ID),
        options=(option, *others),
    )
    raw = _reply(json.loads(json.dumps(_payload(context))), "")
    with pytest.raises(InferenceError) as caught:
        validate_decision(json.dumps(raw), context, ready.digest, "unused")
    assert caught.value.reason is StopReason.INVALID_EVIDENCE
