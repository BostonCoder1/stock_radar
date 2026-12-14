"""Offline Component 1C acceptance with real harness and gateway receipts."""

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
import json
from typing import Callable

import pytest

from stock_radar.agents.harness.bundles import (
    MemoryCode,
    MemoryError,
    MemoryLimits,
)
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
    IdentityStatus,
    TargetVerification,
)
from stock_radar.agents.harness.memory import WithinRunMemory
from stock_radar.agents.harness.state import (
    EventKind,
    RunState,
    StepEvent,
    StopReason,
    advance,
    plan_run,
)
from stock_radar.agents.tools import gateway as gateway_module
from stock_radar.agents.tools.contracts import (
    FilingArgs,
    Limitation,
    Provenance,
    ReadRows,
    ReadTarget,
    ToolId,
    operation_id,
)
from stock_radar.agents.tools.gateway import GatewayReceipt, ToolGateway
from stock_radar.ingestion.persistence.financial_readback import FilingRow


CUTOFF = datetime(2026, 1, 5, 22, tzinfo=timezone.utc)
CIK = "0000000042"
SECURITY = "synthetic-security"
DIGEST = "a" * 64
TOOL = ToolId.SEC_FILINGS
ARGS = FilingArgs()


def clock() -> int:
    return 0


def scope(
    *,
    run_id: str = "run",
    cik: str = CIK,
    digest: str = DIGEST,
    archive: bool = False,
) -> RunState:
    request = _request(run_id, cik, archive)
    manifest = _manifest(request, digest)
    planned = plan_run(request, manifest.policy, manifest, clock=clock)
    target = TargetVerification(
        SECURITY, cik, IdentityStatus.VERIFIED, CUTOFF.date(), digest
    )
    return advance(
        planned,
        event(planned, EventKind.PREFLIGHT),
        target=target,
        clock=clock,
    )


def _request(
    run_id: str, cik: str, archive: bool
) -> ArchiveWalkthroughRequest | ResearchRunRequest:
    return (
        ArchiveWalkthroughRequest(run_id, cik, "data", "strategy", SECURITY)
        if archive
        else ResearchRunRequest(
            run_id, SECURITY, CUTOFF, Experiment.E4, "data", "strategy"
        )
    )


def _manifest(
    request: ArchiveWalkthroughRequest | ResearchRunRequest, digest: str
) -> RunManifest:
    return RunManifest(
        request,
        digest,
        DIGEST,
        _policy(),
        "s",
        "c",
        "calc",
        "scripted",
        "private-prompt",
    )


def _policy() -> RunPolicy:
    return RunPolicy(
        "policy",
        "v1",
        12,
        12,
        60,
        100,
        20,
        1,
        0,
        (Role.FUNDAMENTAL, Role.RISK),
        (TOOL.value,),
    )


def event(
    state: RunState, kind: EventKind, *, reason: StopReason | None = None
) -> StepEvent:
    seq = state.next_sequence
    return StepEvent(
        state.request.run_id, f"private-event.{seq}", seq, kind, reason=reason
    )


def dispatch(
    state: RunState, args: FilingArgs = ARGS, role: Role = Role.FUNDAMENTAL
) -> RunState:
    op = operation_id(TOOL, args, f"private-operation.{state.next_sequence}")
    step = StepEvent(
        state.request.run_id,
        f"private-event.{state.next_sequence}",
        state.next_sequence,
        EventKind.START,
        op,
        role,
        TOOL.value,
    )
    return advance(state, step, clock=clock)


def complete(state: RunState, read: GatewayReceipt) -> RunState:
    start = read.dispatch
    step = StepEvent(
        state.request.run_id,
        f"private-event.{state.next_sequence}",
        state.next_sequence,
        EventKind.COMPLETE,
        start.operation_id,
        start.role,
        start.tool_id,
        responds_to=start.event_id,
    )
    return advance(state, step, clock=clock)


def _row() -> FilingRow:
    return FilingRow(
        CIK,
        "0000000042-26-000001",
        "10-Q",
        CUTOFF.date(),
        date(2025, 12, 31),
        "private-path.htm",
        "https://secret.example/private-token",
        "rev-1",
        "logical-filing",
        "raw-1",
        "pit_eligible",
        CUTOFF,
        "obs-1",
        "fp-1",
        company_name="/private/archive/token",
    )


