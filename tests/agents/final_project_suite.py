"""Reproduce the final project's paired synthetic experiments using 9A/9B."""

from argparse import ArgumentParser
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import partial
import json
from pathlib import Path
import socket

from pytest import MonkeyPatch

from stock_radar.agents.evaluation.contracts import (
    ExperimentManifest,
    OutcomeBook,
)
from stock_radar.agents.evaluation.generalist import PROMPT_ID as E2_PROMPT
from stock_radar.agents.evaluation.multi_agent import MultiAgentRequest
from stock_radar.agents.evaluation.reporting import (
    build_artifact,
    write_artifact,
)
from stock_radar.agents.harness.contracts import Experiment, Role, RunManifest
from stock_radar.agents.harness.evidence import Action
from stock_radar.agents.harness.model import Model, ModelRequest
from stock_radar.agents.risk.contracts import RiskStatus
from stock_radar.agents.tools.contracts import FilingArgs, ReadRows
from stock_radar.agents.tools.contracts import canonical_json
from stock_radar.application import (
    CertifiedScenario,
    ExecutionMode,
    ExecutionRequest,
    execute,
)
from stock_radar.ingestion.persistence.financial_readback import (
    FinancialPeriodRow,
)

import test_evaluation_multi_agent as specialists
import test_sector_context_analysis as prices
from stock_radar_scenario import (
    FixtureModel,
    _specialists,
    bind_fixture_identity,
)
from test_decision_interpretation import _reply
from test_decision_synthesis import _offline
from test_evaluation_baseline import _outcome
from test_evaluation_critic_arm import _paired
from test_evaluation_generalist import _Model as GeneralistModel
from test_portfolio_actions import PortfolioModel, _portfolio_pair, _scenario
from test_risk_evaluation import _tight_exposure_policy
from test_tool_gateway import DAY

_PRICE = prices._price_row
_FINANCIAL = specialists._financial_and_filing


@dataclass(frozen=True)
class Scenario:
    key: str
    eps: str
    momentum: int
    exit_price: str
    generalist: str
    decision: str
    critic: str = "accept"


SCENARIOS = (
    Scenario("strong_both", "2.25", 1, "120", "BUY", "BUY"),
    Scenario("strong_eps_weak_momentum", "2.25", -1, "80", "HOLD", "AVOID"),
    Scenario("weak_eps_strong_momentum", "-0.25", 1, "96", "BUY", "HOLD"),
    Scenario("risk_veto", "2.25", 1, "110", "BUY", "BUY"),
    Scenario("missing_technical", "2.25", 1, "104", "BUY", "BUY"),
    Scenario(
        "conflicting_critic", "2.25", 1, "120", "BUY", "BUY", "challenge"
    ),
)


@dataclass(frozen=True)
class ScriptedModel:
    specification: Scenario

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        phase = request.config.prompt_id
        choice = self.specification
        if phase == E2_PROMPT:
            return GeneralistModel(choice.generalist).generate(
                request, min(10, timeout_ms)
            )
        if phase in ("decision-6b-v1", "decision-6b-v2"):
            data = json.loads(request.prompt.split("\n", 1)[1])
            reply = _reply(data, "")
            reply["action"] = (
                "HOLD" if "revision_feedback" in data else choice.decision
            )
            return json.dumps(reply)
        if phase == "fundamental-2d-v1":
            return _fundamental_reply(request)
        return FixtureModel(
            "" if choice.critic == "challenge" else choice.critic
        ).generate(request, timeout_ms)


def _fundamental_reply(request: ModelRequest) -> str:
    data = json.loads(request.prompt.split("\n", 1)[1])
    options = sorted(
        data["claim_options"],
        key=lambda row: (row["unit"] != "USD/shares", str(row["value"])),
    )
    return json.dumps({"claims": options[:1]})


def _fixture_price(
    trend: int, target: prices.ReadTarget, day: prices.date, amount: Decimal
) -> prices.PriceRow:
    base = Decimal(10)
    adjustment = (
        Decimal(trend)
        * Decimal(DAY.toordinal() - day.toordinal())
        / Decimal(20)
    )
    return _PRICE(
        target, day, base - adjustment if target.ticker == "AAPL" else base
    )


def _financial(
    eps: Decimal, tool: object, target: object, args: object, cutoff: object
) -> ReadRows:
    rows = _FINANCIAL(tool, target, args, cutoff)
    if isinstance(args, FilingArgs):
        return rows
    fact = rows.rows[0]
    assert isinstance(fact, FinancialPeriodRow)
    return replace(rows, rows=(replace(fact, value=eps),))


