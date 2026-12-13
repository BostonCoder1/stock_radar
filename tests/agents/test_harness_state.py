"""Component 1A scripted runs with a fixed clock and synthetic evidence."""

from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from stock_radar.agents.harness.contracts import (
    ArchiveWalkthroughRequest,
    ContractError,
    Experiment,
    ResearchRunRequest,
    Role,
    RunManifest,
    RunPolicy,
)
from stock_radar.agents.harness.evidence import (
    Action,
    AgentFinding,
    DecisionProposal,
    EvidenceRef,
    FindingStatus,
    IdentityStatus,
    PitStatus,
    TargetVerification,
)
from stock_radar.agents.harness.state import (
    DiagnosticCode,
    EventKind,
    Phase,
    RunState,
    StepEvent,
    StopReason,
    TransitionError,
    advance,
    plan_run,
)


CUTOFF = datetime(2026, 1, 5, 20, tzinfo=timezone.utc)
SECURITY = "synthetic-security"
ISSUER = "0000000042"
DIGEST = "a" * 64


@dataclass
class TestClock:
    __test__ = False
    now: int = 0

    def read(self) -> int:
        return self.now


@pytest.fixture
def clock() -> TestClock:
    return TestClock()


@pytest.fixture
def request_data() -> ResearchRunRequest:
    return ResearchRunRequest(
        "run", SECURITY, CUTOFF, Experiment.E4, "data", "strategy"
    )


@pytest.fixture
def policy() -> RunPolicy:
    return RunPolicy(
        "policy",
        "v1",
        4,
        2,
        20,
        100,
        10,
        1,
        1,
        (Role.FUNDAMENTAL, Role.CRITIC, Role.DECISION),
        ("facts",),
    )


@pytest.fixture
def manifest(
    request_data: ResearchRunRequest, policy: RunPolicy
) -> RunManifest:
    return RunManifest(
        request_data,
        DIGEST,
        "b" * 64,
        policy,
        "schema",
        "code",
        "calculator",
        "scripted",
        "none",
        seed=9,
    )


@pytest.fixture
def dated_target() -> TargetVerification:
    return TargetVerification(
        SECURITY, ISSUER, IdentityStatus.VERIFIED, CUTOFF.date(), DIGEST
    )


@pytest.fixture
def evidence() -> EvidenceRef:
    return EvidenceRef(
        "fact-1",
        "synthetic",
        "revision-1",
        "row.0",
        "data",
        DIGEST,
        "policy",
        "v1",
        SECURITY,
        ISSUER,
        True,
        IdentityStatus.VERIFIED,
        PitStatus.PIT_ELIGIBLE,
        CUTOFF,
        "payload",
    )


@pytest.fixture
def later_revision(evidence: EvidenceRef) -> EvidenceRef:
    return replace(
        evidence,
        evidence_id="fact-2",
        revision_id="revision-2",
        known_at=CUTOFF + timedelta(seconds=1),
    )


@pytest.fixture
def planned(manifest: RunManifest, clock: TestClock) -> RunState:
    return plan_run(
        manifest.request, manifest.policy, manifest, clock=clock.read
    )


def event(
    state: RunState,
    kind: EventKind,
    *,
    operation: str | None = None,
    role: Role | None = None,
    tool: str | None = None,
    tokens: int = 0,
    ids: tuple[str, ...] = (),
    reason: StopReason | None = None,
) -> StepEvent:
    seq = state.next_sequence
    responds_to = _dispatch_ref(state, operation, kind)
    return StepEvent(
        state.request.run_id,
        f"event.{seq}",
        seq,
        kind,
        operation,
        role,
        tool,
        tokens,
        ids,
        reason,
        responds_to,
    )


def _dispatch_ref(
    state: RunState, operation: str | None, kind: EventKind
) -> str | None:
    if operation is None or kind is EventKind.START:
        return None
    return state.active.dispatch.event_id if state.active else "missing"


@pytest.fixture
def running(
    planned: RunState, dated_target: TargetVerification, clock: TestClock
) -> RunState:
    return advance(
        planned,
        event(planned, EventKind.PREFLIGHT),
        clock=clock.read,
        target=dated_target,
    )