def sample(
    *,
    revision: str = "rev-1",
    observation: str = "obs-1",
    known: datetime | None = CUTOFF,
    status: str = "pit_eligible",
) -> ReadRows:
    row = replace(
        _row(),
        revision_id=revision,
        observation_id=observation,
        available_at=known,
        pit_status=status,
    )
    provenance = _provenance(revision, observation, known, status)
    return ReadRows((row,), (provenance,))


def _provenance(
    revision: str, observation: str, known: datetime | None, status: str
) -> Provenance:
    return Provenance(
        "sec_edgar",
        observation,
        revision,
        "raw-1",
        DIGEST,
        "source-run",
        "source-request",
        1,
        "5",
        "logical-filing",
        "fp-1",
        status,
        known,
    )


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Callable[[ReadRows], None]:
    def install(data: ReadRows) -> None:
        target = ReadTarget(
            CIK, SECURITY, "SYN", "XNAS", CUTOFF.date(), "binding"
        )
        monkeypatch.setattr(
            gateway_module, "verified_target", lambda *args: target
        )
        monkeypatch.setattr(gateway_module, "_read_tool", lambda *args: data)

    return install


def run_read(
    state: RunState,
    tool: ToolGateway,
    args: FilingArgs = ARGS,
    role: Role = Role.FUNDAMENTAL,
) -> tuple[RunState, GatewayReceipt]:
    active = dispatch(state, args, role)
    received = tool.invoke_attested(
        active, active.trace[-1].event_id, TOOL, args
    )
    assert isinstance(received, GatewayReceipt)
    return complete(active, received), received


def _memory(
    state: RunState, limits: MemoryLimits = MemoryLimits()
) -> tuple[ToolGateway, WithinRunMemory]:
    tool = ToolGateway(state, clock=clock)
    return tool, WithinRunMemory(state, tool, limits)


def test_admits_receipt_and_registers_existing_ref(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state)
    complete_state, received = run_read(state, tool)
    bundle = memory.admit(complete_state, received)
    (entry,) = memory.entries(
        complete_state, Role.FUNDAMENTAL, bundle.bundle_id
    )
    assert entry.reference.known_at == CUTOFF
    assert entry.provenance.revision_id == "rev-1"
    assert entry.provenance.sha256 == DIGEST
    register = replace(
        event(complete_state, EventKind.REGISTER_EVIDENCE),
        reference_ids=(entry.reference.evidence_id,),
    )
    registered = advance(
        complete_state, register, references=(entry.reference,), clock=clock
    )
    assert registered.references == (entry.reference,)
    assert complete_state.references == ()


@pytest.mark.parametrize(
    ("known", "status"),
    [
        (None, "pit_unknown"),
        (None, "pit_eligible"),
        (CUTOFF + timedelta(seconds=1), "pit_eligible"),
        (CUTOFF + timedelta(days=5), "pit_eligible"),
    ],
)
def test_historical_rejects_late_or_unknown_evidence(
    reader: Callable[[ReadRows], None],
    known: datetime | None,
    status: str,
) -> None:
    state = scope()
    reader(sample(known=known, status=status, revision="rev-2"))
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool)
    with pytest.raises(MemoryError, match=MemoryCode.PIT_INELIGIBLE):
        memory.admit(done, receipt)
    assert memory.freeze(done).sources == ()


def test_archive_keeps_descriptive_unknown_and_redacts_source_text(
    reader: Callable[[ReadRows], None],
) -> None:
    state = scope(archive=True)
    reader(sample(known=None, status="pit_unknown"))
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool)
    bundle = memory.admit(done, receipt)
    context = memory.context(done, Role.FUNDAMENTAL, (bundle.bundle_id,))
    assert (
        context.scope.descriptive_only
        and context.entries[0].reference.known_at is None
    )
    assert Limitation.DESCRIPTIVE_ONLY in context.limitations
    assert "private" not in repr(context)
    artifact = memory.freeze(done).to_json()
    assert "secret.example" not in artifact and "private-" not in artifact
    assert "pit_unknown" in artifact and "private-token" not in artifact


