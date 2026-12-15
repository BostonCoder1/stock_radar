"""Execute certified Stock Radar experiments and score frozen decisions."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from functools import partial
from time import monotonic_ns
from typing import Callable

from stock_radar.agents.critic.validation import PROMPT_ID as CRITIC_PROMPT
from stock_radar.agents.evaluation.baseline import (
    BaselineDecision,
    BaselineInputs,
    run_baseline,
)
from stock_radar.agents.evaluation.comparison import (
    CriticComparison,
    compare_critic_arm,
)
from stock_radar.agents.evaluation.contracts import (
    ExperimentManifest,
    OutcomeBook,
)
from stock_radar.agents.evaluation.critic_arm import (
    CriticArmRequest,
    CriticArmResult,
    run_critic_arm,
)
from stock_radar.agents.evaluation.generalist import (
    GeneralistRequest,
    GeneralistResult,
    run_generalist,
)
from stock_radar.agents.evaluation.multi_agent import (
    MultiAgentRequest,
    MultiAgentResult,
    SpecialistOperation,
    run_multi_agent,
)
from stock_radar.agents.evaluation.portfolio import (
    PortfolioBalance,
    PortfolioOpening,
    PortfolioReplay,
    evaluate_portfolio,
    validate_portfolio_opening,
)
from stock_radar.agents.harness.evidence import PORTFOLIO_VERSION
from stock_radar.agents.evaluation.scoring import (
    ScoredExperiment,
    evaluate_experiment,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    RunManifest,
    validate_count,
)
from stock_radar.agents.harness.model import (
    Model,
    ModelConfig,
    OllamaModel,
    OpenAIModel,
    is_openai_model,
    is_ollama_model,
)
from stock_radar.agents.harness.state import CLOCK
from stock_radar.agents.risk.contracts import PortfolioSnapshot
from stock_radar.agents.tools.contracts import canonical_json, fingerprint


class ExecutionMode(StrEnum):
    FIXTURE = "fixture"
    OLLAMA = "ollama"
    OPENAI = "openai"


class ExecutionStatus(StrEnum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    selection: Experiment | None
    mode: ExecutionMode
    target: str | None = None
    as_of: datetime | None = None
    manifest_digest: str | None = None
    policy_id: str | None = None
    model: str | None = None
    timeout_ms: int = 10000
    max_output_tokens: int = 512


@dataclass(frozen=True, slots=True)
class CertifiedScenario:
    name: str
    manifest: ExperimentManifest
    inputs: tuple[tuple[str, BaselineInputs], ...]
    specialists: Callable[
        [RunManifest, Model], tuple[SpecialistOperation, ...]
    ]
    fixture_model: Model
    portfolio_opening: PortfolioOpening | None = None


ARM_RESULT = (
    BaselineDecision | GeneralistResult | MultiAgentResult | CriticArmResult
)


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    schema_version: str
    scenario: str
    request: ExecutionRequest
    manifest: ExperimentManifest
    status: ExecutionStatus
    executions: tuple[
        BaselineDecision
        | GeneralistResult
        | MultiAgentResult
        | CriticArmResult,
        ...,
    ]
    scores: tuple[ScoredExperiment, ...]
    comparison: CriticComparison | None
    label: str = "SIMULATED"
    portfolio: tuple[PortfolioReplay, ...] = ()

    def to_json(self) -> str:
        return canonical_json(asdict(self))

    @property
    def digest(self) -> str:
        return fingerprint(asdict(self))


def _fixed_clock() -> int:
    return 0


def _active() -> bool:
    return False


def execute(
    request: ExecutionRequest,
    scenario: CertifiedScenario,
    load_outcomes: Callable[[], OutcomeBook],
    *,
    cancelled: Callable[[], bool] = _active,
) -> ExecutionResult:
    arms = (
        (request.selection,)
        if request.selection is not None
        else (Experiment.E1, Experiment.E2, Experiment.E3, Experiment.E4)
    )
    _validate(request, scenario, arms)
    runtime = _Runtime(request, scenario, cancelled)
    completed = tuple(runtime.run(arm) for arm in arms)
    if scenario.manifest.schema_version == PORTFOLIO_VERSION:
        return _portfolio_execution(
            request, scenario, completed, load_outcomes
        )
    return _research_execution(request, scenario, completed, load_outcomes)


def _research_execution(
    request: ExecutionRequest,
    scenario: CertifiedScenario,
    completed: tuple["_Arm", ...],
    load_outcomes: Callable[[], OutcomeBook],
) -> ExecutionResult:
    scores, comparison = _score(scenario.manifest, completed, load_outcomes)
    status = _status(scores)
    return ExecutionResult(
        "9a-v1",
        scenario.name,
        request,
        scenario.manifest,
        status,
        tuple(row for batch in completed for row in batch.results),
        scores,
        comparison,
    )


def _portfolio_execution(
    request: ExecutionRequest,
    scenario: CertifiedScenario,
    completed: tuple["_Arm", ...],
    load_outcomes: Callable[[], OutcomeBook],
) -> ExecutionResult:
    _require_explanations(completed)
    assert scenario.portfolio_opening is not None
    reports = _portfolio_reports(
        scenario, completed, load_outcomes(), scenario.portfolio_opening
    )
    return ExecutionResult(
        "9a-v1",
        scenario.name,
        request,
        scenario.manifest,
        _portfolio_status(reports, completed),
        tuple(row for batch in completed for row in batch.results),
        (),
        None,
        portfolio=reports,
    )


def _portfolio_status(
    reports: tuple[PortfolioReplay, ...], completed: tuple["_Arm", ...] = ()
) -> ExecutionStatus:
    """Replay completion does not erase an upstream Decision execution error."""
    for batch in completed:
        for result in batch.results:
            if isinstance(result, CriticArmResult):
                if result.revision.status.value in {"rejected", "failed"}:
                    return ExecutionStatus.INCOMPLETE
                if (
                    result.revision.attempt is not None
                    and result.revision.attempt.finding.status.value == "error"
                ):
                    return ExecutionStatus.INCOMPLETE
                finding = result.revision.request.original.finding
            elif isinstance(result, MultiAgentResult):
                finding = result.interpretation.finding
            else:
                continue
            if finding.status.value == "error":
                return ExecutionStatus.INCOMPLETE
    return ExecutionStatus.COMPLETE


def _portfolio_reports(
    scenario: CertifiedScenario,
    completed: tuple["_Arm", ...],
    outcomes: OutcomeBook,
    opening: PortfolioOpening,
) -> tuple[PortfolioReplay, ...]:
    return tuple(
        evaluate_portfolio(
            scenario.manifest,
            batch.arm,
            tuple(row.decision for row in batch.results),
            outcomes,
            opening,
        )
        for batch in completed
    )


def _status(scores: tuple[ScoredExperiment, ...]) -> ExecutionStatus:
    """Only failed execution or incomplete outcome scoring blocks completion."""
    for row in scores:
        counts = row.summary.counts
        if counts.failures or counts.incomplete:
            return ExecutionStatus.INCOMPLETE
    return ExecutionStatus.COMPLETE


def _validate(
    request: ExecutionRequest,
    scenario: CertifiedScenario,
    arms: tuple[Experiment, ...],
) -> None:
    manifest = scenario.manifest
    if type(request.mode) is not ExecutionMode or any(
        type(arm) is not Experiment for arm in arms
    ):
        raise ContractError("invalid execution mode or experiment")
    if request.manifest_digest not in (
        None,
        manifest.digest,
    ) or request.policy_id not in (None, manifest.risk_policy.policy_id):
        raise ContractError(
            "manifest or policy selector does not match certified scenario"
        )
    validate_count(request.timeout_ms, 1, 120000)
    validate_count(request.max_output_tokens, 1, 1024)
    _validate_execution_version(scenario)
    _validate_cases(request, scenario)
    _check_opening_snapshot(scenario, arms)
    _validate_models(request, manifest, arms)


def _validate_execution_version(scenario: CertifiedScenario) -> None:
    if (scenario.manifest.schema_version == PORTFOLIO_VERSION) != (
        scenario.portfolio_opening is not None
    ):
        raise ContractError(
            "portfolio-v2 requires an explicitly certified opening portfolio"
        )


def _validate_cases(
    request: ExecutionRequest, scenario: CertifiedScenario
) -> None:
    manifest = scenario.manifest
    if len(scenario.inputs) != len(manifest.cases) or {
        key for key, _ in scenario.inputs
    } != {case.case_id for case in manifest.cases}:
        raise ContractError("one certified input set required per case")
    for case in manifest.cases:
        if request.target not in (
            None,
            case.target.security_id,
        ) or request.as_of not in (None, case.as_of):
            raise ContractError("target or cutoff differs from certified case")
        if dict(scenario.inputs)[case.case_id].digest != case.inputs_digest:
            raise ContractError("case inputs do not match certified digest")


def _check_opening_snapshot(
    scenario: CertifiedScenario, arms: tuple[Experiment, ...]
) -> None:
    opening = scenario.portfolio_opening
    if opening is None:
        return
    _match_opening_snapshot(scenario, opening)
    for arm in arms:
        validate_portfolio_opening(scenario.manifest, arm, opening)


def _match_opening_snapshot(
    scenario: CertifiedScenario, opening: PortfolioOpening
) -> None:
    case = scenario.manifest.cases[0]
    inputs = dict(scenario.inputs)[case.case_id]
    snapshot = inputs.risk.portfolio
    if (
        snapshot is None
        or snapshot.positions is None
        or snapshot.cash is None
        or opening.portfolio_id != snapshot.portfolio_id
        or opening.currency != snapshot.currency
        or opening.security_id != case.target.security_id
        or opening.reference != snapshot.stamp.reference
        or opening.observed_at != snapshot.stamp.observed_at
        or opening.balance != _opening_balance(snapshot, opening.security_id)
    ):
        raise ContractError(
            "opening portfolio does not match certified case inputs"
        )


def _opening_balance(
    snapshot: PortfolioSnapshot, security_id: str
) -> PortfolioBalance:
    assert snapshot.positions is not None and snapshot.cash is not None
    holding = next(
        (row for row in snapshot.positions if row.security_id == security_id),
        None,
    )
    if holding is None:
        return PortfolioBalance(snapshot.cash, Decimal(0), Decimal(0), None)
    if holding.available_quantity is None:
        raise ContractError("opening available shares are unknown")
    return PortfolioBalance(
        snapshot.cash,
        holding.quantity,
        holding.available_quantity,
        holding.unit_cost,
    )


def _validate_models(
    request: ExecutionRequest,
    manifest: ExperimentManifest,
    arms: tuple[Experiment, ...],
) -> None:
    models = {
        row.model
        for row in manifest.arms
        if row.arm in arms and row.arm is not Experiment.E1
    }
    if request.mode in (ExecutionMode.OLLAMA, ExecutionMode.OPENAI) and (
        models != {request.model}
    ):
        raise ContractError(
            "model mode requires an explicit model matching the manifest"
        )
    _validate_provider_model(request)
    if request.mode is ExecutionMode.FIXTURE and request.model is not None:
        raise ContractError("fixture mode uses the pinned fixture model")
    for arm in arms:
        if arm is not Experiment.E1:
            _config(
                request, manifest.run_manifest(manifest.cases[0].case_id, arm)
            )


def _config(request: ExecutionRequest, manifest: RunManifest) -> ModelConfig:
    if manifest.seed is None:
        raise ContractError("model seed must be pinned")
    return ModelConfig(
        manifest.model_id,
        manifest.prompt_id,
        manifest.seed,
        request.timeout_ms,
        request.max_output_tokens,
    )


def _validate_provider_model(request: ExecutionRequest) -> None:
    if (
        request.mode is ExecutionMode.OLLAMA
        and request.model
        and not (is_ollama_model(request.model))
    ):
        raise ContractError("Ollama mode requires a pinned local model tag")
    if (
        request.mode is ExecutionMode.OPENAI
        and request.model
        and not (is_openai_model(request.model))
    ):
        raise ContractError("OpenAI mode requires a supported GPT model ID")


@dataclass(frozen=True, slots=True)
class _Arm:
    arm: Experiment
    results: tuple[
        BaselineDecision
        | GeneralistResult
        | MultiAgentResult
        | CriticArmResult,
        ...,
    ]


@dataclass(frozen=True, slots=True)
class _Runtime:
    request: ExecutionRequest
    scenario: CertifiedScenario
    cancelled: Callable[[], bool]

    def run(self, arm: Experiment) -> _Arm:
        model = (
            self.scenario.fixture_model
            if self.request.mode is ExecutionMode.FIXTURE
            else _provider_model(self.request.mode)
        )
        clock = (
            _fixed_clock
            if self.request.mode is ExecutionMode.FIXTURE
            else monotonic_ns
        )
        approved = dict(self.scenario.inputs)
        return _Arm(
            arm,
            tuple(
                self._case(
                    arm, case.case_id, approved[case.case_id], model, clock
                )
                for case in self.scenario.manifest.cases
            ),
        )

    def _case(
        self,
        arm: Experiment,
        key: str,
        inputs: BaselineInputs,
        model: Model,
        clock: CLOCK,
    ) -> (
        BaselineDecision
        | GeneralistResult
        | MultiAgentResult
        | CriticArmResult
    ):
        manifest = self.scenario.manifest
        if arm is Experiment.E1:
            return run_baseline(manifest, key, inputs)
        scope = manifest.run_manifest(key, arm)
        config = _config(self.request, scope)
        if arm is Experiment.E2:
            run = partial(
                run_generalist, clock=clock, cancelled=self.cancelled
            )
            return run(GeneralistRequest(manifest, key, inputs, config), model)
        operations = self.scenario.specialists(scope, model)
        research = MultiAgentRequest(manifest, key, inputs, config, operations)
        return self._multi(arm, research, model, clock)

    def _multi(
        self,
        arm: Experiment,
        research: MultiAgentRequest,
        model: Model,
        clock: CLOCK,
    ) -> MultiAgentResult | CriticArmResult:
        if arm is Experiment.E3:
            return run_multi_agent(
                research, model, clock=clock, cancelled=self.cancelled
            )
        config = replace(research.config, prompt_id=CRITIC_PROMPT)
        return run_critic_arm(
            CriticArmRequest(research, config),
            model,
            model,
            clock=clock,
            cancelled=self.cancelled,
        )


def _provider_model(mode: ExecutionMode) -> Model:
    if mode is ExecutionMode.OPENAI:
        return OpenAIModel()
    return OllamaModel()


def _score(
    manifest: ExperimentManifest,
    batches: tuple[_Arm, ...],
    load_outcomes: Callable[[], OutcomeBook],
) -> tuple[tuple[ScoredExperiment, ...], CriticComparison | None]:
    _require_explanations(batches)
    outcomes = load_outcomes()
    if len(batches) == 1:
        (batch,) = batches
        decisions = tuple(row.decision for row in batch.results)
        return (
            evaluate_experiment(manifest, batch.arm, decisions, outcomes),
        ), None
    report = _compare(manifest, batches, outcomes)
    return (
        report.baseline.e1,
        report.baseline.e2,
        report.baseline.e3,
        report.e4,
    ), report


def _require_explanations(batches: tuple[_Arm, ...]) -> None:
    if any(
        row.decision.explanation is None
        for batch in batches
        for row in batch.results
    ):
        raise ContractError(
            "published Decisions require a structured explanation"
        )


def _compare(
    manifest: ExperimentManifest,
    batches: tuple[_Arm, ...],
    outcomes: OutcomeBook,
) -> CriticComparison:
    first, second, third, fourth = batches
    return compare_critic_arm(
        manifest,
        outcomes,
        e1=tuple(row.decision for row in first.results),
        e2=tuple(row.decision for row in second.results),
        e3=tuple(
            row for row in third.results if isinstance(row, MultiAgentResult)
        ),
        e4=tuple(
            row for row in fourth.results if isinstance(row, CriticArmResult)
        ),
    )
