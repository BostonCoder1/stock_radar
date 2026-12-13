"""Run orchestration and lifecycle management."""

from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import StrEnum
from threading import Lock
from time import monotonic_ns
from typing import Callable, Literal, TypedDict, cast

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context

from stock_radar.agents.tools.contracts import (
    TOOL_ARGS,
    ErrorCode,
    ToolFailure,
    ToolId,
    fingerprint,
    operation_id,
)
from stock_radar.agents.tools.gateway import GatewayReceipt, ToolGateway

from .artifacts import RunArtifact
from .bundles import (
    ContextPackage,
    EvidenceBundle,
    MemoryCode,
    MemoryEntry,
    MemoryError,
)
from .contracts import (
    ContractError,
    Experiment,
    ResearchRunRequest,
    Role,
    RunManifest,
)
from .evidence import (
    Action,
    AgentFinding,
    DecisionProposal,
    EvidenceRef,
    TargetVerification,
)
from .model import InferenceError
from .memory import WithinRunMemory
from .state import (
    CLOCK,
    DiagnosticCode,
    EventKind,
    Phase,
    RunResult,
    RunState,
    StepEvent,
    StopReason,
    advance,
    plan_run,
)


CERTIFIED_REFERENCES: ContextVar[frozenset[EvidenceRef] | None] = ContextVar(
    "certified_references", default=None
)


class FixtureGate(StrEnum):
    PASS = "pass"
    VETO = "veto"


@dataclass(frozen=True, slots=True)
class ToolStep:
    role: Role
    tool: ToolId
    arguments: TOOL_ARGS
    allow_absence: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.role, Role) or not isinstance(
            self.tool, ToolId
        ):
            raise ContractError("typed scripted role and tool required")
        if not isinstance(self.arguments, TOOL_ARGS):
            raise ContractError("typed tool arguments required")
        if type(self.allow_absence) is not bool:
            raise ContractError("allow_absence requires a boolean")


@dataclass(frozen=True, slots=True)
class WorkflowScript:
    target: TargetVerification
    steps: tuple[ToolStep, ...]
    gate: FixtureGate | None

    def __post_init__(self) -> None:
        if not isinstance(self.target, TargetVerification) or (
            self.gate is not None and not isinstance(self.gate, FixtureGate)
        ):
            raise ContractError(
                "typed preflight target and completion policy required"
            )
        if (
            type(self.steps) is not tuple
            or len(self.steps) > 64
            or not all(type(step) is ToolStep for step in self.steps)
        ):
            raise ContractError("bounded immutable tool script required")


@dataclass(frozen=True, slots=True)
class RunExecution:
    result: RunResult
    steps: int
    attempts: int
    tool_calls: int
    tokens: int
    context_ids: tuple[str, ...]
    artifact: RunArtifact | None
    digest: str
    tool_error: ErrorCode | None
    memory_error: MemoryCode | None
    artifact_error: MemoryCode | None


def _not_cancelled() -> bool:
    return False


RETRIEVAL_OBSERVER = Callable[
    [ToolStep, EvidenceBundle | ErrorCode, tuple[MemoryEntry, ...]], None
]


@dataclass(frozen=True, slots=True)
class GatedDecision:
    finding: AgentFinding
    proposal: DecisionProposal


@dataclass(frozen=True, slots=True)
class ModelStep:
    context_id: str
    references: tuple[str, ...]
    tokens: int
    timeout_ms: int
    invoke: Callable[[int], AgentFinding | GatedDecision]
    role: Role = Role.FUNDAMENTAL
    derived_refs: tuple[EvidenceRef, ...] = ()


MODEL_PREPARER = Callable[[RunState, WithinRunMemory], ModelStep]


_REVISION_CONTROLLER = object()


class RevisionLease:
    """One-use access to the controller's pre-gate branch and original clock."""

    def __init__(
        self,
        precedent: RunState,
        published: RunResult,
        clock: CLOCK,
        *,
        _controller: object = None,
    ) -> None:
        if _controller is not _REVISION_CONTROLLER:
            raise ContractError(
                "revision lease originates from the run controller"
            )
        self._precedent = precedent
        self._published = published
        self._clock = clock
        self._lock = Lock()
        self._used = False

    def claim(self, original: RunResult) -> tuple[RunState, CLOCK]:
        with self._lock:
            if self._published is not original:
                raise InferenceError(StopReason.INVALID_EVIDENCE)
            if self._used:
                raise InferenceError(StopReason.BUDGET_EXHAUSTED)
            self._used = True
            return self._precedent, self._clock


REVISION_CAPTURE = Callable[[RevisionLease], None]