def test_duplicate_and_conflicting_evidence_are_atomic(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool)
    original = memory.admit(done, receipt)
    assert memory.admit(done, receipt) is original
    done, repeated = run_read(done, tool)
    assert memory.admit(done, repeated) is original
    reader(sample(revision="rev-2"))
    done, conflict = run_read(done, tool)
    with pytest.raises(MemoryError, match=MemoryCode.REVISION_CONFLICT):
        memory.admit(done, conflict)
    artifact = memory.freeze(done)
    assert artifact.bundles == (original,)
    assert len(artifact.sources) == 1


def test_distinct_revisions_preserved_but_not_combined(
    reader: Callable[[ReadRows], None],
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool, FilingArgs(revision_id="rev-1"))
    first = memory.admit(done, receipt)
    reader(sample(revision="rev-2", observation="obs-2"))
    done, receipt = run_read(done, tool, FilingArgs(revision_id="rev-2"))
    second = memory.admit(done, receipt)
    assert first.evidence_ids != second.evidence_ids
    with pytest.raises(MemoryError, match=MemoryCode.REVISION_CONFLICT):
        memory.context(
            done, Role.FUNDAMENTAL, (first.bundle_id, second.bundle_id)
        )
    assert len(memory.freeze(done).sources) == 2


def test_conflicting_bytes_with_same_identity_rejected(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    data = sample()
    reader(data)
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool)
    original = memory.admit(done, receipt)
    reader(
        replace(
            data, provenance=(replace(data.provenance[0], sha256="c" * 64),)
        )
    )
    done, conflict = run_read(done, tool, FilingArgs(limit=10))
    with pytest.raises(MemoryError, match=MemoryCode.EVIDENCE_CONFLICT):
        memory.admit(done, conflict)
    assert memory.freeze(done).bundles == (original,)


def test_scope_and_issuer_mismatch_before_admission(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool)
    cases = (
        (scope(run_id="other"), MemoryCode.RUN_SCOPE_MISMATCH),
        (scope(cik="0000000043"), MemoryCode.TARGET_MISMATCH),
        (scope(digest="b" * 64), MemoryCode.MANIFEST_MISMATCH),
    )
    for foreign, error in cases:
        with pytest.raises(MemoryError, match=error):
            memory.admit(foreign, receipt)
    assert memory.freeze(done).bundles == ()


def test_receipt_cannot_be_reconstructed_and_requires_origin(
    reader: Callable[[ReadRows], None],
) -> None:
    state = scope()
    reader(sample())
    tool, _ = _memory(state)
    done, receipt = run_read(state, tool)
    with pytest.raises(ContractError, match="validated invocation"):
        replace(receipt, result=replace(receipt.result, result_id="b" * 64))
    unrelated = WithinRunMemory(state, ToolGateway(state, clock=clock))
    with pytest.raises(MemoryError, match=MemoryCode.INVALID_EVIDENCE):
        unrelated.admit(done, receipt)
    assert unrelated.freeze(done).bundles == ()


def test_completion_required_and_terminal_state_cannot_admit(
    reader: Callable[[ReadRows], None],
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state)
    active = dispatch(state)
    receipt = tool.invoke_attested(
        active, active.trace[-1].event_id, TOOL, ARGS
    )
    assert isinstance(receipt, GatewayReceipt)
    with pytest.raises(MemoryError, match=MemoryCode.INVALID_EVIDENCE):
        memory.admit(active, receipt)
    done = complete(active, receipt)
    stopped = advance(
        done,
        event(done, EventKind.STOP, reason=StopReason.CANCELLED),
        clock=clock,
    )
    with pytest.raises(MemoryError, match=MemoryCode.RUN_SCOPE_MISMATCH):
        memory.admit(stopped, receipt)
    assert memory.freeze(stopped).reason is StopReason.CANCELLED


def test_role_visibility_and_entry_immutability(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool)
    bundle = memory.admit(done, receipt)
    for role in (Role.RISK, Role.TECHNICAL):
        with pytest.raises(MemoryError, match=MemoryCode.ROLE_NOT_AUTHORIZED):
            memory.context(done, role, (bundle.bundle_id,))
    (entry,) = memory.entries(done, Role.FUNDAMENTAL, bundle.bundle_id)
    with pytest.raises(FrozenInstanceError):
        setattr(entry, "provenance", None)


