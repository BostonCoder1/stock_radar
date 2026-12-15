"""Plan bounded daily price requests and replay verified captures offline."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from typing import BinaryIO

from stock_radar.ingestion.acquisition.rate_limiting import Clock
from stock_radar.ingestion.acquisition.workflow import Acquirer
from stock_radar.ingestion.adapters.massive_adapter import MassiveAdapter
from stock_radar.ingestion.contracts.acquisition_policy import (
    AcquisitionPolicy,
)
from stock_radar.ingestion.contracts.http_requests import (
    HttpRequest,
    PageRequest,
)
from stock_radar.ingestion.contracts.http_responses import HttpResponse
from stock_radar.ingestion.contracts.ingestion_requests import (
    IngestionRequest,
    ValidatedInput,
)
from stock_radar.ingestion.contracts.provider_config import ProviderConfig
from stock_radar.ingestion.contracts.provider_types import Provider, Scope
from stock_radar.ingestion.contracts.raw_capture import (
    RawCaptureError,
    RawRunStatus,
)
from stock_radar.ingestion.contracts.security_master import SecurityMaster
from stock_radar.ingestion.contracts.price_bar import PriceBar, SecurityBinding
from stock_radar.ingestion.contracts.normalization_results import (
    PriceBarIssueCode,
)
from stock_radar.ingestion.normalization.massive_price_bars import (
    normalize_massive_price_bars,
)
from stock_radar.ingestion.normalization.security_master import (
    project_security_binding,
)
from stock_radar.ingestion.persistence.sqlite_store import (
    CanonicalWriteReceipt,
    SqliteCanonicalStore,
)
from stock_radar.ingestion.quality.price_bars import (
    evaluate_verified_price_bar_quality,
)
from stock_radar.ingestion.quality.publication import (
    PublicationPitDecision,
    evaluate_publication_pit,
)
from stock_radar.ingestion.policy.input_policy import validate_input
from stock_radar.ingestion.price_session_coverage import (
    CalendarApproval,
    CaptureCoverage,
    PlanningPolicy,
    PlanStatus,
    PricePlan,
    PriceScope,
    RequestWindow,
    load_sessions,
    plan_price_sessions,
    reconcile_capture,
)
from stock_radar.ingestion.raw_capture.sqlite_store import (
    ArchivedRawRun,
    SqliteRawStore,
    read_raw_archive,
)
from stock_radar.ingestion.raw_capture.workflow import capture_raw
from stock_radar.ingestion.transport.http_transport import (
    Transport,
    TransportError,
    UrllibTransport,
)

IDENTITY_DISPOSITION = "UNVERIFIED_IDENTITY"
MAX_RATE = 5


class DailyExecutionError(RuntimeError):
    """Execution could not be safely authorized or prepared."""


@dataclass(frozen=True)
class DailyTarget:
    scope: PriceScope
    calendar: CalendarApproval
    historical: tuple[Path, ...] = ()


@dataclass(frozen=True)
class DailyInputs:
    targets: tuple[DailyTarget, ...]
    policy: PlanningPolicy
    destination: Path
    account_rate: int
    single_session: bool = False
    reuse_archives: tuple[Path, ...] = ()
    shared_selection: bool = False

    def __post_init__(self) -> None:
        symbols = {target.scope.symbol for target in self.targets}
        if not symbols or len(symbols) != len(self.targets):
            raise ValueError("a unique nonempty symbol roster is required")
        if self.policy.planning_time.utcoffset() != timedelta(0):
            raise ValueError("daily planning requires an explicit UTC time")
        if type(self.account_rate) is not int or self.account_rate <= 0:
            raise ValueError("an approved account rate is required")


@dataclass(frozen=True)
class DailyWork:
    window: RequestWindow
    calendar_version: str
    destination: Path
    provider: Provider = Provider.MASSIVE
    scope: Scope = Scope.MARKET_PRICES
    adjusted: bool = False
    reason: str = "MISSING_VERIFIED_SESSION"
    http_attempts: int = 1
    identity: str = IDENTITY_DISPOSITION


@dataclass(frozen=True)
class DailyPlan:
    inputs: DailyInputs
    coverage: tuple[PricePlan, ...]
    work: tuple[DailyWork, ...] = ()
    budget_deferred: tuple[DailyWork, ...] = ()
    blocked: tuple[str, ...] = ()
    uncertain_attempt: str | None = None


@dataclass(frozen=True)
class ExecutionApproval:
    """Explicit approval of a specific immutable plan and fresh execution ID."""

    plan: DailyPlan
    run_id: str
    acknowledge_uncertain_attempt: str | None = None


@dataclass(frozen=True)
class WorkResult:
    work: DailyWork
    status: str
    reason: str | None = None
    capture: CaptureCoverage | None = None
    http_status: int | None = None


@dataclass(frozen=True)
class DailyResult:
    results: tuple[WorkResult, ...]
    http_attempts: int


def _state_path(path: Path) -> Path:
    return path.with_name(path.name + ".execution")


def _private_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_nlink == 1
        and not info.st_mode & 0o077
    )


def _validate_destination(inputs: DailyInputs) -> None:
    path = inputs.destination
    if (
        not path.is_absolute()
        or path.resolve() != path
        or path.suffix not in (".sqlite", ".sqlite3")
    ):
        raise DailyExecutionError(
            "destination must be an absolute private SQLite path"
        )
    _validate_directory(path.parent)
    if any(
        path == old.resolve()
        for target in inputs.targets
        for old in target.historical
    ):
        raise DailyExecutionError("destination overlaps historical evidence")
    _validate_files(path)


def _validate_directory(path: Path) -> None:
    parent = path.stat()
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.getuid()
        or parent.st_mode & 0o077
        or not os.access(path, os.W_OK | os.X_OK)
    ):
        raise DailyExecutionError(
            "destination requires a writable private directory"
        )


def _validate_files(path: Path) -> None:
    for candidate in (path, _state_path(path)):
        if os.path.lexists(candidate) and not _private_file(candidate.lstat()):
            raise DailyExecutionError(
                "destination or execution state is not private"
            )
    if any(
        os.path.lexists(path.with_name(path.name + suffix))
        for suffix in ("-journal", "-wal", "-shm")
    ):
        raise DailyExecutionError("destination has unresolved SQLite sidecars")


def _destination_runs(inputs: DailyInputs) -> tuple[ArchivedRawRun, ...]:
    _validate_destination(inputs)
    path = inputs.destination
    if path.exists() and not _state_path(path).exists():
        raise DailyExecutionError(
            "existing destination was not initialized by the daily runner"
        )
    runs = read_raw_archive(path) if path.exists() else ()
    venues = {
        target.scope.symbol: target.scope.mic for target in inputs.targets
    }
    if any(
        not _belongs_to_roster(run.request, venues, inputs.shared_selection)
        for run in runs
    ):
        raise DailyExecutionError(
            "destination evidence is outside the approved roster"
        )
    return runs


def _belongs_to_roster(
    request: IngestionRequest,
    venues: dict[str, str],
    shared_selection: bool = False,
) -> bool:
    if (
        request.provider != Provider.MASSIVE
        or request.scope != Scope.MARKET_PRICES
        or len(request.symbols) != 1
    ):
        return False
    mic = venues.get(request.symbols[0])
    if mic is None and shared_selection:
        return request.request_id.startswith(
            ("daily-XNAS-", "daily-XNYS-", "daily-ARCX-")
        )
    return mic is not None and request.request_id.startswith(f"daily-{mic}-")


def _uncertain_attempt(
    path: Path, runs: tuple[ArchivedRawRun, ...]
) -> str | None:
    state = _state_path(path)
    data = state.read_bytes() if state.exists() else b""
    if not data or any(data == _intent(run.request) for run in runs):
        return None
    return sha256(data).hexdigest()


def _intent(request: IngestionRequest) -> bytes:
    return json.dumps([request.run_id, request.request_id]).encode("ascii")


def plan_daily(inputs: DailyInputs) -> DailyPlan:
    """Build a deterministic plan without opening a transport or writing files."""
    try:
        runs = _destination_runs(inputs)
        uncertain = _uncertain_attempt(inputs.destination, runs)
    except DailyExecutionError as failure:
        return DailyPlan(inputs, (), blocked=(str(failure),))
    except (RawCaptureError, OSError):
        return DailyPlan(inputs, (), blocked=("DESTINATION_UNREADABLE",))
    return _plan_targets(inputs, uncertain)


def _plan_targets(inputs: DailyInputs, uncertain: str | None) -> DailyPlan:
    targets = sorted(inputs.targets, key=lambda target: target.scope.symbol)
    covered = tuple(_plan_target(inputs, target) for target in targets)
    blocked = tuple(
        f"{target.scope.symbol}:{view.status.value}"
        for target, view in zip(targets, covered, strict=True)
        if view.status != PlanStatus.PLAN_ONLY
    )
    if blocked:
        return DailyPlan(
            inputs, covered, blocked=blocked, uncertain_attempt=uncertain
        )
    work = _ordered_work(inputs, targets, covered)
    cap = min(inputs.policy.request_budget, inputs.policy.page_budget)
    return DailyPlan(
        inputs,
        covered,
        tuple(work[:cap]),
        tuple(work[cap:]),
        uncertain_attempt=uncertain,
    )


def _ordered_work(
    inputs: DailyInputs,
    targets: list[DailyTarget],
    covered: tuple[PricePlan, ...],
) -> list[DailyWork]:
    return sorted(
        (
            _work(inputs, target, window)
            for target, view in zip(targets, covered, strict=True)
            for window in _request_windows(view, inputs.single_session)
        ),
        key=lambda item: (
            item.window.start,
            item.window.symbol,
            item.window.end,
        ),
    )


def _request_windows(
    view: PricePlan, single_session: bool
) -> tuple[RequestWindow, ...]:
    if not single_session:
        return view.windows
    return tuple(
        RequestWindow(window.symbol, window.mic, (day,))
        for window in view.windows
        for day in window.sessions
    )


def _plan_target(inputs: DailyInputs, target: DailyTarget) -> PricePlan:
    shared = inputs.destination if inputs.destination.exists() else None
    return plan_price_sessions(
        target.scope,
        target.calendar,
        inputs.policy,
        target.historical,
        shared_archive=shared,
        reuse_archives=inputs.reuse_archives,
    )


def _work(
    inputs: DailyInputs, target: DailyTarget, window: RequestWindow
) -> DailyWork:
    return DailyWork(window, target.calendar.version, inputs.destination)


@contextmanager
def _execution_lock(path: Path) -> Iterator[BinaryIO]:
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(_state_path(path), flags, 0o600), "r+b") as state:
        if not _private_file(os.fstat(state.fileno())):
            raise DailyExecutionError("execution state is not private")
        try:
            fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DailyExecutionError(
                "another daily execution holds this destination"
            ) from None
        _sync_directory(path.parent)
        yield state


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_intent(state: BinaryIO, data: bytes) -> None:
    state.seek(0)
    state.write(data)
    state.truncate()
    state.flush()
    os.fsync(state.fileno())


@dataclass
class _BoundedTransport:
    transport: Transport
    budget: int
    expected: PageRequest | None = None
    sent: int = 0

    def send(self, request: HttpRequest, timeout: float) -> HttpResponse:
        if (
            request.page != self.expected
            or request.secret_query
            or self.sent >= self.budget
        ):
            raise TransportError("request outside approved daily HTTP scope")
        self.expected = None
        self.sent += 1
        return self.transport.send(request, timeout)


def _request(
    work: DailyWork,
    approval: ExecutionApproval,
    index: int,
    config: ProviderConfig,
) -> ValidatedInput:
    window = work.window
    request = IngestionRequest(
        approval.run_id,
        f"daily-{window.mic}-{index}",
        work.provider,
        work.scope,
        window.start,
        window.end,
        approval.plan.inputs.policy.planning_time,
        symbols=(window.symbol,),
    )
    return validate_input(request, {Provider.MASSIVE: config})


def _allowed_page(request: ValidatedInput) -> PageRequest:
    scope = request.request
    symbol = scope.symbols[0]
    route = (
        f"https://api.massive.com/v2/aggs/ticker/{symbol}/range/1/day/"
        f"{scope.start_date}/{scope.end_date}?adjusted=false&sort=asc&limit=5000"
    )
    pages = MassiveAdapter().plan(request)
    if pages != (PageRequest("daily_bars", symbol, route),):
        raise DailyExecutionError(
            "daily endpoint differs from the approved endpoint"
        )
    return pages[0]


def _live_transport() -> Transport:
    return UrllibTransport(allow_live=True)


def execute_daily(
    plan: DailyPlan,
    approval: ExecutionApproval | None,
    config: ProviderConfig,
    *,
    transport_factory: Callable[[], Transport] = _live_transport,
    clock: Clock | None = None,
) -> DailyResult:
    """Execute only a freshly revalidated, explicitly approved plan."""
    approved = _validate_approval(plan, approval, config)
    requests = _approved_requests(plan, approved, config)
    if not requests:
        return DailyResult((), 0)
    try:
        with _execution_lock(plan.inputs.destination) as state:
            _recheck_locked(plan, approved.run_id)
            return _run_locked(plan, requests, state, transport_factory, clock)
    except (OSError, RawCaptureError):
        raise DailyExecutionError(
            "daily execution could not access its private evidence"
        ) from None


def _run_locked(
    plan: DailyPlan,
    requests: tuple[tuple[ValidatedInput, PageRequest], ...],
    state: BinaryIO,
    transport_factory: Callable[[], Transport],
    clock: Clock | None,
) -> DailyResult:
    store = SqliteRawStore(plan.inputs.destination)
    _sync_directory(plan.inputs.destination.parent)
    boundary = _BoundedTransport(transport_factory(), len(requests))
    acquirer = Acquirer(boundary, AcquisitionPolicy(max_pages=1), clock)
    return _execute_windows(plan, requests, state, store, boundary, acquirer)


def _validate_approval(
    plan: DailyPlan, approval: ExecutionApproval | None, config: ProviderConfig
) -> ExecutionApproval:
    if approval is None or approval.plan != plan or plan.blocked:
        raise DailyExecutionError(
            "explicit approval must match the unblocked plan"
        )
    if approval.acknowledge_uncertain_attempt != plan.uncertain_attempt:
        raise DailyExecutionError(
            "an uncertain prior HTTP attempt requires explicit acknowledgment"
        )
    if config.provider != Provider.MASSIVE or config.max_attempts != 1:
        raise DailyExecutionError(
            "daily execution requires Massive and exactly one attempt per request"
        )
    if plan_daily(plan.inputs) != plan:
        raise DailyExecutionError("daily plan changed since approval")
    return approval


def _approved_requests(
    plan: DailyPlan, approval: ExecutionApproval, config: ProviderConfig
) -> tuple[tuple[ValidatedInput, PageRequest], ...]:
    effective = replace(
        config,
        requests_per_minute=min(
            config.requests_per_minute,
            plan.inputs.account_rate,
            MAX_RATE,
        ),
    )
    requests = tuple(
        _request(work, approval, index, effective)
        for index, work in enumerate(plan.work, 1)
    )
    return tuple((request, _allowed_page(request)) for request in requests)


def _recheck_locked(plan: DailyPlan, run_id: str) -> None:
    if plan_daily(plan.inputs) != plan:
        raise DailyExecutionError("daily plan changed before execution")
    if any(
        run.request.run_id == run_id for run in _destination_runs(plan.inputs)
    ):
        raise DailyExecutionError(
            "execution ID already exists in the daily ledger"
        )
    if plan.uncertain_attempt is not None:
        pending = _state_path(plan.inputs.destination).read_bytes()
        try:
            prior = json.loads(pending)
        except (UnicodeError, ValueError):
            return
        if isinstance(prior, list) and prior and prior[0] == run_id:
            raise DailyExecutionError(
                "ambiguous request requires a fresh execution ID"
            )


def _execute_windows(
    plan: DailyPlan,
    requests: tuple[tuple[ValidatedInput, PageRequest], ...],
    state: BinaryIO,
    store: SqliteRawStore,
    boundary: _BoundedTransport,
    acquirer: Acquirer,
) -> DailyResult:
    results: list[WorkResult] = []
    for work, (request, page) in zip(plan.work, requests, strict=True):
        if boundary.sent >= boundary.budget:
            return _finish(plan, results, "HTTP_BUDGET", boundary.sent)
        boundary.expected = page
        outcome = _execute_window(plan, work, request, state, store, acquirer)
        results.append(outcome)
        if outcome.status != "RECONCILED":
            return _finish(
                plan, results, "EARLIER_WINDOW_FAILED", boundary.sent
            )
    return _finish(plan, results, "PLAN_BUDGET", boundary.sent)


def _finish(
    plan: DailyPlan, results: list[WorkResult], reason: str, attempts: int
) -> DailyResult:
    deferred = (
        WorkResult(work, "DEFERRED", reason)
        for work in plan.work[len(results) :]
    )
    over_budget = (
        WorkResult(work, "DEFERRED", "PLAN_BUDGET")
        for work in plan.budget_deferred
    )
    return DailyResult((*results, *deferred, *over_budget), attempts)


def _execute_window(
    plan: DailyPlan,
    work: DailyWork,
    request: ValidatedInput,
    state: BinaryIO,
    store: SqliteRawStore,
    acquirer: Acquirer,
) -> WorkResult:
    try:
        _write_intent(state, _intent(request.request))
        result = acquirer.acquire(request)
        capture_raw(result, store)
    except (RawCaptureError, OSError):
        return WorkResult(work, "FAILED", "CAPTURE_NOT_CONFIRMED")
    try:
        outcome = _verify_capture(plan, work, request)
        _write_intent(state, b"")
    except (RawCaptureError, OSError, ValueError, StopIteration):
        return WorkResult(work, "FAILED", "COMMITTED_EVIDENCE_UNVERIFIED")
    last = result.attempts[-1].response if result.attempts else None
    return _window_outcome(work, outcome, last)


def _window_outcome(
    work: DailyWork, outcome: CaptureCoverage, last: HttpResponse | None
) -> WorkResult:
    if outcome.receipt.status != RawRunStatus.COMPLETE:
        return WorkResult(
            work,
            "FAILED",
            outcome.receipt.error_code,
            outcome,
            last.status if last else None,
        )
    if outcome.covered != work.window.sessions or outcome.missing:
        reason = (
            "BAR_NOT_OBSERVED"
            if outcome.issue == "EMPTY_CAPTURE"
            else "SESSION_RECONCILIATION_FAILED"
        )
        return WorkResult(work, "FAILED", reason, outcome)
    return WorkResult(work, "RECONCILED", capture=outcome)


def _verify_capture(
    plan: DailyPlan, work: DailyWork, request: ValidatedInput
) -> CaptureCoverage:
    target = next(
        target
        for target in plan.inputs.targets
        if target.scope.symbol == work.window.symbol
    )
    runs = read_raw_archive(work.destination)
    run = next(run for run in runs if run.request == request.request)
    return reconcile_capture(
        work.destination, run, target.scope, load_sessions(target.calendar)
    )


def admit_daily_capture(
    target: DailyTarget,
    archive: Path,
    run_id: str,
    request_id: str,
    canonical_database: Path,
    assertions: tuple[SecurityMaster, ...],
    *,
    bounded_slice: bool = False,
) -> CanonicalWriteReceipt | None:
    """Replay one reconciled raw capture into the existing central database."""
    if not canonical_database.is_file() or canonical_database.is_symlink():
        raise DailyExecutionError("existing central SQLite database required")
    _validate_directory(canonical_database.parent)
    _validate_files(canonical_database)
    run = _selected_price_run(archive, run_id, request_id)
    coverage = _reconcile_admission_capture(
        target, archive, run, bounded_slice
    )
    with _execution_lock(canonical_database):
        return _admit_reconciled_capture(
            coverage, canonical_database, target, assertions
        )


def _reconcile_admission_capture(
    target: DailyTarget,
    archive: Path,
    run: ArchivedRawRun,
    bounded_slice: bool = False,
) -> CaptureCoverage:
    request = run.request
    scope, calendar = target.scope, target.calendar
    if (
        scope.mic != calendar.mic
        or request.start_date < calendar.start
        or request.end_date > calendar.end
        or not bounded_slice
        and not _request_within_scope(request, scope)
    ):
        raise DailyExecutionError("daily capture outside approved price scope")
    coverage = reconcile_capture(archive, run, scope, load_sessions(calendar))
    if not coverage.covered or coverage.missing:
        raise DailyExecutionError("daily capture did not reconcile")
    return _bounded_coverage(coverage, scope) if bounded_slice else coverage


def _request_within_scope(
    request: IngestionRequest, scope: PriceScope
) -> bool:
    return (
        scope.start <= request.start_date <= request.end_date <= scope.through
    )


def _bounded_coverage(
    coverage: CaptureCoverage, scope: PriceScope
) -> CaptureCoverage:
    counts = tuple(
        (day, count)
        for day, count in coverage.counts
        if scope.start <= day <= scope.through
    )
    if not counts:
        raise DailyExecutionError(
            "capture has no observations in the approved scope"
        )
    return replace(coverage, counts=counts)


def _selected_price_run(
    archive: Path, run_id: str, request_id: str
) -> ArchivedRawRun:
    for run in read_raw_archive(archive):
        if (run.request.run_id, run.request.request_id) == (
            run_id,
            request_id,
        ):
            if (
                run.batch is not None
                and run.request.scope is Scope.MARKET_PRICES
            ):
                return run
            break
    raise DailyExecutionError("complete price capture required")


def _admit_reconciled_capture(
    coverage: CaptureCoverage,
    database: Path,
    target: DailyTarget,
    assertions: tuple[SecurityMaster, ...],
) -> CanonicalWriteReceipt | None:
    bindings = _daily_bindings(coverage, target, assertions)
    raw = SqliteRawStore(database)
    run_id, request_id = coverage.receipt.run_id, coverage.receipt.request_id
    raw.import_verified_run(coverage.archive, run_id, request_id)
    SqliteCanonicalStore(database).store_unresolved_price_capture(
        run_id, request_id
    )
    normalized = normalize_massive_price_bars(
        raw, run_id, request_id, bindings
    )
    if any(
        issue.code is not PriceBarIssueCode.MISSING_SECURITY_BINDING
        for issue in normalized.issues
    ):
        raise DailyExecutionError(
            "daily capture failed canonical normalization"
        )
    bars = tuple(
        bar for bar in normalized.bars if bar.trading_date in coverage.covered
    )
    return _commit_daily_decisions(
        database, _daily_quality_decisions(bars, raw, assertions)
    )


def _daily_quality_decisions(
    bars: tuple[PriceBar, ...],
    raw: SqliteRawStore,
    assertions: tuple[SecurityMaster, ...],
) -> tuple[PublicationPitDecision, ...]:
    return tuple(
        evaluate_publication_pit(
            evaluate_verified_price_bar_quality(bar, raw, assertions)
        )
        for bar in bars
    )


def _daily_bindings(
    coverage: CaptureCoverage,
    target: DailyTarget,
    assertions: tuple[SecurityMaster, ...],
) -> tuple[SecurityBinding, ...]:
    return tuple(
        dict.fromkeys(
            projection.binding
            for day in coverage.covered
            if (
                projection := project_security_binding(
                    assertions, target.scope.symbol, day
                )
            ).binding
            is not None
        )
    )


def _commit_daily_decisions(
    database: Path, decisions: tuple[PublicationPitDecision, ...]
) -> CanonicalWriteReceipt | None:
    if not decisions:
        return None
    evidence = tuple(
        (
            item.revision.lineage,
            item.revision.source_revision_fingerprint,
            item.quality.evidence_references,
        )
        for item in decisions
    )
    write_id = "daily-price-" + sha256(repr(evidence).encode()).hexdigest()
    store = SqliteCanonicalStore(database)
    receipt = store.commit(write_id, decisions)
    _verify_daily_readback(store, receipt, decisions)
    return receipt


def _verify_daily_readback(
    store: SqliteCanonicalStore,
    receipt: CanonicalWriteReceipt,
    decisions: tuple[PublicationPitDecision, ...],
) -> None:
    expected = {
        item.revision
        for item in decisions
        if item.classification.value == "pit_unknown"
    }
    actual = {
        store.read_assessment(key).revision for key in receipt.assessment_ids
    }
    if actual != expected:
        raise DailyExecutionError("canonical price readback differs")


class RevisionKind(str, Enum):
    IDENTICAL_BYTES = "IDENTICAL_BYTES"
    ENVELOPE_ONLY = "ENVELOPE_ONLY"
    TIMESTAMP_CHANGED = "TIMESTAMP_CHANGED"
    OHLCV_CHANGED = "OHLCV_CHANGED"
    TIMESTAMP_AND_OHLCV_CHANGED = "TIMESTAMP_AND_OHLCV_CHANGED"
    PRIOR_VALUE_REAPPEARED = "PRIOR_VALUE_REAPPEARED"
    FAILED_CAPTURE = "FAILED_CAPTURE"
    INCOMPLETE_CAPTURE = "INCOMPLETE_CAPTURE"
    SESSION_UNAVAILABLE = "SESSION_UNAVAILABLE"


@dataclass(frozen=True)
class _SourceBar:
    timestamp: int
    ohlcv: tuple[Decimal, ...]


def compare_daily_revision(
    session: date, prior: tuple[ArchivedRawRun, ...], current: ArchivedRawRun
) -> RevisionKind:
    """Compare one source bar using verified captures in chronological order."""
    if current.receipt.status == RawRunStatus.FAILED:
        return RevisionKind.FAILED_CAPTURE
    if current.receipt.status == RawRunStatus.INCOMPLETE:
        return RevisionKind.INCOMPLETE_CAPTURE
    if any(run.request.symbols != current.request.symbols for run in prior):
        raise ValueError("revision inputs must have the same source symbol")
    new = _source_bar(current, session)
    observations = tuple(
        (bar, run)
        for run in prior
        if (bar := _source_bar(run, session)) is not None
    )
    if new is None or not observations:
        return RevisionKind.SESSION_UNAVAILABLE
    return _compare_bar(new, current, observations)


def _compare_bar(
    new: _SourceBar,
    current: ArchivedRawRun,
    observations: tuple[tuple[_SourceBar, ArchivedRawRun], ...],
) -> RevisionKind:
    previous, previous_run = observations[-1]
    if new == previous:
        identical = _page_hashes(current) == _page_hashes(previous_run)
        return (
            RevisionKind.IDENTICAL_BYTES
            if identical
            else RevisionKind.ENVELOPE_ONLY
        )
    if any(new == old for old, _ in observations[:-1]):
        return RevisionKind.PRIOR_VALUE_REAPPEARED
    if new.timestamp == previous.timestamp:
        return RevisionKind.OHLCV_CHANGED
    if new.ohlcv == previous.ohlcv:
        return RevisionKind.TIMESTAMP_CHANGED
    return RevisionKind.TIMESTAMP_AND_OHLCV_CHANGED


def _page_hashes(run: ArchivedRawRun) -> tuple[str, ...]:
    if run.batch is None:
        return ()
    return tuple(payload.reference.sha256 for payload in run.batch.payloads)


def _source_bar(run: ArchivedRawRun, session: date) -> _SourceBar | None:
    if run.batch is None:
        return None
    if (
        run.request.provider != Provider.MASSIVE
        or run.request.scope != Scope.MARKET_PRICES
        or len(run.request.symbols) != 1
    ):
        raise ValueError("revision inputs require Massive daily prices")
    matches = tuple(
        bar
        for payload in run.batch.payloads
        for bar in _session_bars(
            payload.response.body, run.request.symbols[0], session
        )
    )
    if len(matches) > 1:
        raise ValueError("duplicate source bars prevent revision comparison")
    return matches[0] if matches else None


def _session_bars(
    body: bytes, symbol: str, session: date
) -> Iterator[_SourceBar]:
    envelope = json.loads(body, parse_float=Decimal)
    if (
        envelope.get("ticker") != symbol
        or envelope.get("adjusted") is not False
    ):
        raise ValueError("revision inputs require the same unadjusted symbol")
    for row in envelope.get("results", []):
        timestamp = row["t"]
        if type(timestamp) is not int:
            raise ValueError("invalid revision timestamp")
        if _source_day(timestamp) != session:
            continue
        fields = ("o", "h", "l", "c", "v")
        yield _SourceBar(
            timestamp, tuple(_exact_decimal(row[key]) for key in fields)
        )


def _source_day(timestamp: int) -> date:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (epoch + timedelta(milliseconds=timestamp)).date()


def _exact_decimal(value: object) -> Decimal:
    if type(value) is int:
        return Decimal(value)
    if isinstance(value, Decimal) and value.is_finite():
        return value
    raise ValueError("invalid exact OHLCV value")