@dataclass(slots=True)
class RunResources:
    """Runtime-only, per-run capabilities. None of these are checkpoints."""

    script: WorkflowScript
    clock: CLOCK
    cancelled: Callable[[], bool]
    retrieval_observer: RETRIEVAL_OBSERVER | None = None
    model_preparer: MODEL_PREPARER | None = None
    gateway: ToolGateway | None = None
    memory: WithinRunMemory | None = None
    capture_revision: REVISION_CAPTURE | None = None
    revising: bool = False
    generalist_references: tuple[EvidenceRef, ...] | None = None
    specialists: Callable[[Role], None] | None = None

    def start(self, run: RunState) -> None:
        self.gateway = ToolGateway(run, clock=self.clock)
        self.memory = WithinRunMemory(run, self.gateway)

    def close(self) -> None:
        if self.memory is not None:
            self.memory.close()


class GraphState(TypedDict, total=False):
    run: RunState
    index: int
    work: ToolStep | None
    reply: GatewayReceipt | EvidenceBundle
    context_ids: tuple[str, ...]
    bundle_id: str
    citations: tuple[str, ...]
    tool_error: ErrorCode | None
    memory_error: MemoryCode | None
    execution: RunExecution


def _event(run: RunState, kind: EventKind) -> StepEvent:
    return StepEvent(
        run.request.run_id,
        f"workflow.{run.next_sequence}",
        run.next_sequence,
        kind,
    )


def _attempt_event(run: RunState, kind: EventKind) -> StepEvent:
    assert run.active is not None
    dispatch = run.active.dispatch
    return StepEvent(
        run.request.run_id,
        f"workflow.{run.next_sequence}",
        run.next_sequence,
        kind,
        dispatch.operation_id,
        dispatch.role,
        dispatch.tool_id,
        reference_ids=(
            dispatch.reference_ids if kind is EventKind.RETRY else ()
        ),
        responds_to=dispatch.event_id,
        diagnostic_code=(
            DiagnosticCode.TRANSIENT_TRANSPORT
            if kind is EventKind.TRANSIENT_FAILURE
            else None
        ),
    )


def _stop(
    run: RunState, reason: StopReason, resources: RunResources
) -> RunState:
    if run.result is not None:
        return run
    namespace = "revision" if resources.revising else "workflow"
    event = StepEvent(
        run.request.run_id,
        f"{namespace}.{run.next_sequence}",
        run.next_sequence,
        EventKind.STOP,
        reason=reason,
    )
    return advance(run, event, clock=resources.clock)


def _boundary(run: RunState, resources: RunResources) -> RunState:
    if run.result is not None:
        return run
    if resources.cancelled():
        return _stop(run, StopReason.CANCELLED, resources)
    now = resources.clock()
    if now - run.started_ns >= run.policy.max_wall_ms * 1_000_000:
        return _stop(run, StopReason.TIMEOUT, resources)
    return run


def _preflight(
    state: GraphState, runtime: Runtime[RunResources]
) -> GraphState:
    resources = runtime.context
    run = _boundary(state["run"], resources)
    if run.result is None and not resources.revising:
        run = advance(
            run,
            _event(run, EventKind.PREFLIGHT),
            clock=resources.clock,
            target=resources.script.target,
        )
    return {"run": _initialize_resources(run, resources)}


def _initialize_resources(run: RunState, resources: RunResources) -> RunState:
    if run.phase is not Phase.RUNNING:
        return run
    refs = resources.generalist_references
    if refs:
        run = _register_references(run, refs)
    if run.phase is Phase.RUNNING:
        resources.start(run)
    if resources.revising and run.result is None:
        return _record_revision_request(run, resources)
    return run


def _record_revision_request(
    run: RunState, resources: RunResources
) -> RunState:
    if (
        run.policy.max_critic_revisions != 1
        or run.critic_revisions
        or Role.CRITIC not in run.policy.allowed_roles
    ):
        return _stop(run, StopReason.BUDGET_EXHAUSTED, resources)
    event = StepEvent(
        run.request.run_id,
        f"revision.{run.next_sequence}",
        run.next_sequence,
        EventKind.START,
        "critic.revision",
        Role.CRITIC,
    )
    run = advance(run, event, clock=resources.clock)
    if run.result is not None:
        return run
    completion = _attempt_event(run, EventKind.CRITIC_REVISION)
    return advance(run, completion, clock=resources.clock)


def _select(state: GraphState, runtime: Runtime[RunResources]) -> GraphState:
    resources = runtime.context
    run = _boundary(state["run"], resources)
    index = state["index"]
    steps = resources.script.steps
    return {"run": run, "work": steps[index] if index < len(steps) else None}


