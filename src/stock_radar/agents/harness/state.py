"""Pure controller transitions for Component 1A."""

from dataclasses import InitVar, asdict, dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
import json
from time import monotonic_ns
from typing import Callable

from .contracts import (
    ContractError,
    ResearchRunRequest,
    Role,
    RunManifest,
    RunPolicy,
    RUN_REQUEST,
    validate_count,
    validate_ids,
    validate_id_tuple,
)
from .evidence import (
    Action,
    PORTFOLIO_VERSION,
    REDUCTIONS,
    AgentFinding,
    DecisionProposal,
    EvidenceRef,
    IdentityStatus,
    PositionOrder,
    TargetVerification,
)


class Phase(StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    PASS = "pass"
    ABSTAIN = "abstain"


class EventKind(StrEnum):
    PREFLIGHT = "preflight"
    START = "start"
    COMPLETE = "complete"
    TRANSIENT_FAILURE = "transient_failure"
    RETRY = "retry"
    REGISTER_EVIDENCE = "register_evidence"
    CRITIC_REVISION = "critic_revision"
    GATE_PASS = "gate_pass"
    STOP = "stop"


class StopReason(StrEnum):
    GATE_PASSED = "gate_passed"
    INVALID_INPUT = "invalid_input"
    IDENTITY_UNRESOLVED = "identity_unresolved"
    IDENTITY_CONFLICT = "identity_conflict"
    INVALID_EVIDENCE = "invalid_evidence"
    EVIDENCE_UNAVAILABLE = "evidence_unavailable"
    PERMISSION_DENIED = "permission_denied"
    MALFORMED_RESULT = "malformed_result"
    GATE_VETO = "gate_veto"
    RETRIEVAL_ONLY = "retrieval_only"
    RETRY_EXHAUSTED = "retry_exhausted"
    BUDGET_EXHAUSTED = "budget_exhausted"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class DiagnosticCode(StrEnum):
    TRANSIENT_TRANSPORT = "transient_transport"
    RATE_LIMITED = "rate_limited"
    SERVICE_UNAVAILABLE = "service_unavailable"
    INVALID_SHAPE = "invalid_shape"
    INTEGRITY_FAILURE = "integrity_failure"
    EVIDENCE_UNAVAILABLE = "evidence_unavailable"


class TransitionError(ContractError):
    """No state was changed by a rejected transition."""


_DISPATCH = frozenset({EventKind.START, EventKind.RETRY})
_OPERATION = _DISPATCH | {
    EventKind.COMPLETE,
    EventKind.TRANSIENT_FAILURE,
    EventKind.CRITIC_REVISION,
}
_RUNNING = _OPERATION | {EventKind.REGISTER_EVIDENCE, EventKind.GATE_PASS}
_CONTROLLER = object()


@dataclass(frozen=True, slots=True)
class StepEvent:
    run_id: str
    event_id: str
    sequence: int
    kind: EventKind
    operation_id: str | None = None
    role: Role | None = None
    tool_id: str | None = None
    tokens: int = 0
    reference_ids: tuple[str, ...] = ()
    reason: StopReason | None = None
    responds_to: str | None = None
    diagnostic_code: DiagnosticCode | None = None

    def __post_init__(self) -> None:
        validate_ids(self.run_id, self.event_id)
        validate_count(self.sequence, 1)
        validate_count(self.tokens)
        validate_id_tuple(self.reference_ids)
        if not isinstance(self.kind, EventKind):
            raise ContractError("invalid event kind")
        self._validate_operation()
        self._validate_event_metadata()
        if self.diagnostic_code is not None and not isinstance(
            self.diagnostic_code, DiagnosticCode
        ):
            raise ContractError("typed event diagnostic code required")

    def _validate_event_metadata(self) -> None:
        if self.reference_ids and self.kind in (
            EventKind.PREFLIGHT,
            EventKind.STOP,
        ):
            raise ContractError("unexpected reference IDs")
        if self.kind not in _DISPATCH and self.tokens:
            raise ContractError("token reservations belong to dispatch events")
        if self.kind is EventKind.STOP:
            if (
                not isinstance(self.reason, StopReason)
                or self.reason is StopReason.GATE_PASSED
            ):
                raise ContractError("stop requires an abstention reason")
        elif self.reason is not None:
            raise ContractError("unexpected stop reason")

    def _validate_operation(self) -> None:
        if self.kind not in _OPERATION:
            fields = (
                self.operation_id,
                self.role,
                self.tool_id,
                self.responds_to,
            )
            if any(value is not None for value in fields):
                raise ContractError("unexpected operation metadata")
            return
        if self.operation_id is None or not isinstance(self.role, Role):
            raise ContractError("typed operation and role required")
        validate_ids(self.operation_id)
        if self.tool_id is not None:
            validate_ids(self.tool_id)
        if (self.responds_to is None) != (self.kind is EventKind.START):
            raise ContractError("operation dispatch reference mismatch")
        if self.responds_to is not None:
            validate_ids(self.responds_to)

    @property
    def step_cost(self) -> int:
        return int(self.kind is EventKind.START)

    @property
    def attempt_cost(self) -> int:
        return int(self.kind in _DISPATCH)


@dataclass(frozen=True, slots=True)
class _Attempt:
    dispatch: StepEvent
    started_ns: int
    retries: int = 0
    retry_pending: bool = False


@dataclass(frozen=True, slots=True)
class RunResult:
    manifest: RunManifest
    status: Phase
    stop_reason: StopReason
    findings: tuple[AgentFinding, ...]
    references: tuple[EvidenceRef, ...]
    trace: tuple[StepEvent, ...]
    proposal: DecisionProposal | None
    target: TargetVerification | None
    _controller: InitVar[object] = None

    def __post_init__(self, _controller: object) -> None:
        if _controller is not _CONTROLLER:
            raise TransitionError("results originate from the run controller")

    @property
    def run_id(self) -> str:
        return self.manifest.request.run_id

    @property
    def descriptive_only(self) -> bool:
        return not isinstance(self.manifest.request, ResearchRunRequest)

    def to_json(self) -> str:
        result = asdict(self)
        for row, event in zip(result["trace"], self.trace, strict=True):
            row.update(
                step_cost=event.step_cost, attempt_cost=event.attempt_cost
            )
        result["descriptive_only"] = self.descriptive_only
        return json.dumps(
            result,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            default=_encode_value,
        )


def _encode_value(value: object) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError("unsupported run serialization value")


@dataclass(frozen=True, slots=True)
class RunState:
    manifest: RunManifest
    started_ns: int
    observed_ns: int
    phase: Phase = Phase.PLANNED
    steps: int = 0
    attempts: int = 0
    tool_calls: int = 0
    tokens: int = 0
    critic_revisions: int = 0
    target: TargetVerification | None = None
    active: _Attempt | None = None
    findings: tuple[AgentFinding, ...] = ()
    references: tuple[EvidenceRef, ...] = ()
    trace: tuple[StepEvent, ...] = ()
    result: RunResult | None = None
    _controller: InitVar[object] = None

    def __post_init__(self, _controller: object) -> None:
        if _controller is not _CONTROLLER:
            raise TransitionError("state originates from the run controller")

    @property
    def next_sequence(self) -> int:
        return len(self.trace) + 1

    @property
    def request(self) -> RUN_REQUEST:
        return self.manifest.request

    @property
    def policy(self) -> RunPolicy:
        return self.manifest.policy


CLOCK = Callable[[], int]


def _clock_value(clock: CLOCK, earliest: int = 0) -> int:
    now = clock()
    if type(now) is not int or now < earliest:
        raise TransitionError("monotonic nanosecond clock required")
    return now


def plan_run(
    request: RUN_REQUEST,
    policy: RunPolicy,
    manifest: RunManifest,
    *,
    clock: CLOCK = monotonic_ns,
) -> RunState:
    if not isinstance(manifest, RunManifest):
        raise ContractError("typed run manifest required")
    if request != manifest.request or policy != manifest.policy:
        raise ContractError("request or policy does not match manifest")
    now = _clock_value(clock)
    return RunState(manifest, now, now, _controller=_CONTROLLER)


def advance(
    state: RunState,
    event: StepEvent,
    *,
    clock: CLOCK = monotonic_ns,
    target: TargetVerification | None = None,
    references: tuple[EvidenceRef, ...] = (),
    finding: AgentFinding | None = None,
    proposal: DecisionProposal | None = None,
) -> RunState:
    """Apply one controller event or reject it without changing the input state."""
    _validate_event(state, event)
    _validate_payload(event, target, references, finding, proposal)
    now = _clock_value(clock, state.observed_ns)
    reason = _timeout(state, now)
    if reason is not None:
        return _abstain(state, event, now, reason)
    if event.kind is EventKind.STOP:
        assert event.reason is not None
        return _abstain(state, event, now, event.reason)
    if target is not None:
        return _preflight(state, event, now, target)
    if event.kind in _OPERATION:
        return _operate(state, event, now, finding)
    if event.kind is EventKind.REGISTER_EVIDENCE:
        return _register(state, event, now, references)
    assert proposal is not None
    return _pass_gate(state, event, now, proposal)


def _validate_event(state: RunState, event: StepEvent) -> None:
    if state.result is not None:
        raise TransitionError("terminal state is immutable")
    if (
        event.run_id != state.request.run_id
        or event.sequence != state.next_sequence
    ):
        raise TransitionError("event run ID or sequence mismatch")
    if event.event_id.startswith("controller:"):
        raise TransitionError("event ID uses the controller namespace")
    if any(previous.event_id == event.event_id for previous in state.trace):
        raise TransitionError("duplicate event ID")
    if event.kind is EventKind.STOP:
        return
    if state.phase is Phase.PLANNED and event.kind is EventKind.PREFLIGHT:
        return
    if state.phase is Phase.RUNNING and event.kind in _RUNNING:
        return
    raise TransitionError("event cannot run in this phase")


def _validate_payload(
    event: StepEvent,
    target: TargetVerification | None,
    references: tuple[EvidenceRef, ...],
    finding: AgentFinding | None,
    proposal: DecisionProposal | None,
) -> None:
    if (target is not None) != (event.kind is EventKind.PREFLIGHT):
        raise TransitionError("preflight requires target verification")
    if target is not None and not isinstance(target, TargetVerification):
        raise TransitionError("invalid target verification")
    if type(references) is not tuple or not all(
        isinstance(ref, EvidenceRef) for ref in references
    ):
        raise TransitionError("typed evidence tuple required")
    if bool(references) != (event.kind is EventKind.REGISTER_EVIDENCE):
        raise TransitionError("unexpected or missing evidence payload")
    if finding is not None and (
        event.kind is not EventKind.COMPLETE
        or not isinstance(finding, AgentFinding)
    ):
        raise TransitionError("unexpected or invalid finding")
    if (proposal is not None) != (event.kind is EventKind.GATE_PASS):
        raise TransitionError("gate pass requires validated proposal")
    if proposal is not None and not isinstance(proposal, DecisionProposal):
        raise TransitionError("invalid proposal")


def _timeout(state: RunState, now: int) -> StopReason | None:
    policy = state.policy
    if now - state.started_ns >= policy.max_wall_ms * 1_000_000:
        return StopReason.TIMEOUT
    active = state.active
    if active is not None and not active.retry_pending:
        if now - active.started_ns >= policy.call_timeout_ms * 1_000_000:
            return StopReason.TIMEOUT
    return None


def _preflight(
    state: RunState,
    event: StepEvent,
    now: int,
    target: TargetVerification,
) -> RunState:
    reason = _target_issue(state.manifest, target)
    if reason is not None:
        return _abstain(state, event, now, reason)
    return replace(
        _record(state, event, now),
        phase=Phase.RUNNING,
        target=target,
        _controller=_CONTROLLER,
    )


def _target_issue(
    manifest: RunManifest,
    target: TargetVerification,
) -> StopReason | None:
    request = manifest.request
    if target.dataset_digest != manifest.dataset_digest:
        return StopReason.INVALID_EVIDENCE
    if target.identity_status is IdentityStatus.CONFLICT:
        return StopReason.IDENTITY_CONFLICT
    if target.identity_status is not IdentityStatus.VERIFIED:
        return StopReason.IDENTITY_UNRESOLVED
    if target.security_id != request.security_id:
        return StopReason.IDENTITY_CONFLICT
    if isinstance(request, ResearchRunRequest):
        if target.identity_date != request.as_of.date():
            return StopReason.IDENTITY_UNRESOLVED
    elif target.issuer_cik != request.issuer_cik:
        return StopReason.IDENTITY_CONFLICT
    return None


def _record(state: RunState, event: StepEvent, now: int) -> RunState:
    return replace(
        state,
        trace=(*state.trace, event),
        observed_ns=now,
        _controller=_CONTROLLER,
    )


def _abstain(
    state: RunState,
    event: StepEvent,
    now: int,
    reason: StopReason,
) -> RunState:
    stop = StepEvent(
        event.run_id,
        event.event_id,
        event.sequence,
        EventKind.STOP,
        reason=reason,
        diagnostic_code=event.diagnostic_code,
    )
    return _finish(_record(state, stop, now), Phase.ABSTAIN, reason, None)


def _finish(
    state: RunState,
    status: Phase,
    reason: StopReason,
    proposal: DecisionProposal | None,
) -> RunState:
    result = RunResult(
        state.manifest,
        status,
        reason,
        state.findings,
        state.references,
        state.trace,
        proposal,
        state.target,
        _CONTROLLER,
    )
    return replace(
        state,
        phase=status,
        result=result,
        active=None,
        _controller=_CONTROLLER,
    )


def _cite(state: RunState, ids: tuple[str, ...]) -> None:
    if not set(ids) <= {record.evidence_id for record in state.references}:
        raise TransitionError(
            "citation does not resolve to registered evidence"
        )


def _register(
    state: RunState,
    event: StepEvent,
    now: int,
    references: tuple[EvidenceRef, ...],
) -> RunState:
    if state.active is not None:
        raise TransitionError(
            "complete the active operation before evidence registration"
        )
    combined = (*state.references, *references)
    ids = tuple(ref.evidence_id for ref in references)
    if ids != event.reference_ids:
        raise TransitionError("evidence payload and reference IDs differ")
    if len({ref.evidence_id for ref in combined}) != len(combined):
        raise TransitionError("duplicate evidence ID")
    if any(not _matches_evidence(state, ref) for ref in references):
        return _abstain(state, event, now, StopReason.INVALID_EVIDENCE)
    return replace(
        _record(state, event, now),
        references=combined,
        _controller=_CONTROLLER,
    )


def _matches_evidence(state: RunState, ref: EvidenceRef) -> bool:
    assert state.target is not None
    if (
        ref.issuer_cik is not None
        and ref.issuer_cik != state.target.issuer_cik
    ):
        return False
    return ref.is_admissible(state.manifest)


def _pass_gate(
    state: RunState,
    event: StepEvent,
    now: int,
    proposal: DecisionProposal,
) -> RunState:
    if state.active is not None:
        raise TransitionError("mandatory gate requires completed operations")
    if proposal.evidence_ids != event.reference_ids:
        raise TransitionError("proposal and gate reference IDs differ")
    _cite(state, proposal.evidence_ids)
    if not isinstance(state.request, ResearchRunRequest):
        return _abstain(state, event, now, StopReason.GATE_VETO)
    if proposal.action is Action.ABSTAIN or not proposal.evidence_ids:
        return _abstain(state, event, now, StopReason.EVIDENCE_UNAVAILABLE)
    if not _position_gate(state, proposal):
        return _abstain(state, event, now, StopReason.GATE_VETO)
    return _finish(
        _record(state, event, now),
        Phase.PASS,
        StopReason.GATE_PASSED,
        proposal,
    )


def _position_gate(state: RunState, proposal: DecisionProposal) -> bool:
    order = proposal.position_order
    if state.manifest.schema_version != PORTFOLIO_VERSION:
        return order is None and proposal.action not in REDUCTIONS
    if proposal.action not in (*REDUCTIONS, Action.BUY, Action.HOLD):
        return order is None
    return (
        state.target is not None
        and order is not None
        and order.action is proposal.action
        and order.admissible(state.manifest, state.target)
        and _order_cited(state, proposal, order)
    )


def _order_cited(
    state: RunState, proposal: DecisionProposal, order: PositionOrder
) -> bool:
    return any(
        ref.evidence_id in proposal.evidence_ids
        and (
            ref == order.reference
            or (
                ref.source_id == "decision_context"
                and ref.record_locator == Role.RISK.value
                and ref.evidence_id == order.citation_id(ref.revision_id)
            )
        )
        for ref in state.references
    )


def _operate(
    state: RunState,
    event: StepEvent,
    now: int,
    finding: AgentFinding | None,
) -> RunState:
    if event.role not in state.policy.allowed_roles or (
        event.tool_id is not None
        and event.tool_id not in state.policy.allowed_tool_ids
    ):
        raise TransitionError("operation role or tool is not permitted")
    _cite(state, event.reference_ids)
    if event.kind is EventKind.START:
        if state.active is not None:
            raise TransitionError("another operation is active")
        if any(
            entry.operation_id == event.operation_id for entry in state.trace
        ):
            raise TransitionError("operation ID already used")
        return _dispatch(state, event, now, 0)
    active = _matching_attempt(state, event)
    if event.kind is EventKind.RETRY:
        return _dispatch(state, event, now, active.retries + 1)
    if event.kind is EventKind.TRANSIENT_FAILURE:
        return _transient(state, event, now, active)
    return _complete(state, event, now, finding)


def _matching_attempt(state: RunState, event: StepEvent) -> _Attempt:
    active = state.active
    if active is None:
        raise TransitionError("no matching active operation")
    started = active.dispatch
    if _operation_key(event) != _operation_key(started):
        raise TransitionError("attempt changes operation identity")
    if event.responds_to != started.event_id:
        raise TransitionError("event references a stale dispatch")
    if active.retry_pending != (event.kind is EventKind.RETRY):
        raise TransitionError("retry requires a transient failure")
    if (
        event.kind is EventKind.RETRY
        and event.reference_ids != started.reference_ids
    ):
        raise TransitionError("retry changes input evidence scope")
    return active


def _operation_key(
    event: StepEvent,
) -> tuple[str | None, Role | None, str | None]:
    return event.operation_id, event.role, event.tool_id


def _dispatch(
    state: RunState,
    event: StepEvent,
    now: int,
    retries: int,
) -> RunState:
    steps = state.steps + event.step_cost
    tool_calls = state.tool_calls + int(event.tool_id is not None)
    tokens = state.tokens + event.tokens
    policy = state.policy
    if (
        steps > policy.max_steps
        or tool_calls > policy.max_tool_calls
        or tokens > policy.max_tokens
    ):
        return _abstain(state, event, now, StopReason.BUDGET_EXHAUSTED)
    return replace(
        _record(state, event, now),
        steps=steps,
        tokens=tokens,
        attempts=state.attempts + event.attempt_cost,
        tool_calls=tool_calls,
        active=_Attempt(event, now, retries),
        _controller=_CONTROLLER,
    )


def _transient(
    state: RunState,
    event: StepEvent,
    now: int,
    active: _Attempt,
) -> RunState:
    recorded = _record(state, event, now)
    if active.retries >= state.policy.max_transient_retries:
        stop = StepEvent(
            event.run_id,
            f"controller:stop.{event.sequence}",
            recorded.next_sequence,
            EventKind.STOP,
            reason=StopReason.RETRY_EXHAUSTED,
        )
        return _abstain(recorded, stop, now, StopReason.RETRY_EXHAUSTED)
    return replace(
        recorded,
        active=replace(active, retry_pending=True),
        _controller=_CONTROLLER,
    )


def _complete(
    state: RunState,
    event: StepEvent,
    now: int,
    finding: AgentFinding | None,
) -> RunState:
    revisions = state.critic_revisions
    if event.kind is EventKind.CRITIC_REVISION:
        if event.role is not Role.CRITIC:
            raise TransitionError("only Critic may request revision")
        if revisions >= state.policy.max_critic_revisions:
            return _abstain(state, event, now, StopReason.BUDGET_EXHAUSTED)
        revisions += 1
    findings = state.findings
    if finding is not None:
        _validate_finding(state, event, finding)
        findings = (*findings, finding)
    return replace(
        _record(state, event, now),
        findings=findings,
        critic_revisions=revisions,
        active=None,
        _controller=_CONTROLLER,
    )


def _validate_finding(
    state: RunState, event: StepEvent, finding: AgentFinding
) -> None:
    cutoff = (
        state.request.as_of
        if isinstance(state.request, ResearchRunRequest)
        else None
    )
    if (
        finding.role != event.role
        or finding.as_of != cutoff
        or finding.evidence_ids != event.reference_ids
    ):
        raise TransitionError("finding role, cutoff or citations do not match")
    if cutoff is None and finding.signal not in (None, Action.ABSTAIN):
        raise TransitionError("archive findings must remain descriptive")