def register(
    state: RunState, evidence: EvidenceRef, clock: TestClock
) -> RunState:
    return advance(
        state,
        event(state, EventKind.REGISTER_EVIDENCE, ids=(evidence.evidence_id,)),
        references=(evidence,),
        clock=clock.read,
    )


def operation(
    state: RunState,
    clock: TestClock,
    kind: EventKind = EventKind.START,
    *,
    role: Role = Role.FUNDAMENTAL,
    name: str = "retrieve",
    tokens: int = 0,
    tool: str | None = "facts",
) -> RunState:
    return advance(
        state,
        event(
            state, kind, operation=name, role=role, tool=tool, tokens=tokens
        ),
        clock=clock.read,
    )


def scripted_trace(
    running: RunState,
    evidence: EvidenceRef,
    clock: TestClock,
) -> RunState:
    state = register(running, evidence, clock)
    state = operation(state, clock, tokens=4)
    done = event(
        state,
        EventKind.COMPLETE,
        operation="retrieve",
        role=Role.FUNDAMENTAL,
        tool="facts",
        ids=("fact-1",),
    )
    state = advance(state, done, clock=clock.read, finding=_scripted_finding())
    return _scripted_gate(state, clock)


def _scripted_finding() -> AgentFinding:
    return AgentFinding(
        Role.FUNDAMENTAL,
        FindingStatus.AVAILABLE,
        ("fact-1",),
        (),
        "Synthetic result",
        CUTOFF,
        score=Decimal("0.123456789012345678901"),
    )


def _scripted_gate(state: RunState, clock: TestClock) -> RunState:
    proposal = DecisionProposal(
        Action.HOLD, "Scripted input", ("fact-1",), "Synthetic fixture only"
    )
    gate = event(state, EventKind.GATE_PASS, ids=("fact-1",))
    return advance(state, gate, clock=clock.read, proposal=proposal)


def test_scripted_trace_passes_and_replays(
    running: RunState,
    evidence: EvidenceRef,
    clock: TestClock,
) -> None:
    first = scripted_trace(running, evidence, clock)
    clock.now = 200_000
    second = scripted_trace(running, evidence, clock)
    assert first.phase is Phase.PASS and first.result is not None
    assert second.result is not None
    assert first.result.to_json() == second.result.to_json()
    result = json.loads(first.result.to_json())
    assert result["findings"][0]["score"] == "0.123456789012345678901"
    assert [entry["kind"] for entry in result["trace"]] == [
        "preflight",
        "register_evidence",
        "start",
        "complete",
        "gate_pass",
    ]
    assert result["trace"][2]["attempt_cost"] == 1
    assert first.steps == first.attempts == first.tool_calls == 1
    assert first.tokens == 4


def test_late_revision_abstains_without_replacing_visible_revision(
    running: RunState,
    evidence: EvidenceRef,
    later_revision: EvidenceRef,
    clock: TestClock,
) -> None:
    visible = register(running, evidence, clock)
    rejected = register(visible, later_revision, clock)
    assert rejected.phase is Phase.ABSTAIN and rejected.result is not None
    assert rejected.result.stop_reason is StopReason.INVALID_EVIDENCE
    assert rejected.references == (evidence,)
    assert rejected.trace[-1].kind is EventKind.STOP
    assert visible.phase is Phase.RUNNING


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pit_status", PitStatus.PIT_UNKNOWN),
        ("pit_status", PitStatus.INVALID),
        ("known_at", None),
        ("revision_verified", False),
        ("identity_status", IdentityStatus.REFERENCE_ONLY),
        ("identity_status", IdentityStatus.CONFLICT),
        ("security_id", "other"),
        ("issuer_cik", "0000000007"),
        ("policy_id", "other"),
        ("dataset_manifest_id", "other"),
        ("policy_version", "other"),
        ("dataset_digest", "e" * 64),
    ],
)
def test_inadmissible_evidence_is_excluded(
    running: RunState,
    evidence: EvidenceRef,
    clock: TestClock,
    field: str,
    value: object,
) -> None:
    state = register(running, replace(evidence, **{field: value}), clock)
    assert state.result is not None
    assert state.result.stop_reason is StopReason.INVALID_EVIDENCE
    assert state.references == ()


