"""Bounded Technical interpretation through the shared harness."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from time import monotonic_ns

from stock_radar.agents.harness.contracts import (
    ContractError,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.evidence import (
    AgentFinding,
    TargetVerification,
)
from stock_radar.agents.harness.memory import WithinRunMemory
from stock_radar.agents.harness.model import (
    InferenceError,
    Model,
    ModelConfig,
    ModelRequest,
    authorize_model,
)
from stock_radar.agents.harness.orchestration import (
    MODEL_PREPARER,
    ModelStep,
    RunExecution,
    ToolStep,
    WorkflowScript,
    _not_cancelled,
    run_script,
)
from stock_radar.agents.harness.state import CLOCK, RunState, StopReason
from stock_radar.agents.tools.contracts import ToolId

from .indicators import (
    VERSION,
    IndicatorId,
    TechnicalFeatureSet,
    TechnicalIndicator,
    calculate_features,
)
from .output_validation import (
    CLAIM_SCHEMA,
    claim_options,
    prompt,
    validate_finding,
)
from .retrieval import (
    _ADMITTED,
    TechnicalPriceRequest,
    _bound_target,
    _collect,
    admitted_prices,
)

PROMPT_ID = "technical-3c-v1"


@dataclass(frozen=True, slots=True)
class TechnicalInterpretationRequest:
    prices: TechnicalPriceRequest
    config: ModelConfig
    indicators: tuple[IndicatorId, ...]

    def __post_init__(self) -> None:
        if (
            type(self.prices) is not TechnicalPriceRequest
            or type(self.config) is not ModelConfig
        ):
            raise ContractError(
                "typed Technical prices and model config required"
            )
        if (
            type(self.indicators) is not tuple
            or not 1 <= len(self.indicators) <= len(IndicatorId)
            or any(type(item) is not IndicatorId for item in self.indicators)
            or len(set(self.indicators)) != len(self.indicators)
        ):
            raise ContractError(
                "unique supported Technical indicators required"
            )


@dataclass(frozen=True, slots=True)
class TechnicalInterpretation:
    execution: RunExecution
    features: TechnicalFeatureSet | None


@dataclass(slots=True)
class _Prepared:
    admitted: list[_ADMITTED]
    features: TechnicalFeatureSet | None = None


def interpret_technical(
    manifest: RunManifest,
    target: TargetVerification,
    request: TechnicalInterpretationRequest,
    model: Model,
    *,
    clock: CLOCK = monotonic_ns,
    cancelled: Callable[[], bool] = _not_cancelled,
) -> TechnicalInterpretation:
    """Retrieve, calculate and interpret Technical features within one run."""
    if (
        type(request) is not TechnicalInterpretationRequest
        or type(target) is not TargetVerification
    ):
        raise ContractError(
            "typed Technical interpretation request and target required"
        )
    step = ToolStep(
        Role.TECHNICAL, ToolId.CANONICAL_PRICES, request.prices.window
    )
    prepared = _Prepared([])
    execution = run_script(
        manifest,
        WorkflowScript(_bound_target(target), (step,), None),
        clock=clock,
        cancelled=cancelled,
        retrieval_observer=partial(_collect, prepared.admitted),
        model_preparer=_preparer(request, prepared, model),
    )
    return TechnicalInterpretation(execution, prepared.features)


def _preparer(
    request: TechnicalInterpretationRequest, prepared: _Prepared, model: Model
) -> MODEL_PREPARER:
    def prepare(run: RunState, memory: WithinRunMemory) -> ModelStep:
        authorize_model(run.manifest, request.config, PROMPT_ID, VERSION)
        features, context_id = _features(
            run, memory, request, prepared.admitted
        )
        prepared.features = features
        return _model_step(features, context_id, model, request.config)

    return prepare


def _features(
    run: RunState,
    memory: WithinRunMemory,
    request: TechnicalInterpretationRequest,
    admitted: list[_ADMITTED],
) -> tuple[TechnicalFeatureSet, str]:
    if len(admitted) != 1:
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)
    bundle, entries = admitted[0]
    context = memory.context(run, Role.TECHNICAL, (bundle.bundle_id,))
    if (
        context.scope != bundle.scope
        or context.target != bundle.target
        or context.role is not Role.TECHNICAL
        or set(context.entries) != set(entries)
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    prices = admitted_prices(
        run.manifest, run.target, request.prices, bundle, context.entries
    )
    return (
        calculate_features((prices,), request.indicators),
        context.context_id,
    )


def _model_step(
    features: TechnicalFeatureSet,
    context_id: str,
    model: Model,
    config: ModelConfig,
) -> ModelStep:
    options = claim_options(features)
    if not options:
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)
    request = ModelRequest(config, prompt(features, options), CLAIM_SCHEMA)
    ids = _references(options.values())

    def invoke(timeout: int) -> AgentFinding:
        return validate_finding(
            model.generate(request, timeout), features, options
        )

    return ModelStep(
        context_id,
        ids,
        request.reservation,
        config.timeout_ms,
        invoke,
        Role.TECHNICAL,
    )


def _references(options: Iterable[TechnicalIndicator]) -> tuple[str, ...]:
    return tuple(
        sorted({key for option in options for key in option.evidence_ids})
    )
