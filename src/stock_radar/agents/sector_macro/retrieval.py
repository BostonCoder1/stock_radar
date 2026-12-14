"""Sector and macro evidence availability through the approved gateway."""

from dataclasses import asdict, dataclass, replace
from datetime import date
from enum import StrEnum
from time import monotonic_ns

from stock_radar.agents.harness.bundles import (
    BundleScope,
    EvidenceBundle,
    MemoryCode,
    MemoryEntry,
    bundle_scope,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    Role,
    RunManifest,
    validate_count,
    validate_ids,
)
from stock_radar.agents.harness.evidence import (
    IdentityStatus,
    TargetVerification,
)
from stock_radar.agents.harness.orchestration import (
    RunExecution,
    ToolStep,
    WorkflowScript,
    run_script,
)
from stock_radar.agents.harness.state import CLOCK, StopReason
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    PriceArgs,
    ToolId,
    canonical_json,
    fingerprint,
)


class EvidenceCategory(StrEnum):
    BROAD_MARKET_PROXY = "broad_market_proxy"
    MACRO_INDICATORS = "macro_indicators"
    SECTOR_BENCHMARK = "sector_benchmark"
    SECTOR_CLASSIFICATION = "sector_classification"


class AvailabilityStatus(StrEnum):
    AVAILABLE = "available"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    PIT_INELIGIBLE = "pit_ineligible"


class AvailabilityReason(StrEnum):
    NO_APPROVED_SOURCE = "no_approved_source"
    PROXY_NOT_REQUESTED = "proxy_not_requested"
    UNKNOWN_BENCHMARK = "unknown_benchmark"
    NOT_APPROVED = "not_approved"
    IDENTITY_UNVERIFIED = "identity_unverified"
    INSUFFICIENT_HISTORY = "insufficient_history"
    MISSING_SESSIONS = "missing_sessions"
    PIT_INELIGIBLE = "pit_ineligible"
    ACCESS_DENIED = "access_denied"
    REVISION_UNAVAILABLE = "revision_unavailable"
    INVALID_EVIDENCE = "invalid_evidence"
    READ_FAILURE = "read_failure"


_CATEGORIES = (
    EvidenceCategory.BROAD_MARKET_PROXY,
    EvidenceCategory.MACRO_INDICATORS,
    EvidenceCategory.SECTOR_BENCHMARK,
    EvidenceCategory.SECTOR_CLASSIFICATION,
)
_PROXY = EvidenceCategory.BROAD_MARKET_PROXY
_SPY = "SPY"


@dataclass(frozen=True, slots=True)
class SectorMacroRequest:
    categories: tuple[EvidenceCategory, ...] = _CATEGORIES
    benchmark: str | None = None
    window: PriceArgs | None = None
    minimum_sessions: int = 1

    def __post_init__(self) -> None:
        _validate_categories(self.categories)
        if self.benchmark is not None:
            validate_ids(self.benchmark)
        if (self.benchmark is None) != (self.window is None):
            raise ContractError("benchmark and price window must be paired")
        if self.window is not None and (
            type(self.window) is not PriceArgs or _PROXY not in self.categories
        ):
            raise ContractError("typed broad-market price window required")
        validate_count(
            self.minimum_sessions, 1, self.window.limit if self.window else 1
        )
        object.__setattr__(self, "categories", tuple(sorted(self.categories)))


def _validate_categories(categories: tuple[EvidenceCategory, ...]) -> None:
    if (
        type(categories) is not tuple
        or not categories
        or any(
            type(category) is not EvidenceCategory for category in categories
        )
        or len(categories) != len(set(categories))
    ):
        raise ContractError("unique approved evidence categories required")


@dataclass(frozen=True, slots=True)
class BroadMarketApproval:
    """Trusted controller approval for one exact SPY-targeted operation."""

    manifest: RunManifest
    target: TargetVerification
    request: SectorMacroRequest


@dataclass(frozen=True, slots=True)
class CategoryAvailability:
    category: EvidenceCategory
    status: AvailabilityStatus
    reason: AvailabilityReason | None


@dataclass(frozen=True, slots=True)
class SectorMacroEvidence:
    scope: BundleScope
    request: SectorMacroRequest
    categories: tuple[CategoryAvailability, ...]
    status: AvailabilityStatus
    proxy: EvidenceBundle | None
    observations: tuple[MemoryEntry, ...]
    digest: str

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class SectorMacroRetrieval:
    evidence: SectorMacroEvidence
    execution: RunExecution


_ADMITTED = tuple[EvidenceBundle, tuple[MemoryEntry, ...]]


