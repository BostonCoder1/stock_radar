"""Exercise authorized 1B calls without provider traffic."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
import sqlite3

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
    IdentityStatus,
    TargetVerification,
)
from stock_radar.agents.harness.state import (
    EventKind,
    RunState,
    StepEvent,
    advance,
    plan_run,
)
from stock_radar.agents.tools import gateway, readers, sources
from stock_radar.agents.tools.contracts import (
    TOOL_ARGS,
    ErrorCode,
    FilingArgs,
    FinancialArgs,
    IdentityArgs,
    Limitation,
    PriceArgs,
    Provenance,
    ReadTarget,
    ToolFailure,
    ToolId,
    ToolResult,
    operation_id,
)
from stock_radar.ingestion.persistence.financial_readback import (
    FinancialPeriodRow,
)


ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "data/stock_radar.sqlite"
DIGEST = "a" * 64
CIK = "0000789019"
AAPL = "stock-radar-equity-BBG001S5N8V8"
DAY = date(2026, 12, 9)
CUTOFF = datetime(2026, 12, 9, 22, tzinfo=timezone.utc)


def clock() -> int:
    return 0


@pytest.fixture(scope="module")
def copy_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    database = tmp_path_factory.mktemp("gateway") / "fixture.sqlite"
    copyfile(DB, database)
    return database


def running(
    *,
    historical: bool = False,
    cik: str | None = CIK,
    security: str | None = None,
    tool_budget: int = 2,
) -> RunState:
    request = (
        ResearchRunRequest(
            "run", security or AAPL, CUTOFF, Experiment.E4, "data", "strategy"
        )
        if historical
        else ArchiveWalkthroughRequest(
            "run", cik or CIK, "data", "strategy", security
        )
    )
    policy = _policy(tool_budget)
    planned = _planned(request, policy)
    target = TargetVerification(
        request.security_id, cik, IdentityStatus.VERIFIED, DAY, DIGEST
    )
    event = StepEvent("run", "preflight", 1, EventKind.PREFLIGHT)
    return advance(planned, event, target=target, clock=clock)


def _policy(tool_budget: int) -> RunPolicy:
    return RunPolicy(
        "policy",
        "v1",
        4,
        tool_budget,
        20,
        100,
        10,
        1,
        1,
        (Role.FUNDAMENTAL, Role.TECHNICAL, Role.CRITIC),
        tuple(tool.value for tool in ToolId),
    )


def _planned(
    request: ArchiveWalkthroughRequest | ResearchRunRequest, policy: RunPolicy
) -> RunState:
    manifest = RunManifest(
        request,
        DIGEST,
        "b" * 64,
        policy,
        "schema",
        "code",
        "calc",
        "scripted",
        "none",
    )
    return plan_run(request, policy, manifest, clock=clock)


def dispatch(
    run: RunState,
    tool: ToolId,
    args: TOOL_ARGS,
    role: Role = Role.FUNDAMENTAL,
) -> RunState:
    event = StepEvent(
        "run",
        "dispatch",
        2,
        EventKind.START,
        operation_id(tool, args, "read"),
        role,
        tool.value,
    )
    return advance(run, event, clock=clock)


def invoke(
    db: Path,
    tool: ToolId,
    args: TOOL_ARGS,
    run: RunState,
    role: Role = Role.FUNDAMENTAL,
) -> ToolResult | ToolFailure:
    active = dispatch(run, tool, args, role)
    return gateway.ToolGateway(run, db, clock=clock).invoke(
        active, "dispatch", tool.value, args
    )


def test_real_archive_fact_lineage_is_exact_deterministic_and_readonly(
    copy_db: Path,
) -> None:
    before = sha256(copy_db.read_bytes()).digest()
    run = running()
    args = FinancialArgs(concept="EarningsPerShareDiluted", limit=30)
    result = invoke(copy_db, ToolId.FINANCIAL_FACTS, args, run)
    assert isinstance(result, ToolResult), result
    assert result.count == 29
    assert result.descriptive_only and result.target.issuer_cik == CIK
    assert isinstance(result.data.rows[0], FinancialPeriodRow)
    assert isinstance(result.data.rows[0].value, Decimal)
    assert all(
        ref.provider == "sec_edgar"
        and len(ref.sha256) == 64
        and ref.known_at is None
        for ref in result.data.provenance
    )
    replay = invoke(copy_db, ToolId.FINANCIAL_FACTS, args, run)
    assert (
        isinstance(replay, ToolResult) and replay.to_json() == result.to_json()
    )
    assert sha256(copy_db.read_bytes()).digest() == before


def test_filing_filters_and_absence(copy_db: Path) -> None:
    args = FilingArgs(form="10-Q", accession="0000950170-25-010491")
    result = invoke(copy_db, ToolId.SEC_FILINGS, args, running())
    assert isinstance(result, ToolResult), result
    assert result.count == 1 and result.data.provenance[0].revision_id
    exact = replace(args, revision_id=result.data.provenance[0].revision_id)
    assert isinstance(
        invoke(copy_db, ToolId.SEC_FILINGS, exact, running()), ToolResult
    )
    assert invoke(
        copy_db, ToolId.SEC_FILINGS, replace(args, form="10-K"), running()
    ) == (ToolFailure(ErrorCode.EVIDENCE_UNAVAILABLE))


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (
            FinancialArgs(concept="MissingMetric"),
            ErrorCode.EVIDENCE_UNAVAILABLE,
        ),
        (FinancialArgs(revision_id="missing"), ErrorCode.REVISION_UNAVAILABLE),
        (FinancialArgs(limit=1), ErrorCode.RESULT_LIMIT),
    ],
)
def test_empty_or_oversized_financial_queries(
    copy_db: Path,
    args: FinancialArgs,
    code: ErrorCode,
) -> None:
    assert invoke(
        copy_db, ToolId.FINANCIAL_FACTS, args, running()
    ) == ToolFailure(code)


def test_identity_issuer_read_requires_no_invented_binding(
    copy_db: Path,
) -> None:
    result = invoke(
        copy_db, ToolId.IDENTITY_PROVENANCE, IdentityArgs(), running()
    )
    assert isinstance(result, ToolResult)
    assert result.data.rows == (ReadTarget(CIK, None),)
    assert Limitation.PREFLIGHT_ISSUER_ONLY in result.data.limitations
    assert result.data.provenance == ()


def test_real_canonical_price_returns_unadjusted_and_missing_sessions() -> (
    None
):
    run = running(cik="0000320193", security=AAPL)
    args = PriceArgs(DAY - timedelta(days=2), DAY)
    result = invoke(DB, ToolId.CANONICAL_PRICES, args, run, Role.TECHNICAL)
    assert isinstance(result, ToolResult), result
    assert result.count == 1
    assert len(result.data.expected_sessions) == 3
    assert Limitation.MISSING_SESSIONS in result.data.limitations
    assert result.target.ticker == "AAPL"
    assert '"adjustment":"unadjusted"' in result.to_json()
    assert str(DB) not in result.to_json()


def test_target_cik_mismatch_is_not_replaced() -> None:
    result = invoke(
        DB, ToolId.IDENTITY_PROVENANCE, IdentityArgs(), running(security=AAPL)
    )
    assert result == ToolFailure(ErrorCode.TARGET_MISMATCH)


def forbidden_read(*args: object) -> ReadTarget:
    raise AssertionError("unauthorized access reached the reader")


def test_denials_happen_before_data_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "verified_target", forbidden_read)
    run = running()
    args = FinancialArgs()
    active = dispatch(run, ToolId.FINANCIAL_FACTS, args, Role.TECHNICAL)
    tool = gateway.ToolGateway(run, clock=clock)
    assert tool.invoke(active, "dispatch", "arbitrary_sql", args) == (
        ToolFailure(ErrorCode.INVALID_REQUEST)
    )
    assert tool.invoke(active, "dispatch", ToolId.FINANCIAL_FACTS, args) == (
        ToolFailure(ErrorCode.PERMISSION_DENIED)
    )
    assert tool.invoke(run, "dispatch", ToolId.FINANCIAL_FACTS, args) == (
        ToolFailure(ErrorCode.PERMISSION_DENIED)
    )


def test_bound_scope_rejects_changed_args_dispatch_and_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "verified_target", forbidden_read)
    run, args = running(), FinancialArgs()
    active = dispatch(run, ToolId.FINANCIAL_FACTS, args)
    tool = gateway.ToolGateway(run, clock=clock)
    assert tool.invoke(active, "wrong", ToolId.FINANCIAL_FACTS, args) == (
        ToolFailure(ErrorCode.PERMISSION_DENIED)
    )
    assert tool.invoke(
        active, "dispatch", ToolId.FINANCIAL_FACTS, replace(args, limit=5)
    ) == (ToolFailure(ErrorCode.INVALID_REQUEST))
    assert tool.invoke(
        active, "dispatch", ToolId.FINANCIAL_FACTS, FilingArgs()
    ) == (ToolFailure(ErrorCode.INVALID_REQUEST))
    other = gateway.ToolGateway(running(cik="0000320193"), clock=clock)
    assert other.invoke(active, "dispatch", ToolId.FINANCIAL_FACTS, args) == (
        ToolFailure(ErrorCode.TARGET_MISMATCH)
    )


def test_single_dispatch_cannot_be_reused(copy_db: Path) -> None:
    run, args = running(), IdentityArgs()
    active = dispatch(run, ToolId.IDENTITY_PROVENANCE, args)
    tool = gateway.ToolGateway(run, copy_db, clock=clock)
    assert isinstance(
        tool.invoke(active, "dispatch", ToolId.IDENTITY_PROVENANCE, args),
        ToolResult,
    )
    assert tool.invoke(
        active, "dispatch", ToolId.IDENTITY_PROVENANCE, args
    ) == (ToolFailure(ErrorCode.PERMISSION_DENIED))


@pytest.mark.parametrize("limit", [True, 0, 101])
def test_unbounded_inputs_rejected(limit: int) -> None:
    with pytest.raises(ContractError):
        FinancialArgs(limit=limit)


def test_unsafe_filters_and_window_rejected() -> None:
    with pytest.raises(ContractError):
        FinancialArgs(revision_id="latest / raw")
    with pytest.raises(ContractError):
        FilingArgs(accession="https://example.com")
    with pytest.raises(ContractError):
        PriceArgs(DAY, DAY - timedelta(days=1))
    with pytest.raises(ContractError):
        PriceArgs(DAY, DAY, adjustment="adjusted")


def test_production_strict_prices_fail_closed() -> None:
    run = running(historical=True, cik="0000320193", security=AAPL)
    args = PriceArgs(DAY, DAY)
    assert invoke(DB, ToolId.CANONICAL_PRICES, args, run, Role.TECHNICAL) == (
        ToolFailure(ErrorCode.PIT_INELIGIBLE)
    )


def test_future_price_scope_denied_before_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "verified_target", forbidden_read)
    run = running(historical=True)
    args = PriceArgs(DAY, DAY + timedelta(days=1))
    assert invoke(DB, ToolId.CANONICAL_PRICES, args, run, Role.TECHNICAL) == (
        ToolFailure(ErrorCode.PIT_INELIGIBLE)
    )


def _pit_row(status: str, available: datetime | None) -> FinancialPeriodRow:
    return replace(
        _synthetic_fact(), pit_status=status, available_at=available
    )


def _synthetic_fact() -> FinancialPeriodRow:
    baseline = readers.read_financial_periods(DB, CIK, concept="Assets")[0]
    return replace(
        baseline,
        value=Decimal("1.1234567890123456789"),
        filing_date=DAY,
        period_end=DAY,
        observation_id="obs",
        revision_id="rev",
        raw_payload_id="raw",
        source_record_key="key",
        source_revision_fingerprint="fingerprint",
    )


def _verified_projection(
    db: Path, rows: tuple[FinancialPeriodRow, ...]
) -> tuple[Provenance, ...]:
    row = rows[0]
    return (
        Provenance(
            "sec_edgar",
            "obs",
            "rev",
            "raw",
            DIGEST,
            "run",
            "request",
            1,
            "0",
            "key",
            "fingerprint",
            row.pit_status,
            row.available_at,
        ),
    )


@pytest.mark.parametrize(
    ("status", "availability", "eligible"),
    [
        ("pit_unknown", None, False),
        ("pit_eligible", None, False),
        ("pit_eligible", CUTOFF + timedelta(seconds=1), False),
        ("pit_eligible", CUTOFF, True),
    ],
)
def test_historical_pit_checks_typed_results(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    availability: datetime | None,
    eligible: bool,
) -> None:
    row = _pit_row(status, availability)
    monkeypatch.setattr(
        readers, "read_financial_periods", lambda *args, **kwargs: (row,)
    )
    monkeypatch.setattr(readers, "verify_sec_rows", _verified_projection)
    monkeypatch.setattr(
        gateway, "verified_target", lambda *args: ReadTarget(CIK, AAPL)
    )
    result = invoke(
        DB, ToolId.FINANCIAL_FACTS, FinancialArgs(), running(historical=True)
    )
    if eligible:
        assert isinstance(result, ToolResult) and not result.descriptive_only
        assert result.data.provenance[0].known_at == CUTOFF
        assert "1.1234567890123456789" in result.to_json()
    else:
        assert result == ToolFailure(ErrorCode.PIT_INELIGIBLE)


def test_bad_reader_shape_and_reference_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args, run = FinancialArgs(), running()
    row = _pit_row("pit_unknown", None)
    monkeypatch.setattr(
        readers, "read_financial_periods", lambda *args, **kwargs: ("bad",)
    )
    assert invoke(DB, ToolId.FINANCIAL_FACTS, args, run) == ToolFailure(
        ErrorCode.MALFORMED_RESULT
    )
    monkeypatch.setattr(
        readers, "read_financial_periods", lambda *args, **kwargs: (row,)
    )
    monkeypatch.setattr(readers, "verify_sec_rows", lambda *args: ())
    assert invoke(DB, ToolId.FINANCIAL_FACTS, args, run) == ToolFailure(
        ErrorCode.CORRUPT_PROVENANCE
    )


def test_readonly_boundary_cannot_update_or_create(copy_db: Path) -> None:
    digest = sha256(copy_db.read_bytes()).digest()
    with sources.readonly(copy_db) as conn:
        for sql in (
            "CREATE TABLE forbidden(i)",
            "UPDATE stock_prices SET volume = 0",
        ):
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute(sql)
    assert sha256(copy_db.read_bytes()).digest() == digest


def _busy(*args: object) -> ReadTarget:
    error = sqlite3.OperationalError("busy")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    raise error


def retry_state(active: RunState, tool: ToolId, args: TOOL_ARGS) -> RunState:
    op = operation_id(tool, args, "read")
    failed = _attempt_event(
        tool, op, "failure", 3, EventKind.TRANSIENT_FAILURE
    )
    pending = advance(active, failed, clock=clock)
    retry = _attempt_event(tool, op, "retry", 4, EventKind.RETRY)
    return advance(pending, retry, clock=clock)


def _attempt_event(
    tool: ToolId, op: str, event_id: str, seq: int, kind: EventKind
) -> StepEvent:
    return StepEvent(
        "run",
        event_id,
        seq,
        kind,
        op,
        Role.FUNDAMENTAL,
        tool.value,
        responds_to="dispatch",
    )


def test_only_transient_failure_can_retry_with_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "verified_target", _busy)
    run, args, tool_id = running(), IdentityArgs(), ToolId.IDENTITY_PROVENANCE
    active = dispatch(run, tool_id, args)
    tool = gateway.ToolGateway(run, clock=clock)
    assert tool.invoke(active, "dispatch", tool_id, args) == ToolFailure(
        ErrorCode.TRANSIENT_READ, True
    )
    retry = retry_state(active, tool_id, args)
    assert tool.invoke(retry, "retry", tool_id, args) == ToolFailure(
        ErrorCode.TRANSIENT_READ
    )
    assert retry.tool_calls == 2


def test_exact_timeout_and_late_result_discard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, args, tool_id = running(), IdentityArgs(), ToolId.IDENTITY_PROVENANCE
    active = dispatch(run, tool_id, args)
    monkeypatch.setattr(gateway, "verified_target", forbidden_read)
    timed = gateway.ToolGateway(run, clock=lambda: 10_000_000)
    assert timed.invoke(active, "dispatch", tool_id, args) == ToolFailure(
        ErrorCode.TIMEOUT
    )
    times = iter((0, 10_000_000))
    monkeypatch.setattr(
        gateway, "verified_target", lambda *args: ReadTarget(CIK, None)
    )
    timed = gateway.ToolGateway(run, clock=lambda: next(times))
    assert timed.invoke(active, "dispatch", tool_id, args) == ToolFailure(
        ErrorCode.TIMEOUT
    )


def test_cannot_retry_a_nontransient_result(copy_db: Path) -> None:
    run = running()
    tool_id, args = ToolId.FINANCIAL_FACTS, FinancialArgs(
        concept="MissingMetric"
    )
    active = dispatch(run, tool_id, args)
    tool = gateway.ToolGateway(run, copy_db, clock=clock)
    assert tool.invoke(active, "dispatch", tool_id, args) == ToolFailure(
        ErrorCode.EVIDENCE_UNAVAILABLE
    )
    retry = retry_state(active, tool_id, args)
    assert tool.invoke(retry, "retry", tool_id, args) == ToolFailure(
        ErrorCode.PERMISSION_DENIED
    )


def test_busy_without_reserved_retry_budget_is_not_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway, "verified_target", _busy)
    result = invoke(
        DB, ToolId.IDENTITY_PROVENANCE, IdentityArgs(), running(tool_budget=1)
    )
    assert result == ToolFailure(ErrorCode.TRANSIENT_READ)


def test_conflicting_binding_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from stock_radar.ingestion.contracts.security_master import (
        IdentityStatus as BindingStatus,
        SymbolResolution,
    )

    monkeypatch.setattr(
        sources,
        "resolve_provider_symbol",
        lambda *args: SymbolResolution(BindingStatus.CONFLICTING_EVIDENCE),
    )
    result = invoke(
        DB,
        ToolId.IDENTITY_PROVENANCE,
        IdentityArgs(),
        running(cik="0000320193", security=AAPL),
    )
    assert result == ToolFailure(ErrorCode.IDENTITY_CONFLICT)