def _bound(
    patch: MonkeyPatch,
    specification: Scenario,
    manifest: RunManifest,
    model: Model,
) -> tuple[specialists.SpecialistOperation, ...]:
    operations = _specialists(patch, manifest, model)
    if specification.key == "missing_technical":
        return tuple(
            row for row in operations if row.role is not Role.TECHNICAL
        )
    if specification.key != "risk_veto":
        return operations
    *preceding, risk = operations
    return (
        *preceding,
        replace(
            risk,
            run=partial(
                specialists._operation,
                patch,
                Role.RISK,
                risk_status=RiskStatus.VETO,
            ),
        ),
    )


def _prepare_prices(patch: MonkeyPatch, specification: Scenario) -> None:
    patch.setattr(socket.socket, "connect", _offline)
    patch.setattr(
        prices, "_price_row", partial(_fixture_price, specification.momentum)
    )
    patch.setattr(
        specialists,
        "_financial_and_filing",
        partial(_financial, Decimal(specification.eps)),
    )


def _research_scenario(
    patch: MonkeyPatch, specification: Scenario
) -> CertifiedScenario:
    bind_fixture_identity(patch)
    _prepare_prices(patch, specification)
    pair = _paired(patch)
    inputs = (
        replace(pair.inputs, technical=None)
        if specification.key == "missing_technical"
        else pair.inputs
    )
    manifest = _scenario_manifest(pair, specification, inputs.digest)
    return CertifiedScenario(
        "final-suite-v1",
        manifest,
        ((specification.key, inputs),),
        partial(_bound, patch, specification),
        ScriptedModel(specification),
    )


def _scenario_manifest(
    pair: MultiAgentRequest, specification: Scenario, digest: str
) -> ExperimentManifest:
    case = replace(
        pair.manifest.cases[0],
        case_id=specification.key,
        inputs_digest=digest,
    )
    policy = pair.manifest.risk_policy
    if specification.key == "risk_veto":
        policy = _tight_exposure_policy(policy)
    return replace(
        pair.manifest,
        arms=tuple(
            replace(arm, prompt=E2_PROMPT) if arm.arm is Experiment.E2 else arm
            for arm in pair.manifest.arms
        ),
        cases=(case,),
        risk_policy=policy,
        code_version="final-suite-v1",
    )


def run_research(output: Path, specification: Scenario) -> str:
    with MonkeyPatch.context() as patch:
        scenario = _research_scenario(patch, specification)
        book = partial(
            _outcomes, scenario, specification.key, specification.exit_price
        )
        request = ExecutionRequest(None, ExecutionMode.FIXTURE)
        first = build_artifact(execute(request, scenario, book))
        assert (
            first.to_json()
            == build_artifact(execute(request, scenario, book)).to_json()
        )
        write_artifact(first, output / f"{specification.key}.json")
        return first.digest


def _outcomes(
    scenario: CertifiedScenario, case_id: str, close: str
) -> OutcomeBook:
    return OutcomeBook(
        scenario.manifest.digest,
        (_outcome(scenario.manifest, case_id, close),),
    )


def run_portfolio(output: Path, action: Action, quantity: str) -> str:
    with MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", _offline)
        bind_fixture_identity(patch)
        request = _portfolio_pair(patch, action, quantity, "20")
        scenario = _scenario(patch, request, PortfolioModel(action))
        book = partial(_outcomes, scenario, request.case_id, "120")
        execution = ExecutionRequest(Experiment.E3, ExecutionMode.FIXTURE)
        artifact = build_artifact(execute(execution, scenario, book))
        assert artifact.execution.portfolio[0].transitions[0].action is action
        assert (
            artifact.to_json()
            == build_artifact(execute(execution, scenario, book)).to_json()
        )
        write_artifact(
            artifact, output / f"portfolio_{action.value.lower()}.json"
        )
        return artifact.digest


def _record(case: str, digest: str) -> None:
    print(canonical_json({"case": case, "digest": digest}))


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output
    for specification in SCENARIOS:
        _record(specification.key, run_research(output, specification))
    quantities = (
        (Action.BUY, "2"),
        (Action.SELL, "-20"),
        (Action.HOLD, "0"),
        (Action.TRIM, "-7"),
        (Action.AVOID, "0"),
        (Action.ABSTAIN, "0"),
    )
    for action, quantity in quantities:
        _record(
            f"portfolio_{action.value.lower()}",
            run_portfolio(output, action, quantity),
        )


if __name__ == "__main__":
    main()
