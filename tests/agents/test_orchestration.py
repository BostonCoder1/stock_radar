"""Offline acceptance tests for the compiled orchestration graph."""

from dataclasses import FrozenInstanceError, dataclass, replace
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
import socket
import sqlite3
from typing import Callable

import pytest
from langgraph.graph.state import CompiledStateGraph

from stock_radar.agents.harness import orchestration
from stock_radar.agents.harness.bundles import MemoryCode, MemoryError
from stock_radar.agents.harness.contracts import (
    ArchiveWalkthroughRequest,
    Experiment,
    ResearchRunRequest,
    Role,
    RunManifest,
    RunPolicy,
)
from stock_radar.agents.harness.evidence import (
    IdentityStatus,
    TargetVerification,
)
from stock_radar.agents.harness.memory import WithinRunMemory
from stock_radar.agents.harness.orchestration import (
    FixtureGate,
    GraphState,
    RunExecution,
    RunResources,
    ToolStep,
    WorkflowScript,
    compile_workflow,
    run_script,
)
from stock_radar.agents.harness.state import (
    EventKind,
    Phase,
    RunState,
    StopReason,
    plan_run,
)
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    FilingArgs,
    Provenance,
    ReadRows,
    ReadTarget,
    ToolId,
)
from stock_radar.agents.tools.gateway import GatewayReceipt
from stock_radar.ingestion.persistence.financial_readback import FilingRow


CIK = "0000000042"
SECURITY = "fixture-security"
HASH = "a" * 64
CUTOFF = datetime(2026, 1, 5, 20, tzinfo=timezone.utc)
TARGET = TargetVerification(
    SECURITY, CIK, IdentityStatus.VERIFIED, CUTOFF.date(), HASH
)
TOOL = ToolId.SEC_FILINGS
STEP = ToolStep(Role.FUNDAMENTAL, TOOL, FilingArgs(revision_id="rev-1"))


@dataclass
class Clock:
    now: int = 0
    cancelled: bool = False

    def read(self) -> int:
        return self.now

    def is_cancelled(self) -> bool:
        return self.cancelled


def manifest(
    *,
    steps: int = 4,
    calls: int = 4,
    retries: int = 1,
    run_id: str = "run",
    tools: tuple[str, ...] = (TOOL.value,),
) -> RunManifest:
    request = ResearchRunRequest(
        run_id, SECURITY, CUTOFF, Experiment.E4, "data", "strategy"
    )
    policy = _policy(steps, calls, retries, tools)
    return RunManifest(
        request,
        HASH,
        HASH,
        policy,
        "schema",
        "code",
        "calc",
        "scripted",
        "none",
    )


def _policy(
    steps: int, calls: int, retries: int, tools: tuple[str, ...]
) -> RunPolicy:
    return RunPolicy(
        "policy",
        "v1",
        steps,
        calls,
        10,
        100,
        10,
        retries,
        0,
        (Role.FUNDAMENTAL, Role.TECHNICAL),
        tools,
    )


def script(
    *steps: ToolStep,
    target: TargetVerification = TARGET,
    gate: FixtureGate = FixtureGate.PASS,
) -> WorkflowScript:
    return WorkflowScript(target, steps or (STEP,), gate)


def _filing() -> FilingRow:
    return FilingRow(
        CIK,
        "0000000042-26-000001",
        "10-Q",
        CUTOFF.date(),
        date(2025, 12, 31),
        "form.htm",
        None,
        "rev-1",
        "key",
        "raw",
        "pit_eligible",
        CUTOFF,
        "obs",
        "revision",
    )


def _evidence() -> ReadRows:
    ref = Provenance(
        "sec_edgar",
        "obs",
        "rev-1",
        "raw",
        HASH,
        "source-run",
        "request",
        1,
        "0",
        "key",
        "revision",
        "pit_eligible",
        CUTOFF,
    )
    return ReadRows((_filing(),), (ref,))


CALL_LOG = list[tuple[object, ...]]


def _offline_socket(*args: object, **kwargs: object) -> None:
    raise AssertionError("orchestration attempted a network connection")


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> tuple[Clock, CALL_LOG]:
    clock, calls = Clock(), []
    target = ReadTarget(CIK, SECURITY, "SYN", "XNAS", CUTOFF.date(), "binding")
    monkeypatch.setattr(gateway, "verified_target", lambda *args: target)
    monkeypatch.setattr(gateway, "_read_tool", _reader(calls))
    monkeypatch.setattr(socket.socket, "connect", _offline_socket)
    return clock, calls


