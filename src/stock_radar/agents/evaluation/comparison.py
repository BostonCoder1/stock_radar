"""Compare frozen research decisions using the common simulation protocol."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from decimal import Decimal

from stock_radar.agents.critic.review import ReviewOutcome
from stock_radar.agents.critic.revision import RevisionResult, RevisionStatus
from stock_radar.agents.decision.interpretation import DecisionInterpretation
from stock_radar.agents.decision.synthesis import (
    DecisionEvidenceBundle,
    SpecialistHandoff,
)
from stock_radar.agents.evaluation.critic_arm import CriticArmResult
from stock_radar.agents.evaluation.multi_agent import MultiAgentResult
from stock_radar.agents.harness.evidence import Action
from stock_radar.agents.harness.orchestration import source_reference
from stock_radar.agents.harness.state import EventKind, RunResult, StepEvent

from stock_radar.agents.evaluation.contracts import (
    ExperimentManifest,
    FrozenDecision,
    OutcomeBook,
)
from stock_radar.agents.evaluation.scoring import (
    EvaluationResult,
    ScoredExperiment,
    evaluate_experiment,
    freeze_revision,
    freeze_specialist_decision,
)
from stock_radar.agents.harness.contracts import ContractError, Experiment
from stock_radar.agents.tools.contracts import canonical_json


@dataclass(frozen=True, slots=True)
class ExperimentComparison:
    e1: ScoredExperiment
    e2: ScoredExperiment
    e3: ScoredExperiment

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def compare_experiments(
    manifest: ExperimentManifest,
    outcomes: OutcomeBook,
    *,
    e1: tuple[FrozenDecision, ...],
    e2: tuple[FrozenDecision, ...],
    e3: tuple[FrozenDecision, ...],
) -> ExperimentComparison:
    """Score each complete arm against the same outcome approval."""
    return ExperimentComparison(
        evaluate_experiment(manifest, Experiment.E1, e1, outcomes),
        evaluate_experiment(manifest, Experiment.E2, e2, outcomes),
        evaluate_experiment(manifest, Experiment.E3, e3, outcomes),
    )


@dataclass(frozen=True, slots=True)
class ModelUsage:
    reservations: int
    reserved_tokens: int


@dataclass(frozen=True, slots=True)
class CriticCaseDelta:
    case_id: str
    original_action: Action | None
    selected_action: Action | None
    review: ReviewOutcome
    revision: RevisionStatus
    net_return_delta: Decimal
    directional_delta: int | None
    audit_digest: str


@dataclass(frozen=True, slots=True)
class CriticComparison:
    baseline: ExperimentComparison
    e4: ScoredExperiment
    cases: tuple[CriticCaseDelta, ...]
    usage: tuple[tuple[Experiment, ModelUsage], ...]
    reviews: tuple[tuple[ReviewOutcome, int], ...]
    revision_attempts: int
    revisions_succeeded: int

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def compare_critic_arm(
    manifest: ExperimentManifest,
    outcomes: OutcomeBook,
    *,
    e1: tuple[FrozenDecision, ...],
    e2: tuple[FrozenDecision, ...],
    e3: tuple[MultiAgentResult, ...],
    e4: tuple[CriticArmResult, ...],
) -> CriticComparison:
    pairs = _pair_cases(manifest, e3, e4)
    prior = compare_experiments(
        manifest, outcomes, e1=e1, e2=e2, e3=tuple(row.decision for row in e3)
    )
    selected = tuple(row.decision for row in e4)
    scored = evaluate_experiment(manifest, Experiment.E4, selected, outcomes)
    deltas = tuple(
        _delta(before, after, research.revision)
        for before, after, (_, research) in zip(
            prior.e3.results, scored.results, pairs, strict=True
        )
    )
    usage = _compare_usage(e1, e2, pairs)
    return _comparison(prior, scored, deltas, usage, pairs)


def _comparison(
    prior: ExperimentComparison,
    scored: ScoredExperiment,
    deltas: tuple[CriticCaseDelta, ...],
    usage: tuple[tuple[Experiment, ModelUsage], ...],
    pairs: tuple[tuple[MultiAgentResult, CriticArmResult], ...],
) -> CriticComparison:
    return CriticComparison(
        prior,
        scored,
        deltas,
        usage,
        tuple(
            (outcome, sum(row.review is outcome for row in deltas))
            for outcome in ReviewOutcome
        ),
        sum(second.revision.audit.revision_count for _, second in pairs),
        sum(row.revision is RevisionStatus.REVISED for row in deltas),
    )


def _pair_cases(
    manifest: ExperimentManifest,
    e3: tuple[MultiAgentResult, ...],
    e4: tuple[CriticArmResult, ...],
) -> tuple[tuple[MultiAgentResult, CriticArmResult], ...]:
    original = {row.decision.case_id: row for row in e3}
    reviewed = {row.decision.case_id: row for row in e4}
    keys = {case.case_id for case in manifest.cases}
    if (
        len(e3) != len(keys)
        or len(e4) != len(keys)
        or original.keys() != keys
        or reviewed.keys() != keys
    ):
        raise ContractError("one paired research result per case required")
    pairs = tuple(
        (original[row.case_id], reviewed[row.case_id])
        for row in manifest.cases
    )
    for before, after in pairs:
        _check_pair(manifest, before, after)
    return pairs


def _check_pair(
    manifest: ExperimentManifest, e3: MultiAgentResult, e4: CriticArmResult
) -> None:
    case_id = e3.decision.case_id
    if (
        freeze_specialist_decision(manifest, case_id, e3.interpretation)
        != e3.decision
        or freeze_revision(manifest, case_id, e4.revision) != e4.decision
        or _research_signature(e3.interpretation)
        != _research_signature(e4.revision.request.original)
    ):
        raise ContractError("E3 and E4 original decisions differ")


def _research_signature(
    interpretation: DecisionInterpretation,
) -> tuple[object, ...]:
    finding, run = interpretation.finding, interpretation.execution.result
    ready = interpretation.readiness
    return (
        run.target,
        run.stop_reason,
        _action(run),
        finding.status,
        finding.limitations,
        tuple(
            (claim.role, claim.stance, claim.text) for claim in finding.claims
        ),
        ready.reasons if ready else (),
        _source_signature(ready.bundle if ready else None),
    )


def _source_signature(
    bundle: DecisionEvidenceBundle | None,
) -> tuple[object, ...]:
    if bundle is None:
        return ()
    return tuple(
        (
            item.role,
            item.stop_reason,
            item.manifest.model_id,
            item.manifest.prompt_id,
            frozenset(map(source_reference, item.references)),
            replace(item.finding, evidence_ids=()) if item.finding else None,
        )
        for item in bundle.specialists
    )


def _action(run: RunResult | None) -> Action | None:
    return run.proposal.action if run and run.proposal else None


def _delta(
    before: EvaluationResult, after: EvaluationResult, revision: RevisionResult
) -> CriticCaseDelta:
    return CriticCaseDelta(
        before.decision.case_id,
        _action(before.decision.gate),
        _action(after.decision.gate),
        revision.request.critique.review.outcome,
        revision.status,
        _net_return(after) - _net_return(before),
        _directional_delta(before.directional_hit, after.directional_hit),
        revision.digest,
    )


def _net_return(row: EvaluationResult) -> Decimal:
    return row.trade.net_return if row.trade else Decimal(0)


def _directional_delta(before: bool | None, after: bool | None) -> int | None:
    return (
        int(after) - int(before)
        if before is not None and after is not None
        else None
    )


def _compare_usage(
    e1: tuple[FrozenDecision, ...],
    e2: tuple[FrozenDecision, ...],
    pairs: tuple[tuple[MultiAgentResult, CriticArmResult], ...],
) -> tuple[tuple[Experiment, ModelUsage], ...]:
    original = (first for first, _ in pairs)
    reviewed = (second for _, second in pairs)
    return (
        (Experiment.E1, _frozen_usage(e1)),
        (Experiment.E2, _frozen_usage(e2)),
        (
            Experiment.E3,
            _usage(
                event for row in original for event in _original_trace(row)
            ),
        ),
        (
            Experiment.E4,
            _usage(event for row in reviewed for event in _critic_trace(row)),
        ),
    )


def _frozen_usage(rows: tuple[FrozenDecision, ...]) -> ModelUsage:
    return _usage(event for row in rows for event in _trace(row.gate))


def _original_trace(row: MultiAgentResult) -> Iterable[StepEvent]:
    return _research_trace(row.handoffs, row.interpretation)


def _trace(run: RunResult | None) -> tuple[StepEvent, ...]:
    return run.trace if run is not None else ()


def _usage(events: Iterable[StepEvent]) -> ModelUsage:
    reservations = [
        event.tokens
        for event in events
        if event.kind is EventKind.START and event.tokens > 0
    ]
    return ModelUsage(len(reservations), sum(reservations))


def _research_trace(
    handoffs: tuple[SpecialistHandoff, ...], decision: DecisionInterpretation
) -> Iterable[StepEvent]:
    for row in handoffs:
        yield from row.execution.result.trace
    yield from decision.execution.result.trace


def _critic_trace(result: CriticArmResult) -> Iterable[StepEvent]:
    revision = result.revision
    yield from _research_trace(result.handoffs, revision.request.original)
    review = revision.request.critique.execution
    if review is not None:
        yield from review.result.trace
    if revision.attempt is not None:
        yield from (
            event
            for event in revision.attempt.execution.result.trace
            if event.operation_id == "decision.revision"
        )
