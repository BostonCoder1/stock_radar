"""Exercise trusted Risk findings and the compiled specialist handoff."""

from dataclasses import replace
from decimal import Decimal

import pytest

from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import FindingStatus
from stock_radar.agents.harness.memory import WithinRunMemory
from stock_radar.agents.harness.model import InferenceError
from stock_radar.agents.harness.orchestration import (
    ModelStep,
    RunExecution,
    ToolStep,
    WorkflowScript,
    run_script,
)
from stock_radar.agents.harness.state import (
    EventKind,
    RunState,
    StepEvent,
    StopReason,
    advance,
    plan_run,
)
from stock_radar.agents.risk.contracts import (
    EvidenceStamp,
    RiskReason,
    RiskStatus,
)
from stock_radar.agents.risk.findings import (
    RiskFinding,
    RiskFindingRequest,
    build_risk_finding,
    prepare_risk_finding,
    validate_risk_finding,
)
from test_risk_evaluation import (
    CIK,
    _cert,
    _fixture,
    _register,
    _tight_exposure_policy,
)
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import PriceArgs, ReadTarget, ToolId
from test_sector_context_analysis import _days, _reader
from test_tool_gateway import AAPL, CUTOFF, DAY, clock


def _case(
    *, historical: bool = True, defect: str = "", allowed: bool = True
) -> tuple[RunState, RiskFindingRequest]:
    baseline, risk_policy, proposal, data = _fixture(historical, defect)
    roles = (
        (*baseline.policy.allowed_roles, Role.RISK)
        if allowed
        else baseline.policy.allowed_roles
    )
    policy = replace(baseline.policy, allowed_roles=roles)
    manifest = replace(baseline.manifest, policy=policy)
    planned = plan_run(manifest.request, policy, manifest, clock=clock)
    event = StepEvent(
        baseline.request.run_id, "preflight", 1, EventKind.PREFLIGHT
    )
    state = _register(
        advance(planned, event, target=baseline.target, clock=clock), data
    )
    return state, RiskFindingRequest(
        risk_policy, proposal, data, _cert(state, risk_policy, data)
    )


def test_pass_is_bound_to_source_and_replays_identically() -> None:
    state, request = _case()
    first = build_risk_finding(state, request)
    second = build_risk_finding(state, request)
    assert first.assessment.status is RiskStatus.PASS
    assert first.finding.status is FindingStatus.AVAILABLE
    assert first.finding.signal is None and first.finding.score is None
    assert first.citations and all(
        ref.is_admissible(state.manifest) for ref in first.citations
    )
    assert first.finding.evidence_ids == tuple(
        ref.evidence_id for ref in first.citations
    )
    assert first.to_json() == second.to_json()
    assert validate_risk_finding(first, second) is second


def test_missing_advisory_and_required_inputs_do_not_erase_veto() -> None:
    state, request = _case()
    policy = _tight_exposure_policy(request.policy)
    inputs = replace(request.inputs, sectors=None)
    request = replace(
        request,
        policy=policy,
        inputs=inputs,
        certification=_cert(state, policy, inputs),
    )
    finding = build_risk_finding(state, request)
    assert finding.assessment.status is RiskStatus.VETO
    assert finding.assessment.not_evaluable and finding.assessment.violations
    assert finding.finding.status is FindingStatus.BLOCKED
    assert finding.finding.signal is None


@pytest.mark.parametrize("defect", ["future", "unknown"])
def test_pit_failure_cannot_be_cited(defect: str) -> None:
    finding = build_risk_finding(*_case(defect=defect))
    assert finding.assessment.status is RiskStatus.ABSTAIN
    assert (
        finding.assessment.not_evaluable[0].reason is RiskReason.PIT_INELIGIBLE
    )
    assert not finding.finding.evidence_ids


def test_archive_is_descriptive() -> None:
    finding = build_risk_finding(*_case(historical=False))
    assert finding.assessment.status is RiskStatus.ABSTAIN
    assert finding.finding.as_of is None and finding.finding.signal is None
    assert "archive_descriptive_only" in finding.finding.warnings


def test_wrong_proposal_target_is_an_independent_error() -> None:
    state, request = _case()
    proposal = replace(request.proposal, security_id="other-security")
    finding = build_risk_finding(state, replace(request, proposal=proposal))
    assert finding.assessment.status is RiskStatus.ERROR
    assert not finding.citations


@pytest.mark.parametrize(
    "field",
    [
        "rationale",
        "evidence_ids",
        "manifest_digest",
        "policy_digest",
        "metric",
        "limit",
    ],
)
def test_rejects_modified_claims_even_with_original_digest(field: str) -> None:
    expected = _veto()
    with pytest.raises(InferenceError) as caught:
        validate_risk_finding(_modified(expected, field), expected)
    assert caught.value.reason is StopReason.INVALID_EVIDENCE


def _veto() -> RiskFinding:
    state, request = _case()
    policy = _tight_exposure_policy(request.policy)
    return build_risk_finding(
        state,
        replace(
            request,
            policy=policy,
            certification=_cert(state, policy, request.inputs),
        ),
    )