def _reserve(state: GraphState, runtime: Runtime[RunResources]) -> GraphState:
    resources = runtime.context
    run = _boundary(state["run"], resources)
    if run.result is not None:
        return {"run": run}
    work = state["work"]
    assert work is not None
    try:
        event = _reservation(run, work, state["index"])
        return {"run": advance(run, event, clock=resources.clock)}
    except ContractError:
        return {
            "run": _stop(run, StopReason.PERMISSION_DENIED, resources),
            "tool_error": ErrorCode.PERMISSION_DENIED,
        }


def _reservation(run: RunState, step: ToolStep, index: int) -> StepEvent:
    identity = operation_id(step.tool, step.arguments, f"step-{index}")
    if run.active is not None:
        event = _attempt_event(run, EventKind.RETRY)
        if (event.operation_id, event.role, event.tool_id) != (
            identity,
            step.role,
            step.tool.value,
        ):
            raise ContractError("retry changes the authorized operation")
        return event
    return StepEvent(
        run.request.run_id,
        f"workflow.{run.next_sequence}",
        run.next_sequence,
        EventKind.START,
        identity,
        step.role,
        step.tool.value,
    )


def _execute(state: GraphState, runtime: Runtime[RunResources]) -> GraphState:
    resources = runtime.context
    run = _boundary(state["run"], resources)
    if run.result is not None:
        return {"run": run}
    work = state["work"]
    assert work is not None
    try:
        reply = _read(run, work, resources)
    except MemoryError as error:
        return _memory_failure(run, resources, error)
    run = _boundary(run, resources)
    if run.result is not None:
        return {"run": run}
    if isinstance(reply, ToolFailure):
        if work.allow_absence and reply.code in _OPTIONAL_ABSENCE:
            return _complete_absence(state, run, resources, work, reply.code)
        return _tool_failure(run, resources, reply)
    return {"run": run, "reply": reply, "tool_error": None}


_OPTIONAL_ABSENCE = frozenset(
    {
        ErrorCode.EVIDENCE_UNAVAILABLE,
        ErrorCode.REVISION_UNAVAILABLE,
    }
)


def _complete_absence(
    state: GraphState,
    run: RunState,
    resources: RunResources,
    work: ToolStep,
    code: ErrorCode,
) -> GraphState:
    completed = replace(
        _attempt_event(run, EventKind.COMPLETE),
        diagnostic_code=DiagnosticCode.EVIDENCE_UNAVAILABLE,
    )
    run = advance(run, completed, clock=resources.clock)
    if run.result is None and resources.retrieval_observer is not None:
        resources.retrieval_observer(work, code, ())
    return {
        "run": run,
        "index": state["index"] + 1,
        "citations": (),
        "tool_error": None,
    }


def _read(
    run: RunState,
    work: ToolStep,
    resources: RunResources,
) -> GatewayReceipt | ToolFailure | EvidenceBundle:
    assert run.active is not None and resources.gateway is not None
    assert resources.memory is not None
    dispatch = run.active.dispatch
    if dispatch.kind is EventKind.START:
        cached = resources.memory.reuse(
            run, dispatch.event_id, work.tool, work.arguments
        )
        if cached is not None:
            return cached
    return resources.gateway.invoke_attested(
        run, dispatch.event_id, work.tool, work.arguments
    )


_REASONS = {
    ErrorCode.INVALID_REQUEST: StopReason.INVALID_INPUT,
    ErrorCode.PERMISSION_DENIED: StopReason.PERMISSION_DENIED,
    ErrorCode.TARGET_MISMATCH: StopReason.IDENTITY_CONFLICT,
    ErrorCode.IDENTITY_UNRESOLVED: StopReason.IDENTITY_UNRESOLVED,
    ErrorCode.IDENTITY_CONFLICT: StopReason.IDENTITY_CONFLICT,
    ErrorCode.EVIDENCE_UNAVAILABLE: StopReason.EVIDENCE_UNAVAILABLE,
    ErrorCode.PIT_INELIGIBLE: StopReason.EVIDENCE_UNAVAILABLE,
    ErrorCode.REVISION_UNAVAILABLE: StopReason.EVIDENCE_UNAVAILABLE,
    ErrorCode.CORRUPT_PROVENANCE: StopReason.INVALID_EVIDENCE,
    ErrorCode.BUDGET_EXHAUSTED: StopReason.BUDGET_EXHAUSTED,
    ErrorCode.RESULT_LIMIT: StopReason.BUDGET_EXHAUSTED,
    ErrorCode.TIMEOUT: StopReason.TIMEOUT,
}