def retrieve_sector_macro(
    manifest: RunManifest,
    target: TargetVerification,
    request: SectorMacroRequest,
    *,
    approval: BroadMarketApproval | None = None,
    clock: CLOCK = monotonic_ns,
) -> SectorMacroRetrieval:
    if (
        type(manifest) is not RunManifest
        or type(target) is not TargetVerification
        or type(request) is not SectorMacroRequest
        or approval is not None
        and type(approval) is not BroadMarketApproval
    ):
        raise ContractError(
            "typed Sector/Macro request and run scope required"
        )
    reason = _proxy_reason(manifest, target, request, approval)
    admitted: list[_ADMITTED] = []
    execution = _retrieve(manifest, target, request, reason, admitted, clock)
    evidence = _assemble(execution, request, reason, admitted)
    return SectorMacroRetrieval(evidence, execution)


def _proxy_reason(
    manifest: RunManifest,
    target: TargetVerification,
    request: SectorMacroRequest,
    approval: BroadMarketApproval | None,
) -> AvailabilityReason | None:
    if request.benchmark is None:
        return AvailabilityReason.PROXY_NOT_REQUESTED
    if request.benchmark != _SPY:
        return AvailabilityReason.UNKNOWN_BENCHMARK
    if Role.SECTOR_MACRO not in manifest.policy.allowed_roles or (
        ToolId.CANONICAL_PRICES.value not in manifest.policy.allowed_tool_ids
    ):
        return AvailabilityReason.ACCESS_DENIED
    if (
        target.identity_status is not IdentityStatus.VERIFIED
        or not target.security_id
        or target.identity_date is None
    ):
        return AvailabilityReason.IDENTITY_UNVERIFIED
    if approval != BroadMarketApproval(manifest, target, request):
        return AvailabilityReason.NOT_APPROVED
    return None


def _retrieve(
    manifest: RunManifest,
    target: TargetVerification,
    request: SectorMacroRequest,
    reason: AvailabilityReason | None,
    admitted: list[_ADMITTED],
    clock: CLOCK,
) -> RunExecution:
    window = request.window
    steps = (
        (ToolStep(Role.SECTOR_MACRO, ToolId.CANONICAL_PRICES, window),)
        if reason is None and window is not None
        else ()
    )

    def collect(
        _: ToolStep,
        result: EvidenceBundle | ErrorCode,
        entries: tuple[MemoryEntry, ...],
    ) -> None:
        if isinstance(result, EvidenceBundle):
            admitted.append((result, entries))

    return run_script(
        manifest,
        WorkflowScript(target, steps, None),
        clock=clock,
        retrieval_observer=collect,
    )


def _assemble(
    execution: RunExecution,
    request: SectorMacroRequest,
    reason: AvailabilityReason | None,
    admitted: list[_ADMITTED],
) -> SectorMacroEvidence:
    proxy, entries = _proxy(execution, request, reason, admitted)
    availability = _proxy_status(
        execution, request, reason, proxy, len(entries)
    )
    categories = tuple(
        (
            availability
            if key is _PROXY
            else CategoryAvailability(
                key,
                AvailabilityStatus.UNAVAILABLE,
                AvailabilityReason.NO_APPROVED_SOURCE,
            )
        )
        for key in request.categories
    )
    return _sealed(execution, request, categories, proxy, entries)


def _sealed(
    execution: RunExecution,
    request: SectorMacroRequest,
    categories: tuple[CategoryAvailability, ...],
    proxy: EvidenceBundle | None,
    entries: tuple[MemoryEntry, ...],
) -> SectorMacroEvidence:
    result = SectorMacroEvidence(
        bundle_scope(execution.result.manifest),
        request,
        categories,
        _overall(categories),
        proxy,
        entries,
        "",
    )
    return replace(result, digest=fingerprint(asdict(result)))


def _proxy(
    execution: RunExecution,
    request: SectorMacroRequest,
    reason: AvailabilityReason | None,
    admitted: list[_ADMITTED],
) -> tuple[EvidenceBundle | None, tuple[MemoryEntry, ...]]:
    if (
        reason is not None
        or execution.result.stop_reason is not StopReason.RETRIEVAL_ONLY
        or len(admitted) != 1
    ):
        return None, ()
    proxy, entries = admitted[0]
    window = request.window
    if window is None or not _matching_proxy(execution, window, proxy):
        return None, ()
    manifest = execution.result.manifest
    if any(not row.reference.is_admissible(manifest) for row in entries):
        return None, ()
    if not _matching_sessions(window, proxy, entries):
        return None, ()
    return proxy, tuple(
        sorted(entries, key=lambda row: _session(row) or date.min)
    )


def _matching_proxy(
    execution: RunExecution,
    window: PriceArgs,
    proxy: EvidenceBundle,
) -> bool:
    target = execution.result.target
    return bool(
        target is not None
        and proxy.scope == bundle_scope(execution.result.manifest)
        and proxy.role is Role.SECTOR_MACRO
        and proxy.tool is ToolId.CANONICAL_PRICES
        and proxy.revision_id == window.revision_id
        and proxy.target.ticker == _SPY
        and proxy.target.binding_id
        and proxy.target.security_id == target.security_id
        and proxy.target.identity_date == target.identity_date
        and (
            target.issuer_cik is None
            or proxy.target.issuer_cik == target.issuer_cik
        )
    )


