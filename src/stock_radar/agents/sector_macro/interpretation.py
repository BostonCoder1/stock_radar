"""Sector/Macro interpretation of approved, pre-admitted 4B comparisons."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from time import monotonic_ns

from stock_radar.agents.harness.contracts import (
    ArchiveWalkthroughRequest,
    ContractError,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.evidence import (
    AgentFinding,
    IdentityStatus,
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
    WorkflowScript,
    _not_cancelled,
    run_script,
)
from stock_radar.agents.harness.state import CLOCK, RunState, StopReason
from stock_radar.agents.technical.retrieval import PriceRetrieval

from .alignment import ComparisonApproval
from .analysis import VERSION, SectorContextResult, analyze_sector_context
from .output_validation import (
    ClaimOption,
    ComparisonCitation,
    claim_schema,
    claims_for,
    prompt,
    validate_finding,
)
from .retrieval import SectorMacroRetrieval

PROMPT_ID = "sector-macro-4c-v1"


@dataclass(frozen=True, slots=True)
class SectorMacroInterpretation:
    context: SectorContextResult
    execution: RunExecution
    citations: tuple[ComparisonCitation, ...]


def interpret_sector_macro(
    manifest: RunManifest,
    target: PriceRetrieval,
    market: SectorMacroRetrieval,
    config: ModelConfig,
    model: Model,
    *,
    approval: ComparisonApproval | None = None,
    clock: CLOCK = monotonic_ns,
    cancelled: Callable[[], bool] = _not_cancelled,
) -> SectorMacroInterpretation:
    """Use a distinct target-scoped run for model interpretation only."""
    if type(manifest) is not RunManifest or type(config) is not ModelConfig:
        raise ContractError(
            "typed interpretation manifest and model config required"
        )
    context = analyze_sector_context(target, market, approval=approval)
    source_run = target.execution.result
    identity = source_run.target or _unresolved(manifest)
    citations: list[ComparisonCitation] = []
    preparer = _preparer(target, context, config, model, citations)
    execution = run_script(
        manifest,
        WorkflowScript(identity, (), None),
        clock=clock,
        cancelled=cancelled,
        model_preparer=preparer,
    )
    return _result(context, execution, citations)


def _result(
    context: SectorContextResult,
    execution: RunExecution,
    citations: list[ComparisonCitation],
) -> SectorMacroInterpretation:
    admitted = set(execution.result.references)
    return SectorMacroInterpretation(
        context,
        execution,
        tuple(item for item in citations if item.reference in admitted),
    )


def _unresolved(manifest: RunManifest) -> TargetVerification:
    request = manifest.request
    cik = (
        request.issuer_cik
        if isinstance(request, ArchiveWalkthroughRequest)
        else None
    )
    return TargetVerification(
        request.security_id,
        cik,
        IdentityStatus.UNRESOLVED,
        None,
        manifest.dataset_digest,
    )


def _preparer(
    target: PriceRetrieval,
    context: SectorContextResult,
    config: ModelConfig,
    model: Model,
    citations: list[ComparisonCitation],
) -> MODEL_PREPARER:
    def prepare(run: RunState, _: WithinRunMemory) -> ModelStep:
        _authorize_scope(run, target, context)
        authorize_model(run.manifest, config, PROMPT_ID, VERSION)
        options = claims_for(run, context)
        if not options:
            raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)
        citations.extend(option.citation for option in options)
        return _model_step(model, config, context, options)

    return prepare


def _authorize_scope(
    run: RunState, target: PriceRetrieval, context: SectorContextResult
) -> None:
    original = target.execution.result.manifest
    current = run.manifest
    current_id = current.request.run_id
    if Role.SECTOR_MACRO not in current.policy.allowed_roles:
        raise InferenceError(StopReason.PERMISSION_DENIED)
    if (
        current.request != replace(original.request, run_id=current_id)
        or current.dataset_digest != original.dataset_digest
        or current.strategy_digest != original.strategy_digest
        or current_id
        in (context.target_scope.run_id, context.proxy_scope.run_id)
        or run.target != target.execution.result.target
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _model_step(
    model: Model,
    config: ModelConfig,
    context: SectorContextResult,
    options: tuple[ClaimOption, ...],
) -> ModelStep:
    request = ModelRequest(
        config, prompt(context, options), claim_schema(options)
    )
    refs = tuple(option.citation.reference for option in options)

    def invoke(timeout: int) -> AgentFinding:
        return validate_finding(
            model.generate(request, timeout), context, options
        )

    return ModelStep(
        context.digest,
        tuple(ref.evidence_id for ref in refs),
        request.reservation,
        config.timeout_ms,
        invoke,
        Role.SECTOR_MACRO,
        refs,
    )