def _reader(calls: CALL_LOG) -> Callable[..., ReadRows]:
    def read(*args: object) -> ReadRows:
        calls.append(args)
        return _evidence()

    return read


def kinds(execution: RunExecution) -> tuple[EventKind, ...]:
    return tuple(event.kind for event in execution.result.trace)


def test_compiled_graph_starts_planned_and_finishes(
    setup: tuple[Clock, CALL_LOG]
) -> None:
    clock, calls = setup
    spec = manifest()
    planned = plan_run(spec.request, spec.policy, spec, clock=clock.read)
    assert planned.phase is Phase.PLANNED
    graph = compile_workflow()
    assert isinstance(graph, CompiledStateGraph)
    resources, outcome = _invoke_planned(graph, planned, clock)
    assert outcome.result.status is Phase.PASS
    assert outcome.result.trace[0].kind is EventKind.PREFLIGHT
    assert (
        len(calls) == 1
        and outcome.steps == outcome.attempts == outcome.tool_calls == 1
    )
    assert len(outcome.result.references) == len(outcome.context_ids) == 1
    assert outcome.artifact is not None
    with pytest.raises(MemoryError, match=MemoryCode.MEMORY_CLOSED):
        assert resources.memory is not None
        resources.memory.freeze(planned)


def _invoke_planned(
    graph: CompiledStateGraph[
        GraphState, RunResources, GraphState, GraphState
    ],
    planned: RunState,
    clock: Clock,
) -> tuple[RunResources, RunExecution]:
    resources = RunResources(script(), clock.read, clock.is_cancelled)
    state: GraphState = {
        "run": planned,
        "index": 0,
        "context_ids": (),
        "citations": (),
    }
    outcome = graph.invoke(state, context=resources)["execution"]
    return resources, outcome


def test_success_trace_replays_byte_identically(
    setup: tuple[Clock, CALL_LOG]
) -> None:
    clock, calls = setup
    left = run_script(manifest(), script(), clock=clock.read)
    clock.now = 1_000
    right = run_script(manifest(), script(), clock=clock.read)
    assert left.result.status is right.result.status is Phase.PASS
    assert kinds(left) == (
        EventKind.PREFLIGHT,
        EventKind.START,
        EventKind.COMPLETE,
        EventKind.REGISTER_EVIDENCE,
        EventKind.GATE_PASS,
    )
    assert left.artifact is not None and right.artifact is not None
    assert left.artifact.to_json() == right.artifact.to_json()
    assert left.digest == right.digest and len(calls) == 2
    assert [event.sequence for event in left.result.trace] == list(range(1, 6))
    with pytest.raises(FrozenInstanceError):
        setattr(left.result, "status", Phase.RUNNING)


@pytest.mark.parametrize(
    "status", [IdentityStatus.UNRESOLVED, IdentityStatus.CONFLICT]
)
def test_preflight_failure_never_dispatches(
    setup: tuple[Clock, CALL_LOG], status: IdentityStatus
) -> None:
    clock, calls = setup
    invalid = replace(TARGET, identity_status=status)
    outcome = run_script(manifest(), script(target=invalid), clock=clock.read)
    assert outcome.result.status is Phase.ABSTAIN and not calls
    assert outcome.attempts == 0 and outcome.artifact is None
    assert outcome.result.stop_reason in (
        StopReason.IDENTITY_UNRESOLVED,
        StopReason.IDENTITY_CONFLICT,
    )
    assert len(outcome.digest) == 64


@pytest.mark.parametrize("functional_policy", [False, True])
def test_permissions_fail_closed(
    setup: tuple[Clock, CALL_LOG], functional_policy: bool
) -> None:
    clock, calls = setup
    spec = manifest(tools=(TOOL.value,) if functional_policy else ())
    step = replace(STEP, role=Role.TECHNICAL)
    output = run_script(spec, script(step), clock=clock.read)
    assert output.result.status is Phase.ABSTAIN and not calls
    assert output.result.stop_reason is StopReason.PERMISSION_DENIED
    assert output.tool_error is ErrorCode.PERMISSION_DENIED
    assert output.tool_calls == int(functional_policy)


def _pit_denial(*args: object) -> ReadRows:
    from stock_radar.agents.tools.contracts import RejectedRead

    raise RejectedRead(ErrorCode.PIT_INELIGIBLE)