def _session(row: MemoryEntry) -> date | None:
    value = dict(row.observation.fields).get("session")
    return value if type(value) is date else None


def _matching_sessions(
    window: PriceArgs,
    proxy: EvidenceBundle,
    entries: tuple[MemoryEntry, ...],
) -> bool:
    dates = tuple(day for row in entries if (day := _session(row)) is not None)
    expected = proxy.coverage.expected_sessions
    ids = tuple(row.reference.evidence_id for row in entries)
    return (
        len(dates) == len(entries) <= window.limit
        and len(set(dates)) == len(dates)
        and len(ids) == len(proxy.evidence_ids)
        and set(ids) == set(proxy.evidence_ids)
        and all(
            type(day) is date and window.start <= day <= window.end
            for day in expected
        )
        and expected == tuple(sorted(set(expected)))
        and set(dates) <= set(expected)
        and proxy.coverage.missing_sessions
        == tuple(day for day in expected if day not in dates)
    )


def _proxy_status(
    execution: RunExecution,
    request: SectorMacroRequest,
    reason: AvailabilityReason | None,
    proxy: EvidenceBundle | None,
    count: int,
) -> CategoryAvailability:
    if reason is not None:
        return CategoryAvailability(
            _PROXY, AvailabilityStatus.UNAVAILABLE, reason
        )
    if proxy is None:
        return _missing_proxy(execution)
    if count < request.minimum_sessions:
        return CategoryAvailability(
            _PROXY,
            AvailabilityStatus.UNAVAILABLE,
            AvailabilityReason.INSUFFICIENT_HISTORY,
        )
    if proxy.coverage.missing_sessions:
        return CategoryAvailability(
            _PROXY,
            AvailabilityStatus.PARTIAL,
            AvailabilityReason.MISSING_SESSIONS,
        )
    return CategoryAvailability(_PROXY, AvailabilityStatus.AVAILABLE, None)


def _missing_proxy(execution: RunExecution) -> CategoryAvailability:
    failure = _failure(execution)
    status = (
        AvailabilityStatus.PIT_INELIGIBLE
        if failure is AvailabilityReason.PIT_INELIGIBLE
        else AvailabilityStatus.UNAVAILABLE
    )
    return CategoryAvailability(_PROXY, status, failure)


_FAILURES = {
    ErrorCode.PIT_INELIGIBLE: AvailabilityReason.PIT_INELIGIBLE,
    ErrorCode.EVIDENCE_UNAVAILABLE: AvailabilityReason.INSUFFICIENT_HISTORY,
    ErrorCode.REVISION_UNAVAILABLE: AvailabilityReason.REVISION_UNAVAILABLE,
    ErrorCode.IDENTITY_UNRESOLVED: AvailabilityReason.IDENTITY_UNVERIFIED,
    ErrorCode.IDENTITY_CONFLICT: AvailabilityReason.IDENTITY_UNVERIFIED,
    ErrorCode.TARGET_MISMATCH: AvailabilityReason.IDENTITY_UNVERIFIED,
    ErrorCode.PERMISSION_DENIED: AvailabilityReason.ACCESS_DENIED,
    ErrorCode.CORRUPT_PROVENANCE: AvailabilityReason.INVALID_EVIDENCE,
    ErrorCode.MALFORMED_RESULT: AvailabilityReason.INVALID_EVIDENCE,
}


def _failure(execution: RunExecution) -> AvailabilityReason:
    if execution.memory_error is MemoryCode.PIT_INELIGIBLE:
        return AvailabilityReason.PIT_INELIGIBLE
    if execution.memory_error is not None:
        return AvailabilityReason.INVALID_EVIDENCE
    if execution.tool_error is not None:
        return _FAILURES.get(
            execution.tool_error, AvailabilityReason.READ_FAILURE
        )
    stop = execution.result.stop_reason
    if stop in (StopReason.IDENTITY_UNRESOLVED, StopReason.IDENTITY_CONFLICT):
        return AvailabilityReason.IDENTITY_UNVERIFIED
    if stop is StopReason.PERMISSION_DENIED:
        return AvailabilityReason.ACCESS_DENIED
    if stop in (StopReason.RETRIEVAL_ONLY, StopReason.INVALID_EVIDENCE):
        return AvailabilityReason.INVALID_EVIDENCE
    return AvailabilityReason.READ_FAILURE


def _overall(
    categories: tuple[CategoryAvailability, ...]
) -> AvailabilityStatus:
    outcomes = {item.status for item in categories}
    if outcomes == {AvailabilityStatus.AVAILABLE}:
        return AvailabilityStatus.AVAILABLE
    if outcomes & {AvailabilityStatus.AVAILABLE, AvailabilityStatus.PARTIAL}:
        return AvailabilityStatus.PARTIAL
    if AvailabilityStatus.PIT_INELIGIBLE in outcomes:
        return AvailabilityStatus.PIT_INELIGIBLE
    return AvailabilityStatus.UNAVAILABLE
