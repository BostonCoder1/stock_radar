"""Synthetic policy-study factories; no real data, outcomes or desired action mix."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import partial
import json
import re
import socket
from typing import Iterator

from pytest import MonkeyPatch

from stock_radar.agents.decision.research_policy import PROMPT_ID
from stock_radar.agents.evaluation.contracts import OutcomeBook
from stock_radar.agents.harness.contracts import Experiment, Role
from stock_radar.agents.harness.evidence import Action
from stock_radar.agents.harness.model import ModelRequest
from stock_radar.application import (
    CertifiedScenario,
    ExecutionMode,
    ExecutionRequest,
)
from final_project_suite import (
    Scenario,
    _research_scenario,
    _fixture_price,
    _financial,
)
from stock_radar_scenario import FixtureModel, _profile, bind_fixture_identity
from test_decision_synthesis import _offline
from test_evaluation_baseline import _outcome
from test_portfolio_actions import _portfolio_pair, _scenario
import test_evaluation_multi_agent as specialists
import test_sector_context_analysis as prices


@dataclass(frozen=True)
class Specification:
    key: str
    eps: str
    momentum: int
    order: Action | None = None
    quantity: str = "0"
    challenge: bool = False


SPECS = (
    Specification("strong_both", "2.25", 1),
    Specification("strong_fundamentals_weak_momentum", "2.25", -1),
    Specification("weak_fundamentals_strong_momentum", "-0.25", 1),
    Specification("weak_both", "-0.25", -1),
    Specification("existing_deteriorating", "-0.25", -1, Action.SELL, "-20"),
    Specification("existing_mixed", "2.25", -1, Action.HOLD),
    Specification(
        "existing_partial_deterioration", "2.25", -1, Action.TRIM, "-7"
    ),
    Specification("missing_optional_sector", "2.25", 1),
    Specification("missing_technical", "2.25", 1),
    Specification("risk_veto", "2.25", 1),
    Specification("critic_challenge", "2.25", -1, challenge=True),
)


class EvidenceScript:
    """Transparent offline interpreter: inspect supplied evidence, not scenario names.

    Old unclassified missing information is conservatively treated as material.
    A classified optional absence is disclosed, rather than an automatic veto.
    This is a controlled model stand-in, not evidence of live LLM improvement.
    """

    def __init__(self, challenge: bool = False) -> None:
        self.challenge = challenge
        self.delegate = FixtureModel("accept")
        self.calls: list[dict[str, object]] = []

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        data = json.loads(request.prompt.split("\n", 1)[1])
        self.calls.append(
            {"prompt": request.config.prompt_id, "payload": data}
        )
        if "challenge_options" in data:
            options = data["challenge_options"]
            # Challenge only an available, harness-grounded option; no invented issues.
            issues = options[:1] if self.challenge and options else []
            return json.dumps(
                {
                    "scope": data["scope"],
                    "outcome": "challenge" if issues else "accept",
                    "issues": issues,
                }
            )
        if "actions" not in data or "scope" not in data:
            return self.delegate.generate(request, timeout_ms)
        options = data["claim_options"]
        updated = data["scope"]["prompt"] == PROMPT_ID
        signals = {
            o["role"]: _number(o["text"])
            for o in options
            if o["role"] in ("fundamental", "technical")
        }
        action = self._action(data, signals, updated)
        if "revision_feedback" in data:
            # A grounded challenge removes conviction to add exposure.
            action = (
                "HOLD"
                if "HOLD" in data["actions"]
                else "AVOID" if "AVOID" in data["actions"] else "ABSTAIN"
            )
        claims = []
        for option in options:
            role = option["role"]
            number = signals.get(role)
            stance = "context"
            if action != "ABSTAIN" and role in signals and number is not None:
                positive = number > 0
                if action in ("BUY", "HOLD"):
                    stance = "support" if positive else "dissent"
                else:
                    stance = "dissent" if positive else "support"
            if any("conflict" in w for w in option["warnings"]):
                stance = "dissent"
            if "revision_feedback" in data and role == "technical":
                stance = "dissent"
            claim = {"id": option["id"], "stance": stance}
            if data["scope"]["prompt"] == "decision-6b-v1":
                claim["text"] = option["text"]
            claims.append(claim)
        result = {"action": action, "claims": claims}
        if data["scope"]["prompt"] == "decision-6b-v1":
            result.update(
                scope=data["scope"],
                missing=data["missing"],
                checks=data["checks"],
            )
        else:
            result["reason"] = (
                "The supplied specialist observations support this permitted action with disclosed limitations."
                if action != "ABSTAIN"
                else "Material or unclassified missing evidence prevents a supported permitted action."
            )
        if updated and "revision_feedback" in data:
            result["reason"] = (
                "The verified position is retained while the cited technical dissent prevents adding exposure."
            )
        if updated:
            result.update(
                supporting_evidence=[
                    c["id"] for c in claims if c["stance"] == "support"
                ],
                opposing_evidence=[
                    c["id"] for c in claims if c["stance"] == "dissent"
                ],
                material_uncertainty=data["material_uncertainty"],
                missing_information=data["missing_information"],
                change_conditions=[
                    "new_verified_financial_evidence",
                    "technical_evidence_changes",
                    "mandatory_risk_status_changes",
                ],
            )
        return json.dumps(result)

    @staticmethod
    def _action(data: dict, signals: dict, updated: bool) -> str:
        if not updated and data.get("missing"):
            return "ABSTAIN"
        if any(
            signals.get(role) is None for role in ("fundamental", "technical")
        ):
            return "ABSTAIN"
        f, t = signals["fundamental"], signals["technical"]
        candidates = (
            ("BUY", "HOLD")
            if f > 0 and t > 0
            else (
                ("SELL", "AVOID")
                if f < 0 and t < 0
                else ("HOLD", "TRIM", "AVOID")
            )
        )
        return next((a for a in candidates if a in data["actions"]), "ABSTAIN")


def _number(text: str) -> Decimal | None:
    match = re.search(r"=\s*([-+]?\d+(?:\.\d+)?)", text)
    return Decimal(match[1]) if match else None


@contextmanager
def factory(
    request: ExecutionRequest, spec: Specification
) -> Iterator[tuple[CertifiedScenario, object]]:
    with MonkeyPatch.context() as patch:
        if request.mode is ExecutionMode.FIXTURE:
            patch.setattr(socket.socket, "connect", _offline)
        bind_fixture_identity(patch)
        patch.setattr(
            prices, "_price_row", partial(_fixture_price, spec.momentum)
        )
        patch.setattr(
            specialists,
            "_financial_and_filing",
            partial(_financial, Decimal(spec.eps)),
        )
        model = EvidenceScript(spec.challenge)
        if spec.order is not None:
            pair = _portfolio_pair(patch, spec.order, spec.quantity, "20")
            scenario = _scenario(patch, pair, model)
        else:
            original = Scenario(
                spec.key, spec.eps, spec.momentum, "120", "BUY", "BUY"
            )
            # Existing factory's offline guard is never installed in a live-provider run.
            if request.mode is ExecutionMode.FIXTURE:
                scenario = _research_scenario(patch, original)
            else:
                from final_project_suite import _scenario_manifest, _bound
                from test_evaluation_critic_arm import _paired

                pair = _paired(patch)
                inputs = (
                    replace(pair.inputs, technical=None)
                    if spec.key == "missing_technical"
                    else pair.inputs
                )
                manifest = _scenario_manifest(pair, original, inputs.digest)
                scenario = CertifiedScenario(
                    "policy-synthetic",
                    manifest,
                    ((spec.key, inputs),),
                    partial(_bound, patch, original),
                    model,
                )
        scenario = replace(
            scenario,
            manifest=_profile(request, scenario.manifest),
            fixture_model=model,
        )

        def outcomes() -> OutcomeBook:
            return OutcomeBook(
                scenario.manifest.digest,
                (
                    _outcome(
                        scenario.manifest,
                        scenario.manifest.cases[0].case_id,
                        "120",
                    ),
                ),
            )

        yield scenario, outcomes


def strong_both(request: ExecutionRequest):
    return factory(request, SPECS[0])


def existing_deteriorating(request: ExecutionRequest):
    return factory(request, SPECS[4])


def existing_mixed(request: ExecutionRequest):
    return factory(request, SPECS[5])


def existing_trim(request: ExecutionRequest):
    return factory(request, SPECS[6])


def challenge(request: ExecutionRequest):
    return factory(request, SPECS[-1])
