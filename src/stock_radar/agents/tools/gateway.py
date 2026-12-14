"""Single-run, read-only gateway for trusted Component 1A dispatches."""

from dataclasses import InitVar, asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic_ns

from stock_radar.agents.harness.contracts import (
    ContractError,
    ResearchRunRequest,
    RunManifest,
    Role,
)
from stock_radar.agents.harness.evidence import IdentityStatus
from stock_radar.agents.harness.state import (
    CLOCK,
    EventKind,
    Phase,
    RunState,
    StepEvent,
)
from stock_radar.ingestion.daily_ingestion import DATABASE
from stock_radar.ingestion.contracts.raw_capture import RawCaptureError

from .contracts import (
    TOOL_ARGS,
    ErrorCode,
    FilingArgs,
    FinancialArgs,
    IdentityArgs,
    Limitation,
    PriceArgs,
    ReadRows,
    ReadTarget,
    RejectedRead,
    ToolFailure,
    ToolId,
    ToolResult,
    fingerprint,
    operation_id,
)
from .readers import read_canonical_prices, read_sec
from .sources import verified_target


@dataclass(frozen=True, slots=True)
class ToolSpec:
    argument_type: type[TOOL_ARGS]
    roles: frozenset[Role]


_SEC_ROLES = frozenset(
    {Role.BASELINE, Role.GENERALIST, Role.FUNDAMENTAL, Role.RISK, Role.CRITIC}
)
_PRICE_ROLES = frozenset(
    {
        Role.BASELINE,
        Role.GENERALIST,
        Role.TECHNICAL,
        Role.SECTOR_MACRO,
        Role.RISK,
        Role.CRITIC,
    }
)
_REGISTRY = {
    ToolId.FINANCIAL_FACTS: ToolSpec(FinancialArgs, _SEC_ROLES),
    ToolId.SEC_FILINGS: ToolSpec(FilingArgs, _SEC_ROLES),
    ToolId.CANONICAL_PRICES: ToolSpec(PriceArgs, _PRICE_ROLES),
    ToolId.IDENTITY_PROVENANCE: ToolSpec(IdentityArgs, frozenset(Role)),
}


_RECEIPT_SEAL = object()
GATEWAY_VERSION = "1b-v1"


@dataclass(frozen=True, slots=True)
class GatewayReceipt:
    """Process-local handoff issued only after a successful validated read."""

    manifest: RunManifest
    started_ns: int
    dispatch: StepEvent
    arguments: TOOL_ARGS
    result: ToolResult
    _issuer: object = field(repr=False, compare=False)
    _seal: InitVar[object] = None

    def __post_init__(self, _seal: object) -> None:
        if _seal is not _RECEIPT_SEAL:
            raise ContractError(
                "gateway receipt requires a validated invocation"
            )


