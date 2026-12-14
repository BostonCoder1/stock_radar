"""Certify the boundaries between authorized target and proxy evidence."""

from dataclasses import asdict, dataclass, replace
from datetime import date
from enum import StrEnum

from stock_radar.agents.harness.bundles import (
    EvidenceBundle,
    MemoryCode,
    MemoryEntry,
    bundle_scope,
)
from stock_radar.agents.harness.contracts import (
    ContractError,
    ResearchRunRequest,
    Role,
    RunManifest,
)
from stock_radar.agents.harness.evidence import IdentityStatus
from stock_radar.agents.harness.state import RunResult, StopReason
from stock_radar.agents.technical.retrieval import (
    CoverageStatus,
    PriceEvidenceBundle,
    PriceRetrieval,
    TechnicalPriceRequest,
)
from stock_radar.agents.tools.contracts import (
    ErrorCode,
    PriceArgs,
    ReadTarget,
    ToolId,
    fingerprint,
)
from stock_radar.ingestion.contracts.price_bar import SecurityBinding
from stock_radar.ingestion.contracts.quality_pit import (
    is_qualified_binding_reference,
)

from .retrieval import (
    AvailabilityStatus,
    EvidenceCategory,
    SectorMacroRetrieval,
)


class ContextReason(StrEnum):
    APPROVAL_REQUIRED = "approval_required"
    PROXY_UNAVAILABLE = "proxy_unavailable"
    INSUFFICIENT_HISTORY = "insufficient_history"
    MISSING_SESSIONS = "missing_sessions"
    MISALIGNED_SESSIONS = "misaligned_sessions"
    INCOMPATIBLE_SCOPE = "incompatible_scope"
    INCOMPATIBLE_ADJUSTMENT = "incompatible_adjustment"
    CURRENCY_UNVERIFIED = "currency_unverified"
    CURRENCY_MISMATCH = "currency_mismatch"
    UNIT_MISMATCH = "unit_mismatch"
    REVISION_CONFLICT = "revision_conflict"
    INVALID_EVIDENCE = "invalid_evidence"
    PIT_INELIGIBLE = "pit_ineligible"