@pytest.mark.parametrize("value", ["", "_bad", "has space", "é", "a" * 129])
def test_invalid_identifier(
    value: str, request_data: ResearchRunRequest
) -> None:
    with pytest.raises(ContractError, match="identifier"):
        replace(request_data, security_id=value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("experiment_id", "E4"),
        ("experiment_id", "E7"),
        ("as_of", datetime(2026, 1, 5)),
        ("security_id", ("one", "two")),
    ],
)
def test_rejects_untyped_request_fields(
    field: str,
    value: object,
    request_data: ResearchRunRequest,
) -> None:
    with pytest.raises(ContractError):
        replace(request_data, **{field: value})


def test_converts_cutoff_and_evidence_times_to_utc(
    request_data: ResearchRunRequest,
    evidence: EvidenceRef,
) -> None:
    offset = timezone(timedelta(hours=5, minutes=45))
    local = CUTOFF.astimezone(offset)
    assert (
        replace(request_data, as_of=local).as_of.isoformat()
        == CUTOFF.isoformat()
    )
    assert replace(evidence, known_at=local).known_at == CUTOFF


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_steps", -1),
        ("max_tool_calls", True),
        ("max_tokens", 0),
        ("max_tokens", 2**31),
        ("max_wall_ms", 2.5),
        ("call_timeout_ms", 0),
        ("max_transient_retries", -1),
        ("max_critic_revisions", 2),
        ("allowed_roles", [Role.CRITIC]),
        ("allowed_roles", ("critic",)),
        ("allowed_tool_ids", ("facts", "facts")),
    ],
)
def test_invalid_budgets_and_permissions(
    policy: RunPolicy,
    field: str,
    value: object,
) -> None:
    with pytest.raises(ContractError):
        replace(policy, **{field: value})


@pytest.mark.parametrize("arm", [Experiment.E1, Experiment.E2, Experiment.E3])
def test_rejects_critic_permission_outside_e4(
    manifest: RunManifest,
    request_data: ResearchRunRequest,
    arm: Experiment,
) -> None:
    with pytest.raises(ContractError, match="role unavailable"):
        replace(manifest, request=replace(request_data, experiment_id=arm))


def test_manifest_mismatch_rejects_plan(
    manifest: RunManifest, clock: TestClock
) -> None:
    request = replace(manifest.request, dataset_manifest_id="other")
    with pytest.raises(ContractError, match="manifest"):
        plan_run(request, manifest.policy, manifest, clock=clock.read)
    with pytest.raises(ContractError, match="digest"):
        replace(manifest, dataset_digest="wrong")
    with pytest.raises(ContractError):
        replace(manifest, seed=True)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        (
            "identity_status",
            IdentityStatus.REFERENCE_ONLY,
            StopReason.IDENTITY_UNRESOLVED,
        ),
        (
            "identity_status",
            IdentityStatus.CONFLICT,
            StopReason.IDENTITY_CONFLICT,
        ),
        ("identity_date", date(2026, 1, 4), StopReason.IDENTITY_UNRESOLVED),
        ("security_id", "other", StopReason.IDENTITY_CONFLICT),
        ("dataset_digest", "c" * 64, StopReason.INVALID_EVIDENCE),
    ],
)
def test_preflight_failures(
    planned: RunState,
    dated_target: TargetVerification,
    clock: TestClock,
    field: str,
    value: object,
    reason: StopReason,
) -> None:
    state = advance(
        planned,
        event(planned, EventKind.PREFLIGHT),
        clock=clock.read,
        target=replace(dated_target, **{field: value}),
    )
    assert state.result is not None and state.result.stop_reason is reason
    assert planned.phase is Phase.PLANNED


def test_unauthorized_role_and_tool_block_dispatch(
    running: RunState,
    clock: TestClock,
) -> None:
    with pytest.raises(TransitionError, match="permitted"):
        operation(running, clock, role=Role.TECHNICAL)
    with pytest.raises(TransitionError, match="permitted"):
        operation(running, clock, tool="unapproved")
    assert running.active is None and running.attempts == 0