def _tool_failure(
    run: RunState, resources: RunResources, error: ToolFailure
) -> GraphState:
    if error.code is not ErrorCode.TRANSIENT_READ:
        reason = _REASONS.get(error.code, StopReason.MALFORMED_RESULT)
        return {"run": _stop(run, reason, resources), "tool_error": error.code}
    run = advance(
        run,
        _attempt_event(run, EventKind.TRANSIENT_FAILURE),
        clock=resources.clock,
    )
    if not error.retryable and run.result is None:
        reason = (
            StopReason.BUDGET_EXHAUSTED
            if run.tool_calls >= run.policy.max_tool_calls
            else StopReason.RETRY_EXHAUSTED
        )
        run = _stop(run, reason, resources)
    return {"run": run, "tool_error": error.code}


def _memory_failure(
    run: RunState, resources: RunResources, error: MemoryError
) -> GraphState:
    reason = {
        MemoryCode.ROLE_NOT_AUTHORIZED: StopReason.PERMISSION_DENIED,
        MemoryCode.PIT_INELIGIBLE: StopReason.EVIDENCE_UNAVAILABLE,
        MemoryCode.IDENTITY_UNRESOLVED: StopReason.IDENTITY_UNRESOLVED,
        MemoryCode.MEMORY_LIMIT_EXCEEDED: StopReason.BUDGET_EXHAUSTED,
        MemoryCode.CONTEXT_LIMIT_EXCEEDED: StopReason.BUDGET_EXHAUSTED,
    }.get(error.code, StopReason.INVALID_EVIDENCE)
    return {"run": _stop(run, reason, resources), "memory_error": error.code}


def _observe(state: GraphState, runtime: Runtime[RunResources]) -> GraphState:
    resources = runtime.context
    run = _boundary(state["run"], resources)
    if run.result is not None:
        return {"run": run}
    reply = state["reply"]
    if not _correlated(run, reply, resources):
        return {
            "run": _stop(run, StopReason.INVALID_EVIDENCE, resources),
            "memory_error": MemoryCode.INVALID_EVIDENCE,
        }
    run = advance(
        run, _attempt_event(run, EventKind.COMPLETE), clock=resources.clock
    )
    run = _boundary(run, resources)
    if run.result is not None:
        return {"run": run}
    return _admit_and_context(state, run, reply, resources)


def _correlated(
    run: RunState,
    reply: GatewayReceipt | EvidenceBundle,
    resources: RunResources,
) -> bool:
    if isinstance(reply, GatewayReceipt):
        assert resources.gateway is not None
        return (
            run.active is not None
            and reply.dispatch == run.active.dispatch
            and resources.gateway.issued(reply)
        )
    return run.active is not None and reply.role == run.active.dispatch.role


def _admit_and_context(
    state: GraphState,
    run: RunState,
    reply: GatewayReceipt | EvidenceBundle,
    resources: RunResources,
) -> GraphState:
    memory, work = resources.memory, state["work"]
    assert memory is not None and work is not None
    try:
        bundle = (
            memory.admit(run, reply)
            if isinstance(reply, GatewayReceipt)
            else reply
        )
        run = _register_certified(run, memory, bundle)
        run = _boundary(run, resources)
        if run.result is not None:
            return {"run": run}
        if resources.script.gate is None:
            return _retrieval_update(state, run, bundle, work, resources)
        context = memory.context(run, work.role, (bundle.bundle_id,))
        return _context_update(state, run, bundle, context)
    except MemoryError as error:
        return _memory_failure(run, resources, error)
    except ContractError:
        return {"run": _stop(run, StopReason.INVALID_EVIDENCE, resources)}


def source_reference(ref: EvidenceRef) -> EvidenceRef:
    """Compare certified source identity independently of run-scoped IDs."""
    return replace(ref, evidence_id="source-reference")


def _register_certified(
    run: RunState, memory: WithinRunMemory, bundle: EvidenceBundle
) -> RunState:
    approved = CERTIFIED_REFERENCES.get()
    if approved is not None and any(
        source_reference(item.reference) not in approved
        for item in memory.entries(run, bundle.role, bundle.bundle_id)
    ):
        raise ContractError("tool evidence is outside the certified case")
    return _register(run, memory, bundle)


def _retrieval_update(
    state: GraphState,
    run: RunState,
    bundle: EvidenceBundle,
    work: ToolStep,
    resources: RunResources,
) -> GraphState:
    assert resources.memory is not None
    if resources.retrieval_observer is not None:
        entries = resources.memory.entries(run, work.role, bundle.bundle_id)
        resources.retrieval_observer(work, bundle, entries)
    return {
        "run": run,
        "index": state["index"] + 1,
        "bundle_id": bundle.bundle_id,
    }