def test_scoped_cache_claim_blocks_second_read(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool)
    original = memory.admit(done, receipt)
    for args, role in (
        (FilingArgs(limit=7), Role.FUNDAMENTAL),
        (ARGS, Role.RISK),
    ):
        miss = dispatch(done, args, role)
        assert memory.reuse(miss, miss.trace[-1].event_id, TOOL, args) is None
    active = dispatch(done)
    key = active.trace[-1].event_id
    assert memory.reuse(active, key, TOOL, ARGS) is original
    with pytest.raises(MemoryError):
        memory.reuse(active, key, TOOL, ARGS)
    assert tool.invoke(active, key, TOOL, ARGS) != receipt.result
    (hit,) = memory.freeze(active).cache_hits
    assert hit.bundle_id == original.bundle_id and active.tool_calls == 2


def test_context_limit_and_freeze_close_are_explicit(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state, MemoryLimits(context_bytes=10))
    done, receipt = run_read(state, tool)
    bundle = memory.admit(done, receipt)
    with pytest.raises(MemoryError, match=MemoryCode.CONTEXT_LIMIT_EXCEEDED):
        memory.context(done, Role.FUNDAMENTAL, (bundle.bundle_id,))
    assert memory.freeze(done).context_ids == ()
    with pytest.raises(MemoryError, match=MemoryCode.MEMORY_CLOSED):
        memory.admit(done, receipt)
    memory.close()
    with pytest.raises(MemoryError, match=MemoryCode.MEMORY_CLOSED):
        memory.bundle(done, Role.FUNDAMENTAL, bundle.bundle_id)


def test_memory_capacity_leaves_original_intact(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state, MemoryLimits(entries=1))
    done, receipt = run_read(state, tool)
    original = memory.admit(done, receipt)
    reader(sample(revision="rev-2", observation="obs-2"))
    done, receipt = run_read(done, tool, FilingArgs(limit=7))
    with pytest.raises(MemoryError, match=MemoryCode.MEMORY_LIMIT_EXCEEDED):
        memory.admit(done, receipt)
    assert memory.freeze(done).bundles == (original,)


def _replay(reader: Callable[[ReadRows], None]) -> str:
    state = scope()
    reader(sample())
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool)
    first = memory.admit(done, receipt)
    done, receipt = run_read(done, tool, FilingArgs(limit=7))
    second = memory.admit(done, receipt)
    keys = (first.bundle_id, second.bundle_id)
    left = memory.context(done, Role.FUNDAMENTAL, keys)
    right = memory.context(done, Role.FUNDAMENTAL, tuple(reversed(keys)))
    assert left == right and len(left.entries) == 1
    return memory.freeze(done).to_json()


def test_context_and_artifact_replay_byte_identical(
    reader: Callable[[ReadRows], None]
) -> None:
    first = _replay(reader)
    assert first == _replay(reader)
    artifact = json.loads(first)
    assert artifact["schema_version"] == "1c-v1"
    assert len(artifact["context_ids"]) == 1
    assert "observation" not in artifact["sources"][0][1]


@pytest.mark.parametrize(
    ("args", "invalid_locator", "code"),
    [
        (
            FilingArgs(revision_id="unavailable"),
            False,
            MemoryCode.REVISION_CONFLICT,
        ),
        (ARGS, True, MemoryCode.INVALID_EVIDENCE),
    ],
)
def test_invalid_revision_or_private_locator_rejected(
    reader: Callable[[ReadRows], None],
    args: FilingArgs,
    invalid_locator: bool,
    code: MemoryCode,
) -> None:
    state = scope()
    data = sample()
    if invalid_locator:
        data = replace(
            data,
            provenance=(
                replace(data.provenance[0], source_locator="/private/archive"),
            ),
        )
    reader(data)
    tool, memory = _memory(state)
    done, receipt = run_read(state, tool, args)
    with pytest.raises(MemoryError, match=code):
        memory.admit(done, receipt)
    assert memory.freeze(done).bundles == ()


def test_artifact_limit_does_not_freeze_memory(
    reader: Callable[[ReadRows], None]
) -> None:
    state = scope()
    reader(sample())
    tool, memory = _memory(state, MemoryLimits(artifact_bytes=300))
    done, receipt = run_read(state, tool)
    bundle = memory.admit(done, receipt)
    with pytest.raises(MemoryError, match=MemoryCode.MEMORY_LIMIT_EXCEEDED):
        memory.freeze(done)
    assert memory.context(done, Role.FUNDAMENTAL, (bundle.bundle_id,)).entries