def test_exact_retry_consumption_and_exhaustion(
    running: RunState,
    clock: TestClock,
) -> None:
    first = operation(running, clock, tokens=6)
    pending = operation(first, clock, EventKind.TRANSIENT_FAILURE)
    retry = operation(pending, clock, EventKind.RETRY, tokens=7)
    failed = operation(retry, clock, EventKind.TRANSIENT_FAILURE)
    assert failed.steps == 1
    assert failed.attempts == failed.tool_calls == 2
    assert failed.tokens == 13
    assert failed.result is not None
    assert failed.result.stop_reason is StopReason.RETRY_EXHAUSTED
    assert [entry.kind for entry in failed.trace[-2:]] == [
        EventKind.TRANSIENT_FAILURE,
        EventKind.STOP,
    ]


def test_rejects_unsolicited_completion_retry_and_overlapping_step(
    running: RunState,
    clock: TestClock,
) -> None:
    with pytest.raises(TransitionError, match="no matching"):
        operation(running, clock, EventKind.COMPLETE)
    active = operation(running, clock)
    with pytest.raises(TransitionError, match="another"):
        operation(active, clock, name="overlap")
    with pytest.raises(TransitionError, match="transient"):
        operation(active, clock, EventKind.RETRY)
    pending = operation(active, clock, EventKind.TRANSIENT_FAILURE)
    with pytest.raises(TransitionError, match="identity"):
        operation(pending, clock, EventKind.RETRY, tool=None)


@pytest.mark.parametrize("millis", [10, 100])
def test_deadline_boundary_blocks_completion(
    running: RunState,
    clock: TestClock,
    millis: int,
) -> None:
    state = operation(running, clock)
    clock.now = millis * 1_000_000
    stopped = operation(state, clock, EventKind.COMPLETE)
    assert stopped.result is not None
    assert stopped.result.stop_reason is StopReason.TIMEOUT
    assert stopped.active is None


def test_run_deadline_also_applies_in_preflight(
    planned: RunState,
    clock: TestClock,
    dated_target: TargetVerification,
) -> None:
    clock.now = planned.policy.max_wall_ms * 1_000_000
    stopped = advance(
        planned,
        event(planned, EventKind.PREFLIGHT),
        clock=clock.read,
        target=dated_target,
    )
    assert stopped.result is not None
    assert stopped.result.stop_reason is StopReason.TIMEOUT


def test_clock_rejects_reversal_and_boolean(
    running: RunState,
    clock: TestClock,
) -> None:
    clock.now = 1
    active = operation(running, clock)
    clock.now = 0
    with pytest.raises(TransitionError, match="monotonic"):
        operation(active, clock, EventKind.COMPLETE)
    with pytest.raises(TransitionError, match="monotonic"):
        advance(
            active,
            event(active, EventKind.STOP, reason=StopReason.CANCELLED),
            clock=lambda: True,
        )


@pytest.mark.parametrize("field", ["tokens", "steps", "tools"])
def test_budget_exhaustion_never_charges_rejected_attempt(
    running: RunState,
    clock: TestClock,
    field: str,
) -> None:
    state = running
    if field == "steps":
        for index in range(running.policy.max_steps):
            name = f"step.{index}"
            state = operation(state, clock, name=name, tool=None)
            state = operation(
                state, clock, EventKind.COMPLETE, name=name, tool=None
            )
    if field == "tools":
        for index in range(running.policy.max_tool_calls):
            name = f"tool.{index}"
            state = operation(state, clock, name=name)
            state = operation(state, clock, EventKind.COMPLETE, name=name)
    blocked = operation(state, clock, tokens=21 if field == "tokens" else 0)
    assert blocked.result is not None
    assert blocked.result.stop_reason is StopReason.BUDGET_EXHAUSTED
    assert blocked.attempts == state.attempts


def test_sequence_and_event_ids_are_validated(
    running: RunState,
    clock: TestClock,
) -> None:
    valid = event(running, EventKind.STOP, reason=StopReason.CANCELLED)
    for invalid in (
        replace(valid, sequence=9),
        replace(valid, run_id="other"),
        replace(valid, event_id=running.trace[0].event_id),
        replace(valid, event_id="controller:stop.1"),
    ):
        with pytest.raises(TransitionError):
            advance(running, invalid, clock=clock.read)
    with pytest.raises(ContractError):
        replace(valid, sequence=True)


