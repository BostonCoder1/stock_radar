"""Certified portfolio workflows through the real Decision and Risk graphs."""

from dataclasses import replace
from decimal import Decimal
from datetime import timedelta
from functools import partial
import json
from typing import Callable

import pytest

from stock_radar.agents.decision.synthesis import SpecialistHandoff
from stock_radar.agents.evaluation.contracts import EvaluationCase, OutcomeBook
from stock_radar.agents.evaluation.critic_arm import CriticArmResult
from stock_radar.agents.evaluation.multi_agent import (
    MultiAgentRequest,
    SpecialistOperation,
)
from stock_radar.agents.evaluation.portfolio import (
    PortfolioBalance,
    PortfolioOpening,
    _fill,
    validate_portfolio_opening,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.evidence import Action, PORTFOLIO_VERSION
from stock_radar.agents.harness.model import ModelRequest
from stock_radar.agents.harness.orchestration import (
    ModelStep,
    ToolStep,
    WorkflowScript,
    run_script,
)
from stock_radar.agents.harness.state import CLOCK, RunState
from stock_radar.agents.risk.contracts import MarkedPosition, RiskProposal
from stock_radar.agents.risk.findings import (
    RiskFinding,
    RiskFindingRequest,
    prepare_risk_finding,
)
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import PriceArgs, ToolId
from stock_radar.application import (
    CertifiedScenario,
    ExecutionMode,
    ExecutionRequest,
    ExecutionResult,
    execute,
)
from test_critic_interpretation import _Model as CriticModel
from test_decision_interpretation import _reply
from test_decision_synthesis import _certified_inputs
from test_evaluation_baseline import _outcome
from test_evaluation_critic_arm import _paired
from test_evaluation_multi_agent import _operations
from test_risk_evaluation import _cert
from test_sector_context_analysis import _days, _reader
from test_tool_gateway import CUTOFF, DAY


class PortfolioModel:
    def __init__(self, action: Action, critic: str = "accept") -> None:
        self.action = action
        self.critic = critic

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        data = json.loads(request.prompt.split("\n", 1)[1])
        if "challenge_options" in data:
            return CriticModel(self.critic).generate(
                request, min(timeout_ms, 10)
            )
        if "metrics" in data:
            return json.dumps(
                {
                    "action": self.action.value,
                    "reason": "The certified metrics support this action.",
                }
            )
        if "claim_options" in data and "scope" not in data:
            return json.dumps({"claims": data["claim_options"][:1]})
        if "claims" in data:
            return json.dumps(
                {
                    key: data[key]
                    for key in ("scope", "missing", "checks", "claims")
                }
                | {"action": self.action.value}
            )
        reply = _reply(data, "")
        reply["action"] = (
            "HOLD" if "revision_feedback" in data else self.action.value
        )
        return json.dumps(reply)


def _portfolio_pair(
    patch: pytest.MonkeyPatch, action: Action, quantity: str, available: str
) -> MultiAgentRequest:
    original = _paired(patch)
    inputs = original.inputs
    assert inputs.risk.portfolio is not None and inputs.risk.market is not None
    security = inputs.risk.security_id
    owned = MarkedPosition(
        security, Decimal(20), Decimal(10), Decimal(available), Decimal(8)
    )
    portfolio = replace(inputs.risk.portfolio, positions=(owned,))
    snapshot = replace(inputs.risk, portfolio=portfolio)
    inputs = replace(
        inputs,
        risk=snapshot,
        position_action=action,
        position_quantity=Decimal(quantity),
    )
    case = replace(original.manifest.cases[0], inputs_digest=inputs.digest)
    manifest = replace(
        original.manifest, schema_version=PORTFOLIO_VERSION, cases=(case,)
    )
    return replace(original, manifest=manifest, inputs=inputs)


def _risk_step(
    request: MultiAgentRequest,
    findings: list[RiskFinding],
    run: RunState,
    memory: object,
) -> ModelStep:
    data = _certified_inputs(run, request.inputs.risk)
    policy = request.manifest.risk_policy
    quantity = request.inputs.position_quantity
    assert quantity is not None
    proposal = RiskProposal(
        run.request.run_id,
        policy.portfolio_id,
        data.security_id,
        quantity,
        request.inputs.position_action,
    )
    finding, step = prepare_risk_finding(
        run,
        RiskFindingRequest(policy, proposal, data, _cert(run, policy, data)),
    )
    findings.append(finding)
    return step


def _risk_run(
    patch: pytest.MonkeyPatch,
    request: MultiAgentRequest,
    manifest: RunManifest,
    case: EvaluationCase,
    clock: CLOCK,
    cancelled: Callable[[], bool],
) -> SpecialistHandoff:
    days = _days(3)
    patch.setattr(gateway, "_read_tool", _reader(days, True, ""))
    step = ToolStep(
        Role.TECHNICAL,
        ToolId.CANONICAL_PRICES,
        PriceArgs(days[0], DAY, revision_id="revision"),
    )
    findings: list[RiskFinding] = []
    execution = run_script(
        manifest,
        WorkflowScript(case.target, (step,), None),
        clock=clock,
        cancelled=cancelled,
        model_preparer=partial(_risk_step, request, findings),
    )
    return SpecialistHandoff(
        Role.RISK, execution, risk=findings[0] if findings else None
    )


def _scenario(
    patch: pytest.MonkeyPatch,
    request: MultiAgentRequest,
    model: PortfolioModel,
) -> CertifiedScenario:
    manifest, inputs = request.manifest, request.inputs
    specialist = partial(_binding, patch, request)
    return CertifiedScenario(
        "portfolio-fixture",
        manifest,
        ((request.case_id, inputs),),
        specialist,
        model,
        _opening(request),
    )


def _opening(request: MultiAgentRequest) -> PortfolioOpening:
    inputs = request.inputs
    portfolio = inputs.risk.portfolio
    assert portfolio and portfolio.positions and portfolio.cash is not None
    (owned,) = portfolio.positions
    assert owned.available_quantity is not None
    return PortfolioOpening(
        portfolio.portfolio_id,
        owned.security_id,
        portfolio.currency,
        PortfolioBalance(
            portfolio.cash,
            owned.quantity,
            owned.available_quantity,
            owned.unit_cost,
        ),
        CUTOFF,
        portfolio.stamp.reference,
    )


def _binding(
    patch: pytest.MonkeyPatch,
    request: MultiAgentRequest,
    manifest: RunManifest,
    model: object,
) -> tuple[SpecialistOperation, ...]:
    *preceding, risk = _operations(patch, manifest)
    return (*preceding, replace(risk, run=partial(_risk_run, patch, request)))


@pytest.mark.parametrize(
    ("action", "quantity", "cash", "residual", "pnl"),
    [
        (Action.SELL, "-20", "2879", "0", "1819"),
        (Action.TRIM, "-7", "1592", "13", "636"),
    ],
)
@pytest.mark.parametrize("arm", [Experiment.E2, Experiment.E3, Experiment.E4])
def test_certified_reductions_execute_in_application(
    monkeypatch: pytest.MonkeyPatch,
    action: Action,
    quantity: str,
    cash: str,
    residual: str,
    pnl: str,
    arm: Experiment,
) -> None:
    request = _portfolio_pair(monkeypatch, action, quantity, "20")
    result = _execute(monkeypatch, request, PortfolioModel(action), arm)
    row = result.portfolio[0].transitions[0]
    assert row.action is action
    assert row.after.cash == Decimal(cash) and row.after.owned == Decimal(
        residual
    )
    assert row.realized_pnl == Decimal(pnl) and row.fee == Decimal(1)
    explanation = row.decision.explanation
    assert explanation and explanation.proposed_quantity == Decimal(quantity)
    assert (
        explanation.position_order
        and explanation.position_order.residual == Decimal(residual)
    )


def _execute(
    monkeypatch: pytest.MonkeyPatch,
    research: MultiAgentRequest,
    model: PortfolioModel,
    arm: Experiment = Experiment.E3,
) -> ExecutionResult:
    scenario = _scenario(monkeypatch, research, model)
    manifest = scenario.manifest
    return execute(
        ExecutionRequest(arm, ExecutionMode.FIXTURE),
        scenario,
        lambda: OutcomeBook(
            manifest.digest, (_outcome(manifest, research.case_id),)
        ),
    )


@pytest.mark.parametrize(
    ("action", "quantity", "available"),
    [
        (Action.SELL, "-21", "20"),
        (Action.SELL, "-12", "12"),
        (Action.TRIM, "-12", "12"),
        (Action.TRIM, "0", "20"),
    ],
)
def test_invalid_or_reserved_reduction_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    action: Action,
    quantity: str,
    available: str,
) -> None:
    request = _portfolio_pair(monkeypatch, action, quantity, available)
    result = _execute(monkeypatch, request, PortfolioModel(action))
    row = result.portfolio[0].transitions[0]
    assert row.action is Action.ABSTAIN
    assert row.before == row.after and row.execution_price is None
    assert row.decision.explanation and row.decision.explanation.primary_reason