def _context_update(
    state: GraphState,
    run: RunState,
    bundle: EvidenceBundle,
    context: ContextPackage,
) -> GraphState:
    return {
        "run": run,
        "index": state["index"] + 1,
        "bundle_id": bundle.bundle_id,
        "context_ids": (*state["context_ids"], context.context_id),
        "citations": tuple(
            entry.reference.evidence_id for entry in context.entries
        ),
    }


def _register(
    run: RunState, memory: WithinRunMemory, bundle: EvidenceBundle
) -> RunState:
    registered = {ref.evidence_id for ref in run.references}
    refs = tuple(
        entry.reference
        for entry in memory.entries(run, bundle.role, bundle.bundle_id)
        if entry.reference.evidence_id not in registered
    )
    return _register_references(run, refs)


def _register_references(
    run: RunState, refs: tuple[EvidenceRef, ...]
) -> RunState:
    if not refs:
        return run
    event = StepEvent(
        run.request.run_id,
        f"workflow.{run.next_sequence}",
        run.next_sequence,
        EventKind.REGISTER_EVIDENCE,
        reference_ids=tuple(ref.evidence_id for ref in refs),
    )
    return advance(run, event, references=refs, clock=lambda: run.observed_ns)


def _gate(state: GraphState, runtime: Runtime[RunResources]) -> GraphState:
    resources = runtime.context
    run = _boundary(state["run"], resources)
    if run.result is not None:
        return {"run": run}
    if resources.model_preparer is not None:
        return _interpret(run, state, resources)
    if resources.script.gate is None:
        return {"run": _stop(run, StopReason.RETRIEVAL_ONLY, resources)}
    if resources.script.gate is FixtureGate.VETO:
        return {"run": _stop(run, StopReason.GATE_VETO, resources)}
    return _fixture_gate(run, state["citations"], resources)


def _interpret(
    run: RunState, state: GraphState, resources: RunResources
) -> GraphState:
    assert (
        resources.model_preparer is not None and resources.memory is not None
    )
    try:
        step = resources.model_preparer(run, resources.memory)
        run = _prepare_model_dispatch(run, step, resources)
    except InferenceError as error:
        return {"run": _stop(run, error.reason, resources)}
    except MemoryError as error:
        return _memory_failure(run, resources, error)
    except ContractError:
        return {"run": _stop(run, StopReason.INVALID_EVIDENCE, resources)}
    run = _execute_model(run, step, resources)
    return {
        "run": run,
        "context_ids": (*state["context_ids"], step.context_id),
    }


def _prepare_model_dispatch(
    run: RunState, step: ModelStep, resources: RunResources
) -> RunState:
    run = _boundary(run, resources)
    if run.result is not None:
        return run
    if step.role not in run.policy.allowed_roles:
        return _stop(run, StopReason.PERMISSION_DENIED, resources)
    if resources.revising and not _revision_dispatch_allowed(run, step):
        return _stop(run, StopReason.INVALID_EVIDENCE, resources)
    if step.derived_refs:
        run = _admit_model_context(run, step, resources)
    return _reserve_model(run, step, resources)


def _revision_dispatch_allowed(run: RunState, step: ModelStep) -> bool:
    return (
        step.role is Role.DECISION
        and not step.derived_refs
        and run.critic_revisions == 1
        and step.references == tuple(ref.evidence_id for ref in run.references)
    )


def _admit_model_context(
    run: RunState, step: ModelStep, resources: RunResources
) -> RunState:
    assert resources.memory is not None
    if step.references != tuple(ref.evidence_id for ref in step.derived_refs):
        raise ContractError(
            "derived model citations differ from approved references"
        )
    resources.memory.record_derived_context(
        run,
        step.role,
        step.context_id,
        step.derived_refs,
    )
    return _register_references(run, step.derived_refs)


def _reserve_model(
    run: RunState, step: ModelStep, resources: RunResources
) -> RunState:
    run = _boundary(run, resources)
    if run.result is not None:
        return run
    event = StepEvent(
        run.request.run_id,
        f"workflow.{run.next_sequence}",
        run.next_sequence,
        EventKind.START,
        operation_id=_model_operation(step.role, resources.revising),
        role=step.role,
        tokens=step.tokens,
        reference_ids=step.references,
    )
    return advance(run, event, clock=resources.clock)


def _model_operation(role: Role, revising: bool) -> str:
    return (
        f"{role.value}.revision"
        if revising
        else f"{role.value}.interpretation"
    )