def test_state_and_completed_run_cannot_be_mutated(
    running: RunState,
    evidence: EvidenceRef,
    clock: TestClock,
) -> None:
    stopped = scripted_trace(running, evidence, clock)
    with pytest.raises(FrozenInstanceError):
        setattr(stopped, "phase", Phase.RUNNING)
    with pytest.raises(TransitionError, match="controller"):
        replace(stopped, phase=Phase.RUNNING, result=None)
    with pytest.raises(TransitionError, match="terminal"):
        advance(
            stopped,
            event(stopped, EventKind.STOP, reason=StopReason.CANCELLED),
            clock=clock.read,
        )
    assert stopped.phase is Phase.PASS and running.phase is Phase.RUNNING


def _review(state: RunState, clock: TestClock, name: str) -> RunState:
    started = operation(state, clock, role=Role.CRITIC, name=name, tool=None)
    return operation(
        started,
        clock,
        EventKind.CRITIC_REVISION,
        role=Role.CRITIC,
        name=name,
        tool=None,
    )


def test_critic_cannot_revise_twice(
    running: RunState, clock: TestClock
) -> None:
    revised = _review(running, clock, "review.1")
    stopped = _review(revised, clock, "review.2")
    assert revised.critic_revisions == stopped.critic_revisions == 1
    assert stopped.result is not None
    assert stopped.result.stop_reason is StopReason.BUDGET_EXHAUSTED


def test_finding_citations_must_resolve(
    running: RunState, clock: TestClock
) -> None:
    state = operation(running, clock)
    finding = AgentFinding(
        Role.FUNDAMENTAL,
        FindingStatus.AVAILABLE,
        ("unknown",),
        (),
        "Synthetic",
        CUTOFF,
    )
    done = event(
        state,
        EventKind.COMPLETE,
        operation="retrieve",
        role=Role.FUNDAMENTAL,
        tool="facts",
        ids=("unknown",),
    )
    with pytest.raises(TransitionError, match="citation"):
        advance(state, done, clock=clock.read, finding=finding)
    assert state.findings == ()


def test_isolated_runs_do_not_share_evidence(
    running: RunState,
    evidence: EvidenceRef,
    manifest: RunManifest,
    clock: TestClock,
    dated_target: TargetVerification,
) -> None:
    first = register(running, evidence, clock)
    other_request = replace(manifest.request, run_id="independent")
    second = plan_run(
        other_request,
        manifest.policy,
        replace(manifest, request=other_request),
        clock=clock.read,
    )
    second = advance(
        second,
        event(second, EventKind.PREFLIGHT),
        clock=clock.read,
        target=dated_target,
    )
    assert first.references == (evidence,)
    assert second.references == () and second.next_sequence == 2


@pytest.fixture
def archive(manifest: RunManifest, clock: TestClock) -> RunState:
    request = ArchiveWalkthroughRequest("archive", ISSUER, "data", "strategy")
    state = plan_run(
        request,
        manifest.policy,
        replace(manifest, request=request),
        clock=clock.read,
    )
    target = TargetVerification(
        None, ISSUER, IdentityStatus.VERIFIED, None, DIGEST
    )
    return advance(
        state,
        event(state, EventKind.PREFLIGHT),
        clock=clock.read,
        target=target,
    )


def test_archive_is_descriptive_and_cannot_pass_action_gate(
    archive: RunState,
    evidence: EvidenceRef,
    clock: TestClock,
) -> None:
    scoped = replace(
        evidence,
        security_id=None,
        known_at=None,
        pit_status=PitStatus.PIT_UNKNOWN,
        identity_status=IdentityStatus.REFERENCE_ONLY,
    )
    state = register(archive, scoped, clock)
    proposal = DecisionProposal(
        Action.HOLD, "Scripted", (scoped.evidence_id,), "Unknown"
    )
    gate = event(state, EventKind.GATE_PASS, ids=proposal.evidence_ids)
    stopped = advance(state, gate, clock=clock.read, proposal=proposal)
    assert stopped.result is not None and stopped.result.descriptive_only
    assert stopped.result.stop_reason is StopReason.GATE_VETO
    assert stopped.result.proposal is None
    assert stopped.references == (scoped,)


