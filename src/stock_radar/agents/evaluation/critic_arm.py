"""Run E4 research, Critic review and the bounded Decision continuation."""

from dataclasses import dataclass, replace
from time import monotonic_ns
from typing import Callable

from stock_radar.agents.decision import research_policy
from stock_radar.agents.critic.interpretation import (
    interpret_critic,
    CriticInterpretation,
)
from stock_radar.agents.critic.review import (
    VERSION as CALCULATOR_VERSION,
    CriticReviewRequest,
)
from stock_radar.agents.critic.validation import PROMPT_ID
from stock_radar.agents.decision.validation import LEGACY_PROMPT_ID
from stock_radar.agents.critic.revision import (
    CriticRevisionRequest,
    RevisionResult,
    revise_decision,
)
from stock_radar.agents.decision.interpretation import (
    DecisionInterpretation,
    DecisionRevisionTicket,
)
from stock_radar.agents.decision.validation import LEGACY_PROMPT_ID
from stock_radar.agents.decision.synthesis import SpecialistHandoff
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.model import Model, ModelConfig
from stock_radar.agents.harness.state import CLOCK

from .contracts import FrozenDecision
from .multi_agent import (
    MultiAgentRequest,
    ResearchExecution,
    execute_research,
    specialist_run_id,
)
from .scoring import freeze_revision


@dataclass(frozen=True, slots=True)
class CriticArmRequest:
    research: MultiAgentRequest
    config: ModelConfig


@dataclass(frozen=True, slots=True)
class CriticArmResult:
    decision: FrozenDecision
    handoffs: tuple[SpecialistHandoff, ...]
    revision: RevisionResult


def _active() -> bool:
    return False


def run_critic_arm(
    request: CriticArmRequest,
    model: Model,
    critic: Model,
    *,
    clock: CLOCK = monotonic_ns,
    cancelled: Callable[[], bool] = _active,
) -> CriticArmResult:
    research = request.research
    original_manifest = _paired_manifest(research)
    critic_manifest = _critic_manifest(original_manifest, request.config)
    tickets: list[DecisionRevisionTicket] = []
    runtime = ResearchExecution(
        Experiment.E4, clock, cancelled, tickets.append
    )
    decision_request = replace(
        research,
        config=replace(research.config, prompt_id=original_manifest.prompt_id),
    )
    handoffs, original = execute_research(decision_request, model, runtime)
    review = _review(request, original, critic_manifest, critic, runtime)
    revision = revise_decision(
        CriticRevisionRequest(original, review),
        model,
        ticket=tickets[0] if tickets else None,
        cancelled=cancelled,
    )
    decision = freeze_revision(research.manifest, research.case_id, revision)
    return CriticArmResult(decision, handoffs, revision)


def _review(
    request: CriticArmRequest,
    original: DecisionInterpretation,
    critic_manifest: RunManifest,
    critic: Model,
    runtime: ResearchExecution,
) -> CriticInterpretation:
    research = request.research
    return interpret_critic(
        critic_manifest,
        CriticReviewRequest(
            original.execution.result.manifest,
            research.manifest.opportunity(research.case_id).target,
            original,
        ),
        request.config,
        critic,
        clock=runtime.clock,
        cancelled=runtime.cancelled,
    )


def _paired_manifest(research: MultiAgentRequest) -> RunManifest:
    e3 = research.manifest.run_manifest(research.case_id, Experiment.E3)
    e4 = research.manifest.run_manifest(research.case_id, Experiment.E4)
    policy = replace(
        e4.policy,
        allowed_roles=tuple(
            role for role in e4.policy.allowed_roles if role is not Role.CRITIC
        ),
        max_critic_revisions=0,
    )
    if (
        e4.prompt_id not in (LEGACY_PROMPT_ID, research_policy.PROMPT_ID)
        or replace(
            e4, request=e3.request, policy=policy, prompt_id=e3.prompt_id
        )
        != e3
        or (
            Role.CRITIC not in e4.policy.allowed_roles
            or e4.policy.max_critic_revisions != 1
        )
    ):
        raise ContractError("E4 must share the E3 research profile")
    return e4


def _critic_manifest(
    original: RunManifest, config: ModelConfig
) -> RunManifest:
    if (config.model, config.seed, config.prompt_id) != (
        original.model_id,
        original.seed,
        PROMPT_ID,
    ):
        raise ContractError(
            "Critic must use the pinned experiment model and seed"
        )
    run_id = specialist_run_id(original, Role.CRITIC)
    return replace(
        original,
        request=replace(original.request, run_id=run_id),
        policy=replace(
            original.policy,
            allowed_roles=(Role.CRITIC,),
            max_critic_revisions=0,
        ),
        prompt_id=PROMPT_ID,
        calculator_version=CALCULATOR_VERSION,
    )