def _modified(expected: RiskFinding, field: str) -> RiskFinding:
    if field == "rationale":
        return replace(
            expected,
            finding=replace(
                expected.finding, rationale="Model says all checks passed."
            ),
        )
    if field == "evidence_ids":
        return replace(
            expected,
            finding=replace(expected.finding, evidence_ids=("invented",)),
        )
    if field == "manifest_digest":
        return replace(expected, manifest_digest="a" * 64)
    if field == "policy_digest":
        return replace(expected, policy_digest="b" * 64)
    return _modified_measurement(expected, field)


def _modified_measurement(expected: RiskFinding, field: str) -> RiskFinding:
    if field == "metric":
        row, *others = expected.metrics.metrics
        return replace(
            expected,
            metrics=replace(
                expected.metrics,
                metrics=(replace(row, value=Decimal(42)), *others),
            ),
        )
    violation = expected.assessment.violations[0]
    limit = replace(violation.constraint, limit=Decimal(42))
    assessment = replace(
        expected.assessment, violations=(replace(violation, constraint=limit),)
    )
    return replace(
        expected, metrics=replace(expected.metrics, assessment=assessment)
    )


@pytest.mark.parametrize("allowed", [True, False])
def test_compiled_graph_uses_risk_specialist_budget_and_role(
    allowed: bool,
) -> None:
    state, request = _case(allowed=allowed)
    assert state.target is not None
    inputs = replace(request.inputs, portfolio=None, market=None, sectors=None)

    def prepare(run: RunState, memory: WithinRunMemory) -> ModelStep:
        return prepare_risk_finding(
            run, replace(request, inputs=inputs, certification=None)
        )[1]

    result = run_script(
        state.manifest,
        WorkflowScript(state.target, (), None),
        clock=clock,
        model_preparer=prepare,
    )
    _assert_role_outcome(result, allowed)


def _assert_role_outcome(result: RunExecution, allowed: bool) -> None:
    if allowed:
        assert (
            result.steps == 1 and result.tokens == 0 and result.tool_calls == 0
        )
        assert result.result.findings[0].role is Role.RISK
        assert result.result.findings[0].status is FindingStatus.UNAVAILABLE
        assert result.result.stop_reason is StopReason.RETRIEVAL_ONLY
    else:
        assert result.result.stop_reason is StopReason.PERMISSION_DENIED
        assert not result.result.findings and result.steps == 0


def test_conflicting_revisions_remain_an_error() -> None:
    finding = build_risk_finding(*_case(defect="revision"))
    assert finding.assessment.status is RiskStatus.ERROR
    assert (
        finding.assessment.not_evaluable[0].reason
        is RiskReason.REVISION_CONFLICT
    )
    assert not finding.citations


def _registered_market(
    run: RunState, request: RiskFindingRequest
) -> RiskFindingRequest:
    market = request.inputs.market
    assert market is not None and len(run.references) == 1
    stamp = EvidenceStamp(run.references[0], CUTOFF)
    market = replace(market, price=Decimal(1), stamp=stamp)
    inputs = replace(
        request.inputs, market=market, portfolio=None, sectors=None
    )
    return replace(
        request,
        inputs=inputs,
        certification=_cert(run, request.policy, inputs),
    )


@pytest.mark.parametrize("max_steps", [1, 4])
def test_compiled_graph_keeps_certified_veto_and_enforces_budget(
    monkeypatch: pytest.MonkeyPatch, max_steps: int
) -> None:
    state, request = _case()
    assert state.target is not None
    monkeypatch.setattr(
        gateway,
        "verified_target",
        lambda database, target: ReadTarget(
            CIK, AAPL, "AAPL", "XNAS", DAY, "fixture-aapl-binding"
        ),
    )
    manifest = replace(
        state.manifest, policy=replace(state.policy, max_steps=max_steps)
    )
    monkeypatch.setattr(gateway, "_read_tool", _reader(_days(1), True, ""))
    step = _price_step()

    def prepare(run: RunState, memory: WithinRunMemory) -> ModelStep:
        finding, handoff = prepare_risk_finding(
            run, _registered_market(run, request)
        )
        assert finding.assessment.status is RiskStatus.VETO
        return handoff

    result = run_script(
        manifest,
        WorkflowScript(state.target, (step,), None),
        clock=clock,
        model_preparer=prepare,
    )
    _assert_veto_handoff(result, max_steps)


def _assert_veto_handoff(result: RunExecution, max_steps: int) -> None:
    if max_steps == 1:
        assert result.result.stop_reason is StopReason.BUDGET_EXHAUSTED
        assert not result.result.findings
        return
    assert result.steps == 2 and result.tokens == 0 and result.tool_calls == 1
    (finding,) = result.result.findings
    assert finding.status is FindingStatus.BLOCKED and finding.signal is None
    assert finding.evidence_ids == tuple(
        ref.evidence_id for ref in result.result.references
    )
    assert result.result.proposal is None


def _price_step() -> ToolStep:
    return ToolStep(
        Role.TECHNICAL,
        ToolId.CANONICAL_PRICES,
        PriceArgs(DAY, DAY, revision_id="revision"),
    )
