"""Trusted local scenario for the certified one-case execution demonstration."""

from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Callable, Iterator

from pytest import MonkeyPatch

from stock_radar.agents.evaluation.contracts import (
    ArmProtocol,
    ExperimentManifest,
    OutcomeBook,
)
from stock_radar.agents.evaluation.generalist import PROMPT_ID as E2_PROMPT
from stock_radar.agents.decision.validation import (
    PROMPT_ID as E3_DECISION_PROMPT,
)
from stock_radar.agents.evaluation.multi_agent import SpecialistOperation
from stock_radar.agents.harness.contracts import Experiment, RunManifest
from stock_radar.agents.harness.evidence import TargetVerification
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    ReadTarget,
    RejectedRead,
)
from stock_radar.agents.harness.model import Model, ModelRequest
from stock_radar.application import (
    CertifiedScenario,
    ExecutionMode,
    ExecutionRequest,
)
import test_decision_synthesis as synthesis
from evaluation_fixture_model import EvaluationSpecialistModel
import test_evaluation_multi_agent as multi_agent
from test_critic_interpretation import _Model as CriticModel
from test_evaluation_baseline import _outcome
from test_evaluation_critic_arm import DecisionAndRevisionModel, _paired
from test_evaluation_generalist import _Model as GeneralistModel

from test_risk_evaluation import CIK
from test_tool_gateway import AAPL, DAY

_FIXTURE_LOCK = Lock()


def _identity(_database: Path, target: TargetVerification) -> ReadTarget:
    if (target.issuer_cik, target.security_id, target.identity_date) != (
        CIK,
        AAPL,
        DAY,
    ):
        raise RejectedRead(ErrorCode.IDENTITY_UNRESOLVED)
    return ReadTarget(CIK, AAPL, "AAPL", "XNAS", DAY, "fixture-aapl-identity")


def bind_fixture_identity(patch: MonkeyPatch) -> None:
    patch.setattr(gateway, "verified_target", _identity)


@dataclass(frozen=True)
class FixtureModel:
    critic: str

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        prompt = request.config.prompt_id
        if prompt == E2_PROMPT:
            return GeneralistModel().generate(request, min(timeout_ms, 10))
        if prompt == "decision-6b-v1":
            return DecisionAndRevisionModel().generate(
                request, min(timeout_ms, 10)
            )
        if prompt == E3_DECISION_PROMPT:
            return DecisionAndRevisionModel().generate(
                request, min(timeout_ms, 10)
            )
        if prompt == "critic-7b-v1":
            return CriticModel(self.critic).generate(
                request, min(timeout_ms, 10)
            )
        return EvaluationSpecialistModel().generate(request, timeout_ms)


def _profile(
    request: ExecutionRequest, manifest: ExperimentManifest
) -> ExperimentManifest:
    arms = tuple(_profile_arm(arm, request) for arm in manifest.arms)
    return replace(manifest, arms=arms)


def _profile_arm(arm: ArmProtocol, request: ExecutionRequest) -> ArmProtocol:
    updated = (
        replace(arm, prompt=E2_PROMPT) if arm.arm is Experiment.E2 else arm
    )
    if (
        arm.arm is Experiment.E1
        or request.mode is ExecutionMode.FIXTURE
        or request.model is None
    ):
        return updated
    return replace(
        updated,
        model=request.model,
        policy=replace(
            arm.policy,
            call_timeout_ms=request.timeout_ms,
            max_wall_ms=3 * request.timeout_ms,
        ),
    )


def _specialists(
    patch: MonkeyPatch, manifest: RunManifest, model: Model
) -> tuple[SpecialistOperation, ...]:
    patch.setattr(synthesis, "_Model", lambda: model)
    patch.setattr(multi_agent, "EvaluationSpecialistModel", lambda: model)
    return multi_agent._operations(patch, manifest)


@contextmanager
def _scenario(
    request: ExecutionRequest, critic: str
) -> Iterator[tuple[CertifiedScenario, Callable[[], OutcomeBook]]]:
    with _FIXTURE_LOCK, MonkeyPatch.context() as patch:
        bind_fixture_identity(patch)
        pair = _paired(patch)
        manifest = _profile(request, pair.manifest)
        fixture = FixtureModel(critic)
        scenario = CertifiedScenario(
            f"8c-single-case-v1-{critic or 'challenge'}",
            manifest,
            ((pair.case_id, pair.inputs),),
            partial(_specialists, patch),
            fixture,
        )
        yield scenario, partial(_book, manifest, pair.case_id)


def _book(manifest: ExperimentManifest, case_id: str) -> OutcomeBook:
    return OutcomeBook(manifest.digest, (_outcome(manifest, case_id),))


def accept(
    request: ExecutionRequest,
) -> AbstractContextManager[
    tuple[CertifiedScenario, Callable[[], OutcomeBook]]
]:
    return _scenario(request, "accept")


def abstain(
    request: ExecutionRequest,
) -> AbstractContextManager[
    tuple[CertifiedScenario, Callable[[], OutcomeBook]]
]:
    return _scenario(request, "inconclusive")


def challenge(
    request: ExecutionRequest,
) -> AbstractContextManager[
    tuple[CertifiedScenario, Callable[[], OutcomeBook]]
]:
    return _scenario(request, "")