class ToolGateway:
    """Trusted controller retains this instance for the lifetime of one run."""

    def __init__(
        self,
        state: RunState,
        database: Path = DATABASE,
        *,
        clock: CLOCK = monotonic_ns,
    ) -> None:
        self._manifest = state.manifest
        self._target = state.target
        self._started_ns = state.started_ns
        self._database = database.resolve()
        self._clock = clock
        self._spent: set[str] = set()
        self._retryable: set[str] = set()
        self._lock = Lock()
        self._last_sequence = 0
        self._receipt_issuer = object()

    def invoke(
        self,
        state: RunState,
        dispatch_id: str,
        tool: str,
        args: TOOL_ARGS,
    ) -> ToolResult | ToolFailure:
        try:
            tool_id = _tool_id(tool)
            self._authorize(state, dispatch_id, tool_id, args)
            cutoff = _cutoff(state, args)
            self._check_deadline(state)
            self._claim(state, dispatch_id)
        except RejectedRead as error:
            return ToolFailure(error.code)
        except ContractError:
            return ToolFailure(ErrorCode.INVALID_REQUEST)
        return self._read(state, dispatch_id, tool_id, args, cutoff)

    def invoke_attested(
        self,
        state: RunState,
        dispatch_id: str,
        tool: str,
        args: TOOL_ARGS,
    ) -> GatewayReceipt | ToolFailure:
        result = self.invoke(state, dispatch_id, tool, args)
        if isinstance(result, ToolFailure):
            return result
        assert state.active is not None
        return GatewayReceipt(
            state.manifest,
            state.started_ns,
            state.active.dispatch,
            args,
            result,
            self._receipt_issuer,
            _RECEIPT_SEAL,
        )

    def issued(self, receipt: GatewayReceipt) -> bool:
        return (
            type(receipt) is GatewayReceipt
            and receipt._issuer is self._receipt_issuer
        )

    def claim_reuse(
        self,
        state: RunState,
        dispatch_id: str,
        tool: ToolId,
        args: TOOL_ARGS,
    ) -> ToolFailure | None:
        """Spend a valid START reservation without invoking any reader."""
        try:
            self._authorize(state, dispatch_id, tool, args)
            assert state.active is not None
            if state.active.dispatch.kind is not EventKind.START:
                raise RejectedRead(ErrorCode.PERMISSION_DENIED)
            _cutoff(state, args)
            self._check_deadline(state)
            self._claim(state, dispatch_id)
        except RejectedRead as error:
            return ToolFailure(error.code)
        except ContractError:
            return ToolFailure(ErrorCode.INVALID_REQUEST)
        return None

    def _authorize(
        self,
        state: RunState,
        dispatch_id: str,
        tool: ToolId,
        args: TOOL_ARGS,
    ) -> None:
        if (
            state.manifest != self._manifest
            or state.started_ns != self._started_ns
            or state.target != self._target
        ):
            raise RejectedRead(ErrorCode.TARGET_MISMATCH)
        if (
            state.phase is not Phase.RUNNING
            or state.active is None
            or state.active.retry_pending
        ):
            raise RejectedRead(ErrorCode.PERMISSION_DENIED)
        event = state.active.dispatch
        if event.event_id != dispatch_id or event.tool_id != tool.value:
            raise RejectedRead(ErrorCode.PERMISSION_DENIED)
        _require_role(state, tool, event.role)
        if type(args) is not _REGISTRY[tool].argument_type:
            raise RejectedRead(ErrorCode.INVALID_REQUEST)
        self._check_reservation(state, tool, args)

    def _check_reservation(
        self, state: RunState, tool: ToolId, args: TOOL_ARGS
    ) -> None:
        assert state.active is not None
        event = state.active.dispatch
        nonce = (event.operation_id or "").partition(":")[0]
        if event.operation_id != operation_id(tool, args, nonce):
            raise RejectedRead(ErrorCode.INVALID_REQUEST)
        policy = state.policy
        if (
            not 1 <= state.tool_calls <= policy.max_tool_calls
            or not 1 <= state.steps <= policy.max_steps
            or not 1 <= state.attempts
            or not 0 <= state.tokens <= policy.max_tokens
        ):
            raise RejectedRead(ErrorCode.BUDGET_EXHAUSTED)

    def _claim(self, state: RunState, dispatch_id: str) -> None:
        assert state.active is not None
        event = state.active.dispatch
        with self._lock:
            if (
                dispatch_id in self._spent
                or event.sequence <= self._last_sequence
            ):
                raise RejectedRead(ErrorCode.PERMISSION_DENIED)
            if len(self._spent) >= state.policy.max_tool_calls:
                raise RejectedRead(ErrorCode.BUDGET_EXHAUSTED)
            if (
                event.kind is EventKind.RETRY
                and event.responds_to not in self._retryable
            ):
                raise RejectedRead(ErrorCode.PERMISSION_DENIED)
            self._spent.add(dispatch_id)
            self._last_sequence = event.sequence

    def _check_deadline(self, state: RunState) -> None:
        assert state.active is not None
        now = self._clock()
        if type(now) is not int or now < state.observed_ns:
            raise RejectedRead(ErrorCode.INVALID_REQUEST)
        if (
            now - state.started_ns >= state.policy.max_wall_ms * 1_000_000
            or now - state.active.started_ns
            >= state.policy.call_timeout_ms * 1_000_000
        ):
            raise RejectedRead(ErrorCode.TIMEOUT)

    def _read(
        self,
        state: RunState,
        dispatch_id: str,
        tool: ToolId,
        args: TOOL_ARGS,
        cutoff: datetime | None,
    ) -> ToolResult | ToolFailure:
        result: ToolResult | ToolFailure
        try:
            result = self._fetch(state, tool, args, cutoff)
        except RejectedRead as error:
            result = ToolFailure(error.code)
        except sqlite3.Error as error:
            result = self._sqlite_failure(state, dispatch_id, error)
        except RawCaptureError:
            result = ToolFailure(ErrorCode.CORRUPT_PROVENANCE)
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            ArithmeticError,
            OSError,
        ):
            result = ToolFailure(ErrorCode.MALFORMED_RESULT)
        return self._check_result_time(state, result)

    def _fetch(
        self,
        state: RunState,
        tool: ToolId,
        args: TOOL_ARGS,
        cutoff: datetime | None,
    ) -> ToolResult:
        if (
            state.target is None
            or state.target.identity_status is not IdentityStatus.VERIFIED
        ):
            raise RejectedRead(ErrorCode.IDENTITY_UNRESOLVED)
        target = verified_target(self._database, state.target)
        data = _read_tool(self._database, target, args, cutoff)
        return _result(state, tool, args, cutoff, target, data)

    def _check_result_time(
        self, state: RunState, result: ToolResult | ToolFailure
    ) -> ToolResult | ToolFailure:
        try:
            self._check_deadline(state)
        except RejectedRead as error:
            return ToolFailure(error.code)
        return result

    def _sqlite_failure(
        self,
        state: RunState,
        dispatch_id: str,
        error: sqlite3.Error,
    ) -> ToolFailure:
        number = getattr(error, "sqlite_errorcode", 0) & 255
        if number not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return ToolFailure(ErrorCode.CORRUPT_PROVENANCE)
        assert state.active is not None
        if (
            state.active.retries >= state.policy.max_transient_retries
            or state.tool_calls >= state.policy.max_tool_calls
        ):
            return ToolFailure(ErrorCode.TRANSIENT_READ)
        try:
            self._check_deadline(state)
        except RejectedRead as stop:
            return ToolFailure(stop.code)
        with self._lock:
            self._retryable.add(dispatch_id)
        return ToolFailure(ErrorCode.TRANSIENT_READ, retryable=True)


