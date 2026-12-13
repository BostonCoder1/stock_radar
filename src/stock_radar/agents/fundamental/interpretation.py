"""Evidence-grounded interpretation of fundamental observations."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from time import monotonic_ns

from stock_radar.agents.harness.bundles import ContextPackage, MemoryEntry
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
    WorkflowScript,
    run_script,
)
from stock_radar.agents.harness.state import CLOCK, RunState, StopReason
from stock_radar.agents.tools.contracts import canonical_json

from .calculations import calculate_metrics
from .contracts import FundamentalEvidenceBundle, FundamentalQuery
from .metrics import (
    CALCULATOR_VERSION,
    DerivedFinancialMetric,
    MetricRequest,
)
from .retrieval import (
    _Read,
    _bundle,
    _collect,
    _fundamental_target,
    _ordered_query,
    _read_issue,
    _select,
    _steps,
)

from .output_validation import (
    CLAIM_SCHEMA,
    claim_options,
    claim_sources,
    validate_finding,
    visible_entries,
)

PROMPT_ID = "fundamental-2d-v1"


_FIELDS = frozenset(
    {
        "concept",
        "value",
        "unit",
        "period_kind",
        "period_type",
        "period_start",
        "period_end",
        "observation_fy",
        "observation_fp",
        "fiscal_status",
        "filing_relation",
        "accession_number",
        "form_type",
        "filing_date",
        "report_date",
    }
)


@dataclass(frozen=True, slots=True)
class InterpretationRequest:
    query: FundamentalQuery
    config: ModelConfig
    metrics: tuple[MetricRequest, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.query) is not FundamentalQuery
            or type(self.config) is not ModelConfig
        ):
            raise ContractError(
                "typed fundamental query and model config required"
            )
        if (
            type(self.metrics) is not tuple
            or len(self.metrics) > 16
            or any(
                type(metric) is not MetricRequest for metric in self.metrics
            )
        ):
            raise ContractError("bounded typed calculation requests required")


def interpret_fundamentals(
    manifest: RunManifest,
    target: TargetVerification,
    request: InterpretationRequest,
    model: Model,
    *,
    clock: CLOCK = monotonic_ns,
    cancelled: Callable[[], bool] | None = None,
) -> RunExecution:
    """Retrieve and interpret evidence in the same authorized run."""
    if type(request) is not InterpretationRequest:
        raise ContractError("typed interpretation request required")
    query = _ordered_query(request.query)
    received: list[_Read] = []
    return run_script(
        manifest,
        WorkflowScript(_fundamental_target(target), _steps(query), None),
        clock=clock,
        cancelled=cancelled or _active,
        retrieval_observer=_collect(received),
        model_preparer=_preparer(request, query, received, model),
    )


def _active() -> bool:
    return False


def _preparer(
    request: InterpretationRequest,
    query: FundamentalQuery,
    received: list[_Read],
    model: Model,
) -> MODEL_PREPARER:
    def prepare(run: RunState, memory: WithinRunMemory) -> ModelStep:
        authorize_model(
            run.manifest, request.config, PROMPT_ID, CALCULATOR_VERSION
        )
        bundle = _validation_bundle(run, query, received)
        context = _role_context(run, memory, bundle)
        rows = visible_entries(run, bundle, context)
        metrics = (
            calculate_metrics(bundle, request.metrics)
            if request.metrics
            else ()
        )
        return _model_step(
            request.config, model, bundle, rows, metrics, context.context_id
        )

    return prepare


def _validation_bundle(
    run: RunState, query: FundamentalQuery, received: list[_Read]
) -> FundamentalEvidenceBundle:
    facts, filings = _select(received, query)
    if not facts or len(facts) + len(filings) > query.max_records:
        raise InferenceError(StopReason.EVIDENCE_UNAVAILABLE)
    issues = {
        issue
        for read in received
        if (issue := _read_issue(read, query)) is not None
    }
    return _bundle(run.manifest, query, received, facts, filings, issues)


def _role_context(
    run: RunState, memory: WithinRunMemory, bundle: FundamentalEvidenceBundle
) -> ContextPackage:
    return memory.context(
        run,
        Role.FUNDAMENTAL,
        tuple(item.bundle_id for item in bundle.source_bundles),
    )


def _row(entry: MemoryEntry) -> dict[str, object]:
    return {
        "citation": entry.reference.evidence_id,
        "type": entry.observation.kind,
        "pit": entry.reference.pit_status,
        "known_at": entry.reference.known_at,
        "fields": {
            key: value
            for key, value in entry.observation.fields
            if key in _FIELDS
        },
    }


def _metric(metric: DerivedFinancialMetric) -> dict[str, object]:
    return {
        "metric": metric.request.metric,
        "status": metric.status,
        "amount": metric.amount,
        "unit": metric.unit,
        "period": asdict(metric.period) if metric.period else None,
        "citations": tuple(
            item.reference.evidence_id for item in metric.inputs
        ),
        "limits": metric.limitations,
    }


def _prompt(
    bundle: FundamentalEvidenceBundle,
    rows: tuple[MemoryEntry, ...],
    metrics: tuple[DerivedFinancialMetric, ...],
    options: tuple[dict[str, object], ...],
) -> str:
    payload = {
        "mode": (
            "descriptive_archive"
            if bundle.scope.descriptive_only
            else "historical"
        ),
        "cutoff": bundle.scope.cutoff,
        "claim_options": options,
        "observations": tuple(map(_row, rows)),
        "metrics": tuple(map(_metric, metrics)),
        "limitations": sorted({item.code for item in bundle.coverage}),
    }
    return (
        "Return JSON with claims. Copy one to four entries from claim_options. "
        "Select the most relevant evidence for describing this issuer. "
        "Copy every field exactly. Do not add free text or a recommendation.\n"
        + canonical_json(payload)
    )


def _model_step(
    config: ModelConfig,
    model: Model,
    bundle: FundamentalEvidenceBundle,
    rows: tuple[MemoryEntry, ...],
    metrics: tuple[DerivedFinancialMetric, ...],
    context_id: str,
) -> ModelStep:
    sources = claim_sources(bundle, rows, metrics)
    refs = tuple(sorted({row.reference.evidence_id for row in rows}))
    request = ModelRequest(
        config,
        _prompt(bundle, rows, metrics, claim_options(sources)),
        CLAIM_SCHEMA,
    )

    def invoke(timeout: int) -> AgentFinding:
        return validate_finding(
            model.generate(request, timeout), sources, bundle, metrics
        )

    return ModelStep(
        context_id, refs, request.reservation, config.timeout_ms, invoke
    )