class AlignmentError(ValueError):
    def __init__(self, reason: ContextReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ComparisonApproval:
    """Trusted permission for two exact receipts and dated currency proof."""

    target_manifest: RunManifest
    proxy_manifest: RunManifest
    target_digest: str
    proxy_digest: str
    bindings: tuple[SecurityBinding, ...]

    def __post_init__(self) -> None:
        if (
            type(self.bindings) is not tuple
            or len(self.bindings) > 200
            or any(
                type(binding) is not SecurityBinding
                for binding in self.bindings
            )
        ):
            raise ContractError(
                "bounded immutable SecurityBinding proof required"
            )
        ordered = tuple(sorted(self.bindings, key=_binding_order))
        object.__setattr__(self, "bindings", ordered)


def _binding_order(
    binding: SecurityBinding,
) -> tuple[str, str, str, str, date, date]:
    return (
        binding.security_id,
        binding.evidence_reference,
        binding.currency,
        binding.exchange + "." + binding.source_symbol,
        binding.effective_from,
        binding.effective_to or date.max,
    )


@dataclass(frozen=True, slots=True)
class AlignedPrices:
    target: PriceEvidenceBundle
    proxy: PriceEvidenceBundle
    currency: str


def align(
    target: PriceRetrieval,
    market: SectorMacroRetrieval,
    approval: ComparisonApproval | None,
) -> AlignedPrices:
    target_run, proxy_run = target.execution.result, market.execution.result
    proxy = _proxy_bundle(market)
    _authorize(approval, target, market)
    assert approval is not None
    _compare_runs(target_run, proxy_run)
    if target.execution.memory_error is MemoryCode.REVISION_CONFLICT:
        raise AlignmentError(ContextReason.REVISION_CONFLICT)
    _validate_receipt(target_run, target.bundle, Role.TECHNICAL)
    _validate_receipt(proxy_run, proxy, Role.SECTOR_MACRO)
    _compare_windows(target.bundle, proxy)
    currency = _common_currency(target.bundle, proxy, approval.bindings)
    return AlignedPrices(target.bundle, proxy, currency)


def _authorize(
    approval: ComparisonApproval | None,
    target: PriceRetrieval,
    market: SectorMacroRetrieval,
) -> None:
    if approval is None or (
        approval.target_manifest != target.execution.result.manifest
        or approval.proxy_manifest != market.execution.result.manifest
        or approval.target_digest != target.bundle.digest
        or approval.proxy_digest != market.evidence.digest
    ):
        raise AlignmentError(ContextReason.APPROVAL_REQUIRED)
    _check_digest(asdict(target.bundle), target.bundle.digest)
    _check_digest(asdict(market.evidence), market.evidence.digest)


def _check_digest(value: dict[str, object], digest: str) -> None:
    value["digest"] = ""
    try:
        valid = fingerprint(value) == digest
    except (TypeError, ValueError, OverflowError) as error:
        raise AlignmentError(ContextReason.INVALID_EVIDENCE) from error
    if not valid:
        raise AlignmentError(ContextReason.INVALID_EVIDENCE)


def _proxy_bundle(market: SectorMacroRetrieval) -> PriceEvidenceBundle:
    data = market.evidence
    _require_proxy(market)
    if data.proxy is None or data.request.window is None:
        raise AlignmentError(ContextReason.PROXY_UNAVAILABLE)
    if data.request.benchmark != "SPY" or data.proxy.target.ticker != "SPY":
        raise AlignmentError(ContextReason.INVALID_EVIDENCE)
    return _price_bundle(market, data.proxy, data.request.window)


def _price_bundle(
    market: SectorMacroRetrieval, proxy: EvidenceBundle, window: PriceArgs
) -> PriceEvidenceBundle:
    data = market.evidence
    result = PriceEvidenceBundle(
        data.scope,
        TechnicalPriceRequest(window, data.request.minimum_sessions),
        proxy,
        data.observations,
        CoverageStatus.COMPLETE,
        None,
        "",
    )
    try:
        return replace(result, digest=fingerprint(asdict(result)))
    except (TypeError, ValueError, OverflowError) as error:
        raise AlignmentError(ContextReason.INVALID_EVIDENCE) from error


def _require_proxy(market: SectorMacroRetrieval) -> None:
    if (
        market.execution.memory_error is MemoryCode.REVISION_CONFLICT
        or market.execution.tool_error is ErrorCode.REVISION_UNAVAILABLE
    ):
        raise AlignmentError(ContextReason.REVISION_CONFLICT)
    status = next(
        (
            row.status
            for row in market.evidence.categories
            if row.category is EvidenceCategory.BROAD_MARKET_PROXY
        ),
        AvailabilityStatus.UNAVAILABLE,
    )
    if status is AvailabilityStatus.PIT_INELIGIBLE:
        raise AlignmentError(ContextReason.PIT_INELIGIBLE)
    if status is AvailabilityStatus.PARTIAL:
        raise AlignmentError(ContextReason.MISSING_SESSIONS)
    if status is not AvailabilityStatus.AVAILABLE:
        raise AlignmentError(ContextReason.PROXY_UNAVAILABLE)


def _compare_runs(target: RunResult, proxy: RunResult) -> None:
    first, second = target.manifest, proxy.manifest
    if target.run_id == proxy.run_id or _manifest_scope(
        first
    ) != _manifest_scope(second):
        raise AlignmentError(ContextReason.INCOMPATIBLE_SCOPE)
    if target.descriptive_only != proxy.descriptive_only:
        raise AlignmentError(ContextReason.INCOMPATIBLE_SCOPE)
    left, right = first.request, second.request
    if isinstance(left, ResearchRunRequest) and isinstance(
        right, ResearchRunRequest
    ):
        if (left.as_of, left.experiment_id) != (
            right.as_of,
            right.experiment_id,
        ):
            raise AlignmentError(ContextReason.INCOMPATIBLE_SCOPE)


def _manifest_scope(manifest: RunManifest) -> tuple[str, str, str, str]:
    return (
        manifest.dataset_manifest_id,
        manifest.dataset_digest,
        manifest.strategy_digest,
        manifest.request.strategy_config_id,
    )


def _validate_receipt(
    run: RunResult, data: PriceEvidenceBundle, role: Role
) -> None:
    if data.status is CoverageStatus.PIT_INELIGIBLE:
        raise AlignmentError(ContextReason.PIT_INELIGIBLE)
    if data.error is ErrorCode.REVISION_UNAVAILABLE:
        raise AlignmentError(ContextReason.REVISION_CONFLICT)
    if data.status is CoverageStatus.INSUFFICIENT:
        raise AlignmentError(ContextReason.INSUFFICIENT_HISTORY)
    if data.evidence is None:
        raise AlignmentError(ContextReason.INVALID_EVIDENCE)
    evidence = data.evidence
    _validate_receipt_scope(run, data, evidence, role)
    _validate_references(run, data.observations)


def _validate_references(
    run: RunResult, entries: tuple[MemoryEntry, ...]
) -> None:
    registered = {ref.evidence_id: ref for ref in run.references}
    if any(
        registered.get(row.reference.evidence_id) != row.reference
        for row in entries
    ):
        raise AlignmentError(ContextReason.INVALID_EVIDENCE)
    if any(not row.reference.is_admissible(run.manifest) for row in entries):
        raise AlignmentError(ContextReason.PIT_INELIGIBLE)


def _validate_receipt_scope(
    run: RunResult,
    data: PriceEvidenceBundle,
    evidence: EvidenceBundle,
    role: Role,
) -> None:
    bound = evidence.target
    scope = bundle_scope(run.manifest)
    if (
        run.stop_reason is not StopReason.RETRIEVAL_ONLY
        or data.scope != scope
        or evidence.scope != scope
        or not _same_identity(run, bound)
        or evidence.role is not role
        or evidence.tool is not ToolId.CANONICAL_PRICES
        or role not in run.manifest.policy.allowed_roles
    ):
        raise AlignmentError(ContextReason.INVALID_EVIDENCE)
    assert bound.identity_date is not None
    if data.request.window.end > bound.identity_date:
        raise AlignmentError(ContextReason.PIT_INELIGIBLE)


def _same_identity(run: RunResult, bound: ReadTarget) -> bool:
    identity = run.target
    return bool(
        identity is not None
        and identity.identity_status is IdentityStatus.VERIFIED
        and bound.security_id
        and bound.security_id == identity.security_id
        and bound.identity_date is not None
        and bound.identity_date == identity.identity_date
        and (
            identity.issuer_cik is None
            or identity.issuer_cik == bound.issuer_cik
        )
    )


def _compare_windows(
    target: PriceEvidenceBundle, proxy: PriceEvidenceBundle
) -> None:
    left, right = target.evidence, proxy.evidence
    assert left is not None and right is not None
    target_window, proxy_window = target.request.window, proxy.request.window
    if (
        left.target.security_id == right.target.security_id
        or left.target.identity_date != right.target.identity_date
    ):
        raise AlignmentError(ContextReason.INCOMPATIBLE_SCOPE)
    if target_window.adjustment != proxy_window.adjustment:
        raise AlignmentError(ContextReason.INCOMPATIBLE_ADJUSTMENT)
    if _window_key(target_window, left) != _window_key(proxy_window, right):
        raise AlignmentError(ContextReason.MISALIGNED_SESSIONS)
    if left.coverage.missing_sessions or right.coverage.missing_sessions:
        raise AlignmentError(ContextReason.MISSING_SESSIONS)


def _window_key(
    window: PriceArgs, bundle: EvidenceBundle
) -> tuple[date, date, tuple[date, ...]]:
    return window.start, window.end, bundle.coverage.expected_sessions


def _common_currency(
    target: PriceEvidenceBundle,
    proxy: PriceEvidenceBundle,
    bindings: tuple[SecurityBinding, ...],
) -> str:
    currencies = {
        _currency(row, series, bindings)
        for series in (target, proxy)
        for row in series.observations
    }
    if not currencies:
        raise AlignmentError(ContextReason.CURRENCY_UNVERIFIED)
    if len(currencies) != 1:
        raise AlignmentError(ContextReason.CURRENCY_MISMATCH)
    return currencies.pop()


def _currency(
    row: MemoryEntry,
    series: PriceEvidenceBundle,
    bindings: tuple[SecurityBinding, ...],
) -> str:
    evidence = series.evidence
    assert evidence is not None
    target = evidence.target
    day = dict(row.observation.fields).get("session")
    if type(day) is not date or not target.ticker:
        raise AlignmentError(ContextReason.INVALID_EVIDENCE)
    matching = tuple(
        binding.currency
        for binding in bindings
        if binding.evidence_reference == row.provenance.binding_id
        and is_qualified_binding_reference(binding.evidence_reference)
        and binding.security_id == target.security_id
        and binding.exchange == target.exchange
        and binding.applies_to(target.ticker, day)
    )
    if len(matching) != 1:
        raise AlignmentError(ContextReason.CURRENCY_UNVERIFIED)
    return matching[0]