def _require_role(state: RunState, tool: ToolId, role: Role | None) -> None:
    spec = _REGISTRY[tool]
    if tool.value not in state.policy.allowed_tool_ids or (
        role not in spec.roles or role not in state.policy.allowed_roles
    ):
        raise RejectedRead(ErrorCode.PERMISSION_DENIED)


def _tool_id(value: str) -> ToolId:
    try:
        return ToolId(value)
    except (ValueError, TypeError):
        raise RejectedRead(ErrorCode.INVALID_REQUEST) from None


def _cutoff(state: RunState, args: TOOL_ARGS) -> datetime | None:
    cutoff = (
        state.request.as_of
        if isinstance(state.request, ResearchRunRequest)
        else None
    )
    if (
        cutoff is not None
        and isinstance(args, PriceArgs)
        and args.end > cutoff.date()
    ):
        raise RejectedRead(ErrorCode.PIT_INELIGIBLE)
    return cutoff


def _read_tool(
    db: Path, target: ReadTarget, args: TOOL_ARGS, cutoff: datetime | None
) -> ReadRows:
    if isinstance(args, PriceArgs):
        return read_canonical_prices(db, target, args, cutoff)
    if isinstance(args, IdentityArgs):
        if cutoff is not None:
            raise RejectedRead(ErrorCode.PIT_INELIGIBLE)
        limitations = (
            (Limitation.PREFLIGHT_ISSUER_ONLY,)
            if target.security_id is None
            else ()
        )
        return ReadRows((target,), limitations=limitations)
    return read_sec(db, target, args, cutoff)


def _result(
    state: RunState,
    tool: ToolId,
    args: TOOL_ARGS,
    cutoff: datetime | None,
    target: ReadTarget,
    data: ReadRows,
) -> ToolResult:
    if cutoff is None:
        data = replace(
            data, limitations=(Limitation.DESCRIPTIVE_ONLY, *data.limitations)
        )
    result = ToolResult(
        tool,
        target,
        cutoff is None,
        cutoff,
        getattr(args, "revision_id", None),
        data,
        "",
    )
    return replace(
        result,
        result_id=fingerprint(
            (asdict(state.manifest), asdict(args), asdict(result))
        ),
    )