def _execute_model(
    run: RunState, step: ModelStep, resources: RunResources
) -> RunState:
    if run.result is not None:
        return run
    assert run.active is not None
    started = resources.clock()
    timeout = _model_timeout(run, step, started)
    if timeout <= 0:
        return _stop(run, StopReason.TIMEOUT, resources)
    if resources.cancelled():
        return _stop(run, StopReason.CANCELLED, resources)
    try:
        outcome = step.invoke(timeout)
    except InferenceError as error:
        return _stop(run, error.reason, resources)
    return _complete_model(
        run, outcome, started + timeout * 1_000_000, resources
    )


def _model_timeout(run: RunState, step: ModelStep, now: int) -> int:
    assert run.active is not None
    wall = run.started_ns + run.policy.max_wall_ms * 1_000_000
    call = run.active.started_ns + run.policy.call_timeout_ms * 1_000_000
    return min(step.timeout_ms, (min(wall, call) - now) // 1_000_000)


def _complete_model(
    run: RunState,
    outcome: AgentFinding | GatedDecision,
    deadline: int,
    resources: RunResources,
) -> RunState:
    run = _boundary(run, resources)
    if run.result is not None:
        return run
    if resources.clock() >= deadline:
        return _stop(run, StopReason.TIMEOUT, resources)
    if isinstance(outcome, GatedDecision):
        return _complete_decision(run, outcome, resources)
    run = _record_model_finding(run, outcome, resources)
    return _stop(run, StopReason.RETRIEVAL_ONLY, resources)


def _record_model_finding(
    run: RunState, finding: AgentFinding, resources: RunResources
) -> RunState:
    event = replace(
        _attempt_event(run, EventKind.COMPLETE),
        reference_ids=finding.evidence_ids,
    )
    return advance(run, event, finding=finding, clock=resources.clock)


def _complete_decision(
    run: RunState, outcome: GatedDecision, resources: RunResources
) -> RunState:
    finding, proposal = outcome.finding, outcome.proposal
    assert run.active is not None
    if not _proposal_allowed(run, outcome, resources):
        return _stop(run, StopReason.INVALID_EVIDENCE, resources)
    run = _record_model_finding(run, finding, resources)
    run = _boundary(run, resources)
    if run.result is not None:
        return run
    final = _apply_gate(run, proposal, resources)
    _capture_revision(run, final, resources)
    return final


def _proposal_allowed(
    run: RunState, outcome: GatedDecision, resources: RunResources
) -> bool:
    finding, proposal = outcome.finding, outcome.proposal
    assert run.active is not None
    dispatch = run.active.dispatch
    if (
        dispatch.role is not finding.role
        or finding.evidence_ids != proposal.evidence_ids
        or finding.signal is not None
    ):
        return False
    if finding.role is Role.DECISION:
        return _decision_gate_refs(run, proposal)
    refs = resources.generalist_references
    return (
        finding.role is Role.GENERALIST
        and refs is not None
        and tuple(run.references) == refs
        and dispatch.reference_ids == proposal.evidence_ids
        and bool(proposal.evidence_ids)
    )


def _capture_revision(
    run: RunState, final: RunState, resources: RunResources
) -> None:
    capture = resources.capture_revision
    if (
        capture is not None
        and not resources.revising
        and final.phase is Phase.PASS
        and final.result is not None
        and Role.CRITIC in run.policy.allowed_roles
        and run.policy.max_critic_revisions == 1
        and run.critic_revisions == 0
    ):
        capture(
            RevisionLease(
                run,
                final.result,
                resources.clock,
                _controller=_REVISION_CONTROLLER,
            )
        )


def _decision_gate_refs(run: RunState, proposal: DecisionProposal) -> bool:
    assert run.active is not None
    if proposal.evidence_ids != run.active.dispatch.reference_ids:
        return False
    refs = tuple(
        ref
        for ref in run.references
        if ref.evidence_id in proposal.evidence_ids
    )
    return (
        len(refs) == len(proposal.evidence_ids)
        and len({ref.revision_id for ref in refs}) == 1
        and all(ref.source_id == "decision_context" for ref in refs)
        and {"fundamental", "technical", "risk"}
        <= {ref.record_locator for ref in refs}
    )


def _fixture_gate(
    run: RunState,
    citations: tuple[str, ...],
    resources: RunResources,
) -> GraphState:
    proposal = DecisionProposal(
        Action.HOLD, "Scripted gate fixture", citations, "Fixture only"
    )
    return {"run": _apply_gate(run, proposal, resources)}


def _apply_gate(
    run: RunState, proposal: DecisionProposal, resources: RunResources
) -> RunState:
    event = StepEvent(
        run.request.run_id,
        f"workflow.{run.next_sequence}",
        run.next_sequence,
        EventKind.GATE_PASS,
        reference_ids=proposal.evidence_ids,
    )
    return advance(run, event, proposal=proposal, clock=resources.clock)


def _finalize(state: GraphState, runtime: Runtime[RunResources]) -> GraphState:
    resources = runtime.context
    try:
        return {"execution": _execution(state, resources)}
    finally:
        resources.close()


def _execution(state: GraphState, resources: RunResources) -> RunExecution:
    run = state["run"]
    if run.result is None:
        raise ContractError("compiled workflow did not terminate")
    artifact, error = _artifact(run, resources)
    digest = (
        artifact.artifact_id if artifact else fingerprint(run.result.to_json())
    )
    return RunExecution(
        run.result,
        run.steps,
        run.attempts,
        run.tool_calls,
        run.tokens,
        state["context_ids"],
        artifact,
        digest,
        state.get("tool_error"),
        state.get("memory_error"),
        error,
    )


def _artifact(
    run: RunState, resources: RunResources
) -> tuple[RunArtifact | None, MemoryCode | None]:
    if resources.memory is None:
        return None, None
    try:
        return resources.memory.freeze(run), None
    except MemoryError as error:
        return None, error.code


def _to_select(state: GraphState) -> Literal["select", "finalize"]:
    return "finalize" if state["run"].result is not None else "select"


def _to_reserve(state: GraphState) -> Literal["reserve", "gate", "finalize"]:
    if state["run"].result is not None:
        return "finalize"
    return "reserve" if state["work"] is not None else "gate"


def _to_execute(state: GraphState) -> Literal["execute", "finalize"]:
    return "finalize" if state["run"].result is not None else "execute"


def _to_observe(
    state: GraphState,
) -> Literal["observe", "reserve", "select", "finalize"]:
    run = state["run"]
    if run.result is not None:
        return "finalize"
    if run.active is None:
        return "select"
    if run.active.retry_pending:
        return "reserve"
    return "observe"


def compile_workflow() -> (
    CompiledStateGraph[GraphState, RunResources, GraphState, GraphState]
):
    graph = StateGraph(
        GraphState,
        context_schema=RunResources,
        input_schema=GraphState,
        output_schema=GraphState,
    )
    graph.add_node("preflight", _preflight)
    graph.add_node("select", _select)
    graph.add_node("reserve", _reserve)
    graph.add_node("execute", _execute)
    graph.add_node("observe", _observe)
    graph.add_node("gate", _gate)
    graph.add_node("finalize", _finalize)
    _add_specialist_nodes(graph)
    _wire_routes(graph)
    return graph.compile()


def _wire_routes(
    graph: StateGraph[GraphState, RunResources, GraphState, GraphState],
) -> None:
    graph.add_edge(START, "preflight")
    graph.add_conditional_edges("preflight", _after_preflight)
    graph.add_conditional_edges("select", _to_reserve)
    graph.add_conditional_edges("reserve", _to_execute)
    graph.add_conditional_edges("execute", _to_observe)
    graph.add_conditional_edges("observe", _to_select)
    graph.add_edge("gate", "finalize")
    graph.add_edge("finalize", END)


_SPECIALISTS = (Role.FUNDAMENTAL, Role.TECHNICAL, Role.SECTOR_MACRO, Role.RISK)


def _after_preflight(
    state: GraphState, runtime: Runtime[RunResources]
) -> Literal["select", "fundamental", "finalize"]:
    if state["run"].result is None and runtime.context.specialists is not None:
        return "fundamental"
    return _to_select(state)


def _specialist_node(
    role: Role, state: GraphState, runtime: Runtime[RunResources]
) -> GraphState:
    resources = runtime.context
    run = _boundary(state["run"], resources)
    if run.result is None:
        assert resources.specialists is not None
        try:
            resources.specialists(role)
        except InferenceError as error:
            run = _stop(run, error.reason, resources)
    return {"run": _boundary(run, resources)}


def _add_specialist_nodes(
    graph: StateGraph[GraphState, RunResources, GraphState, GraphState],
) -> None:
    for role in _SPECIALISTS:

        def dispatch(
            state: GraphState,
            runtime: Runtime[RunResources],
            role: Role = role,
        ) -> GraphState:
            return _specialist_node(role, state, runtime)

        graph.add_node(role.value, dispatch)
    following = (*[role.value for role in _SPECIALISTS[1:]], "gate")
    for role, destination in zip(_SPECIALISTS, following, strict=True):
        graph.add_conditional_edges(
            role.value,
            _to_select,
            {"select": destination, "finalize": "finalize"},
        )


def run_script(
    manifest: RunManifest,
    script: WorkflowScript,
    *,
    clock: CLOCK = monotonic_ns,
    cancelled: Callable[[], bool] = _not_cancelled,
    retrieval_observer: RETRIEVAL_OBSERVER | None = None,
    model_preparer: MODEL_PREPARER | None = None,
    capture_revision: REVISION_CAPTURE | None = None,
    specialists: Callable[[Role], None] | None = None,
) -> RunExecution:
    if not isinstance(manifest, RunManifest) or not isinstance(
        script, WorkflowScript
    ):
        raise ContractError("validated run manifest and script required")
    _authorize_callbacks(script, retrieval_observer, model_preparer)
    _authorize_coordination(manifest, script, specialists, capture_revision)
    run = plan_run(manifest.request, manifest.policy, manifest, clock=clock)
    resources = RunResources(
        script,
        clock,
        cancelled,
        retrieval_observer,
        model_preparer,
        capture_revision=capture_revision,
        specialists=specialists,
    )
    return _execute_workflow(run, resources)


def _authorize_callbacks(
    script: WorkflowScript,
    retrieval_observer: RETRIEVAL_OBSERVER | None,
    model_preparer: MODEL_PREPARER | None,
) -> None:
    if (
        retrieval_observer is not None or model_preparer is not None
    ) and script.gate is not None:
        raise ContractError(
            "retrieval observer requires retrieval-only execution"
        )


def _authorize_coordination(
    manifest: RunManifest,
    script: WorkflowScript,
    specialists: Callable[[Role], None] | None,
    capture_revision: REVISION_CAPTURE | None,
) -> None:
    if specialists is None:
        return
    request = manifest.request
    if (
        not isinstance(request, ResearchRunRequest)
        or request.experiment_id not in (Experiment.E3, Experiment.E4)
        or script.steps
        or script.gate is not None
    ):
        raise ContractError("specialist coordination requires E3 or E4")
    if request.experiment_id is Experiment.E3 and (
        Role.CRITIC in manifest.policy.allowed_roles
        or capture_revision is not None
    ):
        raise ContractError("E3 cannot authorize Critic continuation")


def run_generalist_script(
    manifest: RunManifest,
    target: TargetVerification,
    references: tuple[EvidenceRef, ...],
    model_preparer: MODEL_PREPARER,
    *,
    clock: CLOCK = monotonic_ns,
    cancelled: Callable[[], bool] = _not_cancelled,
) -> RunExecution:
    """Run E2 with a controller-approved evidence set and no tool steps."""
    request = manifest.request
    if (
        not isinstance(request, ResearchRunRequest)
        or request.experiment_id is not Experiment.E2
    ):
        raise ContractError("historical E2 manifest required")
    run = plan_run(request, manifest.policy, manifest, clock=clock)
    resources = RunResources(
        WorkflowScript(target, (), None),
        clock,
        cancelled,
        model_preparer=model_preparer,
        generalist_references=references,
    )
    return _execute_workflow(run, resources)


def run_revision(
    lease: RevisionLease,
    original: RunResult,
    model_preparer: MODEL_PREPARER,
    *,
    cancelled: Callable[[], bool] = _not_cancelled,
) -> RunExecution:
    """Execute the original run's single trusted revision branch."""
    run, clock = lease.claim(original)
    assert run.target is not None
    resources = RunResources(
        WorkflowScript(run.target, (), None),
        clock,
        cancelled,
        model_preparer=model_preparer,
        revising=True,
    )
    return _execute_workflow(run, resources)


def _execute_workflow(run: RunState, resources: RunResources) -> RunExecution:
    try:
        return _invoke(run, resources)
    finally:
        resources.close()


def _invoke(run: RunState, resources: RunResources) -> RunExecution:
    graph = compile_workflow()
    initial: GraphState = {
        "run": run,
        "index": 0,
        "context_ids": (),
        "citations": (),
    }
    with tracing_context(enabled=False, parent=False):
        output = cast(
            GraphState,
            graph.invoke(
                initial,
                {"recursion_limit": _graph_limit(run, resources.script)},
                context=resources,
            ),
        )
    return output["execution"]


def _graph_limit(run: RunState, script: WorkflowScript) -> int:
    operations = min(len(script.steps), run.policy.max_steps)
    attempts = min(
        run.policy.max_tool_calls,
        operations * (run.policy.max_transient_retries + 1),
    )
    return 4 * attempts + 12