def test_does_not_accept_completion_from_prior_attempt(
    running: RunState,
    clock: TestClock,
) -> None:
    first = operation(running, clock)
    pending = operation(first, clock, EventKind.TRANSIENT_FAILURE)
    retry = operation(pending, clock, EventKind.RETRY)
    done = event(
        retry,
        EventKind.COMPLETE,
        operation="retrieve",
        role=Role.FUNDAMENTAL,
        tool="facts",
    )
    stale = replace(done, responds_to=first.trace[-1].event_id)
    with pytest.raises(TransitionError, match="stale"):
        advance(retry, stale, clock=clock.read)
    assert advance(retry, done, clock=clock.read).active is None


def test_separately_late_observation_is_blocked(
    running: RunState,
    evidence: EvidenceRef,
    clock: TestClock,
) -> None:
    late = replace(
        evidence,
        evidence_id="late",
        record_locator="row.1",
        known_at=CUTOFF + timedelta(days=1),
    )
    state = register(running, late, clock)
    assert (
        state.result is not None
        and state.result.stop_reason is StopReason.INVALID_EVIDENCE
    )
    assert state.references == ()


@pytest.mark.parametrize(
    "reason",
    [
        StopReason.GATE_VETO,
        StopReason.CANCELLED,
        StopReason.PERMISSION_DENIED,
        StopReason.EVIDENCE_UNAVAILABLE,
        StopReason.MALFORMED_RESULT,
        StopReason.INVALID_INPUT,
    ],
)
def test_controller_abstention_records_reason(
    running: RunState,
    clock: TestClock,
    reason: StopReason,
) -> None:
    terminal = advance(
        running,
        event(running, EventKind.STOP, reason=reason),
        clock=clock.read,
    )
    assert terminal.phase is Phase.ABSTAIN and terminal.result is not None
    assert terminal.result.stop_reason is reason
    assert terminal.result.trace[-1].reason is reason
    assert terminal.result.proposal is None


def test_duplicate_evidence_id_cannot_replace_admitted_reference(
    running: RunState,
    evidence: EvidenceRef,
    clock: TestClock,
) -> None:
    visible = register(running, evidence, clock)
    with pytest.raises(TransitionError, match="duplicate evidence"):
        register(visible, replace(evidence, revision_id="different"), clock)
    assert visible.references == (evidence,)


def test_archive_rejects_actionable_finding(
    archive: RunState,
    clock: TestClock,
) -> None:
    active = operation(archive, clock)
    finding = AgentFinding(
        Role.FUNDAMENTAL,
        FindingStatus.AVAILABLE,
        (),
        (),
        "Historical claim",
        None,
        signal=Action.BUY,
    )
    done = event(
        active,
        EventKind.COMPLETE,
        operation="retrieve",
        role=Role.FUNDAMENTAL,
        tool="facts",
    )
    with pytest.raises(TransitionError, match="descriptive"):
        advance(active, done, clock=clock.read, finding=finding)
    assert active.findings == ()


def test_gate_requires_registered_matching_evidence(
    running: RunState,
    clock: TestClock,
) -> None:
    gate = event(running, EventKind.GATE_PASS, ids=("absent",))
    proposal = DecisionProposal(
        Action.HOLD, "Scripted", ("absent",), "Synthetic"
    )
    with pytest.raises(TransitionError, match="citation"):
        advance(running, gate, clock=clock.read, proposal=proposal)
    with pytest.raises(TransitionError, match="proposal"):
        advance(running, gate, clock=clock.read)
    assert running.result is None


def test_structured_transient_diagnostic_is_retained(
    running: RunState,
    clock: TestClock,
) -> None:
    active = operation(running, clock)
    failure = event(
        active,
        EventKind.TRANSIENT_FAILURE,
        operation="retrieve",
        role=Role.FUNDAMENTAL,
        tool="facts",
    )
    coded = replace(failure, diagnostic_code=DiagnosticCode.RATE_LIMITED)
    pending = advance(active, coded, clock=clock.read)
    assert pending.trace[-1].diagnostic_code is DiagnosticCode.RATE_LIMITED
    with pytest.raises(ContractError, match="diagnostic"):
        replace(failure, diagnostic_code="provider supplied text")