def test_pit_ineligible_result_is_never_cached(
    setup: tuple[Clock, CALL_LOG],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, _ = setup
    monkeypatch.setattr(gateway, "_read_tool", _pit_denial)
    output = run_script(manifest(), script(), clock=clock.read)
    assert output.result.status is Phase.ABSTAIN
    assert output.tool_error is ErrorCode.PIT_INELIGIBLE
    assert output.result.stop_reason is StopReason.EVIDENCE_UNAVAILABLE
    assert output.result.references == output.context_ids == ()
    assert output.artifact is not None and output.artifact.sources == ()
    assert kinds(output) == (
        EventKind.PREFLIGHT,
        EventKind.START,
        EventKind.STOP,
    )


def _busy(calls: CALL_LOG, failures: int) -> Callable[..., ReadRows]:
    def read(*args: object) -> ReadRows:
        calls.append(args)
        if len(calls) <= failures:
            error = sqlite3.OperationalError("busy")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        return _evidence()

    return read


@pytest.mark.parametrize(
    ("failures", "status"), [(1, Phase.PASS), (2, Phase.ABSTAIN)]
)
def test_retry_scope_and_attempt_accounting(
    setup: tuple[Clock, CALL_LOG],
    monkeypatch: pytest.MonkeyPatch,
    failures: int,
    status: Phase,
) -> None:
    clock, calls = setup
    monkeypatch.setattr(gateway, "_read_tool", _busy(calls, failures))
    output = run_script(manifest(), script(), clock=clock.read)
    assert output.result.status is status
    assert output.attempts == output.tool_calls == 2 and output.steps == 1
    assert len(calls) == 2 and calls[0] == calls[1]
    start, failure, retry = output.result.trace[1:4]
    assert start.operation_id == failure.operation_id == retry.operation_id
    assert retry.responds_to == start.event_id
    assert (
        failure.kind is EventKind.TRANSIENT_FAILURE
        and retry.kind is EventKind.RETRY
    )
    assert calls[0][2:] == (STEP.arguments, CUTOFF)
    if status is Phase.ABSTAIN:
        assert output.result.stop_reason is StopReason.RETRY_EXHAUSTED


@pytest.mark.parametrize(("steps", "calls"), [(1, 3), (3, 1)])
def test_step_and_tool_budgets_guard_second_dispatch(
    setup: tuple[Clock, CALL_LOG],
    steps: int,
    calls: int,
) -> None:
    clock, observed = setup
    output = run_script(
        manifest(steps=steps, calls=calls),
        script(STEP, STEP),
        clock=clock.read,
    )
    assert output.result.status is Phase.ABSTAIN
    assert output.result.stop_reason is StopReason.BUDGET_EXHAUSTED
    assert len(observed) == output.attempts == output.tool_calls == 1
    assert len(output.result.references) == 1


def test_transient_failure_with_no_tool_budget_remains_abstained(
    setup: tuple[Clock, CALL_LOG],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, calls = setup
    monkeypatch.setattr(gateway, "_read_tool", _busy(calls, 1))
    output = run_script(manifest(calls=1), script(), clock=clock.read)
    assert output.result.stop_reason is StopReason.BUDGET_EXHAUSTED
    assert kinds(output)[-2:] == (EventKind.TRANSIENT_FAILURE, EventKind.STOP)
    assert len(calls) == 1


def test_cache_hit_consumes_new_reservation_without_second_read(
    setup: tuple[Clock, CALL_LOG]
) -> None:
    clock, calls = setup
    output = run_script(manifest(), script(STEP, STEP), clock=clock.read)
    assert output.result.status is Phase.PASS
    assert (
        len(calls) == 1
        and output.attempts == output.steps == output.tool_calls == 2
    )
    assert len(output.result.references) == 1 and len(output.context_ids) == 2
    assert kinds(output).count(EventKind.REGISTER_EVIDENCE) == 1
    assert output.artifact is not None and len(output.artifact.cache_hits) == 1


def _delayed(clock: Clock, *, cancel: bool) -> Callable[..., ReadRows]:
    def read(*args: object) -> ReadRows:
        if cancel:
            clock.cancelled = True
        else:
            clock.now = 10_000_000
        return _evidence()

    return read


@pytest.mark.parametrize("cancel", [False, True])
def test_cancel_or_exact_call_deadline_discards_late_result(
    setup: tuple[Clock, CALL_LOG],
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    clock, _ = setup
    monkeypatch.setattr(gateway, "_read_tool", _delayed(clock, cancel=cancel))
    output = run_script(
        manifest(), script(), clock=clock.read, cancelled=clock.is_cancelled
    )
    assert output.result.status is Phase.ABSTAIN
    expected = StopReason.CANCELLED if cancel else StopReason.TIMEOUT
    assert output.result.stop_reason is expected
    assert output.result.references == output.context_ids == ()
    assert EventKind.COMPLETE not in kinds(output)
    assert output.artifact is not None and not output.artifact.sources


def test_cancellation_before_preflight_does_not_initialize_gateway(
    setup: tuple[Clock, CALL_LOG]
) -> None:
    clock, calls = setup
    clock.cancelled = True
    output = run_script(
        manifest(), script(), clock=clock.read, cancelled=clock.is_cancelled
    )
    assert output.result.stop_reason is StopReason.CANCELLED and not calls
    assert kinds(output) == (EventKind.STOP,)


def test_veto_retains_admitted_evidence(setup: tuple[Clock, CALL_LOG]) -> None:
    clock, _ = setup
    output = run_script(
        manifest(), script(gate=FixtureGate.VETO), clock=clock.read
    )
    assert output.result.status is Phase.ABSTAIN
    assert output.result.stop_reason is StopReason.GATE_VETO
    assert output.result.proposal is None
    assert len(output.result.references) == 1


def test_stale_gateway_receipt_cannot_complete_new_operation(
    setup: tuple[Clock, CALL_LOG],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, _ = setup
    method = gateway.ToolGateway.invoke_attested
    history: list[GatewayReceipt] = []

    def replay(
        self: gateway.ToolGateway, *args: object, **kwargs: object
    ) -> object:
        if history:
            return history[0]
        reply = method(self, *args, **kwargs)
        assert isinstance(reply, GatewayReceipt)
        history.append(reply)
        return reply

    monkeypatch.setattr(gateway.ToolGateway, "invoke_attested", replay)
    second = replace(STEP, arguments=FilingArgs(limit=5, revision_id="rev-1"))
    output = run_script(manifest(), script(STEP, second), clock=clock.read)
    assert output.result.stop_reason is StopReason.INVALID_EVIDENCE
    assert kinds(output).count(EventKind.COMPLETE) == 1
    assert len(output.result.references) == 1


def test_independent_runs_use_distinct_scope_and_memory(
    setup: tuple[Clock, CALL_LOG]
) -> None:
    clock, calls = setup
    one = run_script(manifest(run_id="run-one"), script(), clock=clock.read)
    two = run_script(manifest(run_id="run-two"), script(), clock=clock.read)
    assert one.result.status is two.result.status is Phase.PASS
    assert one.digest != two.digest and len(calls) == 2
    assert (
        one.result.references[0].evidence_id
        != two.result.references[0].evidence_id
    )


def test_wall_deadline_before_preflight(setup: tuple[Clock, CALL_LOG]) -> None:
    _, calls = setup
    times = iter((0, 100_000_000))

    def now() -> int:
        return next(times, 100_000_000)

    output = run_script(manifest(), script(), clock=now)
    assert output.result.stop_reason is StopReason.TIMEOUT
    assert output.attempts == 0 and not calls


def test_real_archived_filing_preserves_sqlite_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = Path(__file__).resolve().parents[2] / "data/stock_radar.sqlite"
    before = sha256(path.read_bytes()).digest()
    monkeypatch.setattr(socket.socket, "connect", _offline_socket)
    spec, archived = _archive_workflow()
    output = run_script(
        spec,
        archived,
        clock=lambda: 0,
    )
    assert output.result.stop_reason is StopReason.GATE_VETO
    assert output.artifact is not None and len(output.artifact.sources) == 1
    assert output.artifact.sources[0][1].pit_status == "pit_unknown"
    assert sha256(path.read_bytes()).digest() == before


def _archive_workflow() -> tuple[RunManifest, WorkflowScript]:
    identifier = "0000789019"
    spec = replace(
        manifest(),
        request=ArchiveWalkthroughRequest(
            "archive", identifier, "data", "strategy"
        ),
    )
    target = TargetVerification(
        None, identifier, IdentityStatus.VERIFIED, None, HASH
    )
    step = replace(
        STEP, arguments=FilingArgs(accession="0000950170-25-010491")
    )
    return spec, script(step, target=target, gate=FixtureGate.VETO)