@pytest.mark.parametrize(
    ("action", "quantity", "cash", "owned"),
    [
        (Action.BUY, "2", "697", "22"),
        (Action.HOLD, "0", "900", "20"),
        (Action.AVOID, "0", "900", "20"),
        (Action.ABSTAIN, "0", "900", "20"),
    ],
)
def test_other_portfolio_actions_preserve_expected_balances(
    monkeypatch: pytest.MonkeyPatch,
    action: Action,
    quantity: str,
    cash: str,
    owned: str,
) -> None:
    request = _portfolio_pair(monkeypatch, action, quantity, "20")
    row = (
        _execute(monkeypatch, request, PortfolioModel(action))
        .portfolio[0]
        .transitions[0]
    )
    assert row.action is action
    assert (row.after.cash, row.after.owned) == (Decimal(cash), Decimal(owned))
    assert row.decision.explanation and row.decision.explanation.primary_reason


def test_critic_cannot_replace_trim_with_uncertified_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _portfolio_pair(monkeypatch, Action.TRIM, "-7", "20")
    result = _execute(
        monkeypatch, request, PortfolioModel(Action.TRIM, ""), Experiment.E4
    )
    row = result.portfolio[0].transitions[0]
    assert row.action is Action.ABSTAIN and row.before == row.after
    audit = result.executions[0]
    assert isinstance(audit, CriticArmResult)
    assert (
        audit.revision.audit.revision_count == 1
        and audit.revision.final is None
    )
    assert audit.revision.request.original.finding.explanation is not None


@pytest.mark.parametrize(
    ("offset", "reason"),
    [(1, "uncertified opening portfolio"), (-10000, "snapshot age")],
)
def test_opening_portfolio_requires_as_of_provenance(
    monkeypatch: pytest.MonkeyPatch, offset: int, reason: str
) -> None:
    request = _portfolio_pair(monkeypatch, Action.TRIM, "-7", "20")
    opening = replace(
        _opening(request), observed_at=CUTOFF + timedelta(seconds=offset)
    )
    with pytest.raises(ContractError, match=reason):
        validate_portfolio_opening(request.manifest, Experiment.E3, opening)


def test_carried_balance_rejects_reuse_of_pre_sale_holdings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _portfolio_pair(monkeypatch, Action.TRIM, "-7", "20")
    result = _execute(monkeypatch, request, PortfolioModel(Action.TRIM))
    transition = result.portfolio[0].transitions[0]
    explanation = transition.decision.explanation
    assert explanation and explanation.position_order
    with pytest.raises(ContractError, match="carried cash and holdings"):
        _fill(
            request.manifest.fills,
            transition.after,
            explanation.position_order,
            Decimal(100),
        )
