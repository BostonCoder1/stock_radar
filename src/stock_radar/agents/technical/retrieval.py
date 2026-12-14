"""Technical price retrieval through the canonical gateway."""

from dataclasses import asdict, dataclass, replace
from datetime import date
from enum import StrEnum
from functools import partial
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


class CoverageStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    INSUFFICIENT = "insufficient"
    PIT_INELIGIBLE = "pit_ineligible"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class TechnicalPriceRequest:
    window: PriceArgs
    minimum_sessions: int = 1

    def __post_init__(self) -> None:
        if type(self.window) is not PriceArgs:
            raise ContractError("typed canonical price window required")
        validate_count(self.minimum_sessions, 1, self.window.limit)


@dataclass(frozen=True, slots=True)
class PriceEvidenceBundle:
    scope: BundleScope
    request: TechnicalPriceRequest
    evidence: EvidenceBundle | None
    observations: tuple[MemoryEntry, ...]
    status: CoverageStatus
    error: ErrorCode | None
    digest: str

    def to_json(self) -> str:
        return canonical_json(asdict(self))


@dataclass(frozen=True, slots=True)
class PriceRetrieval:
    bundle: PriceEvidenceBundle
    execution: RunExecution


_ADMITTED = tuple[EvidenceBundle, tuple[MemoryEntry, ...]]


def retrieve_prices(
    manifest: RunManifest,
    target: TargetVerification,
    request: TechnicalPriceRequest,
    *,
    clock: CLOCK = monotonic_ns,
) -> PriceRetrieval:
    """Read admitted evidence for one trusted security and session window."""
    if (
        type(request) is not TechnicalPriceRequest
        or type(target) is not TargetVerification
    ):
        raise ContractError(
            "typed Technical price request and target required"
        )
    step = ToolStep(Role.TECHNICAL, ToolId.CANONICAL_PRICES, request.window)
    admitted: list[_ADMITTED] = []

    execution = run_script(
        manifest,
        WorkflowScript(_bound_target(target), (step,), None),
        clock=clock,
        retrieval_observer=partial(_collect, admitted),
    )
    return PriceRetrieval(_assemble(execution, request, admitted), execution)


def _collect(
    admitted: list[_ADMITTED],
    _: ToolStep,
    evidence: EvidenceBundle | ErrorCode,
    entries: tuple[MemoryEntry, ...],
) -> None:
    if isinstance(evidence, EvidenceBundle):
        admitted.append((evidence, entries))


def _bound_target(target: TargetVerification) -> TargetVerification:
    if target.identity_status is IdentityStatus.VERIFIED and (
        target.security_id is None or target.identity_date is None
    ):
        return replace(target, identity_status=IdentityStatus.UNRESOLVED)
    return target


def _assemble(
    execution: RunExecution,
    request: TechnicalPriceRequest,
    admitted: list[_ADMITTED],
) -> PriceEvidenceBundle:
    manifest = execution.result.manifest
    error = execution.tool_error
    if (
        execution.result.stop_reason is StopReason.RETRIEVAL_ONLY
        and len(admitted) == 1
    ):
        try:
            return admitted_prices(
                manifest, execution.result.target, request, *admitted[0]
            )
        except ContractError:
            error = ErrorCode.MALFORMED_RESULT
    return _failed_bundle(execution, request, error)


def _failed_bundle(
    execution: RunExecution,
    request: TechnicalPriceRequest,
    error: ErrorCode | None,
) -> PriceEvidenceBundle:
    manifest = execution.result.manifest
    return _seal(
        PriceEvidenceBundle(
            bundle_scope(manifest),
            request,
            None,
            (),
            _failure(execution, error),
            error,
            "",
        )
    )


def admitted_prices(
    manifest: RunManifest,
    target: TargetVerification | None,
    request: TechnicalPriceRequest,
    evidence: EvidenceBundle,
    entries: tuple[MemoryEntry, ...],
) -> PriceEvidenceBundle:
    ordered = _reconcile(manifest, target, request, evidence, entries)
    status = CoverageStatus.COMPLETE
    if len(ordered) < request.minimum_sessions:
        status = CoverageStatus.INSUFFICIENT
    elif evidence.coverage.missing_sessions:
        status = CoverageStatus.PARTIAL
    return _seal(
        PriceEvidenceBundle(
            evidence.scope, request, evidence, ordered, status, None, ""
        )
    )


def _seal(bundle: PriceEvidenceBundle) -> PriceEvidenceBundle:
    return replace(bundle, digest=fingerprint(asdict(bundle)))


def _reconcile(
    manifest: RunManifest,
    target: TargetVerification | None,
    request: TechnicalPriceRequest,
    evidence: EvidenceBundle,
    entries: tuple[MemoryEntry, ...],
) -> tuple[MemoryEntry, ...]:
    _validate_target(manifest, target, evidence, request.window)
    if len(entries) > request.window.limit:
        raise ContractError("canonical price window exceeded its row limit")
    ordered = tuple(sorted(entries, key=_session))
    if set(evidence.evidence_ids) != {
        entry.reference.evidence_id for entry in ordered
    }:
        raise ContractError("canonical price evidence IDs disagree")
    for entry in ordered:
        _validate_entry(entry, evidence, manifest, request.window)
    _check_sessions(evidence, request.window, tuple(map(_session, ordered)))
    return ordered


def _validate_target(
    manifest: RunManifest,
    target: TargetVerification | None,
    evidence: EvidenceBundle,
    window: PriceArgs,
) -> None:
    scope = bundle_scope(manifest)
    if (
        evidence.scope != scope
        or evidence.tool is not ToolId.CANONICAL_PRICES
        or evidence.role is not Role.TECHNICAL
        or evidence.revision_id != window.revision_id
        or target is None
        or target.security_id is None
        or not _binding_matches(target, evidence)
        or (scope.cutoff is not None and window.end > scope.cutoff.date())
    ):
        raise ContractError("canonical price scope mismatch")


def _binding_matches(
    target: TargetVerification, evidence: EvidenceBundle
) -> bool:
    bound = evidence.target
    return (
        bound.security_id == target.security_id
        and (
            target.issuer_cik is None or bound.issuer_cik == target.issuer_cik
        )
        and bound.identity_date == target.identity_date
        and bool(bound.binding_id and bound.ticker and bound.exchange)
    )


def _validate_entry(
    entry: MemoryEntry,
    evidence: EvidenceBundle,
    manifest: RunManifest,
    window: PriceArgs,
) -> None:
    ref, source = entry.reference, entry.provenance
    if (
        entry.observation.kind is not ToolId.CANONICAL_PRICES
        or dict(entry.observation.fields).get("adjustment")
        != window.adjustment
        or ref.security_id != evidence.target.security_id
        or ref.issuer_cik != evidence.target.issuer_cik
        or not ref.is_admissible(manifest)
        or source.provider != "massive"
        or not source.binding_id
        or ref.revision_id != source.revision_id
        or (
            window.revision_id is not None
            and ref.revision_id != window.revision_id
        )
    ):
        raise ContractError("canonical price record outside admitted scope")


def _session(entry: MemoryEntry) -> date:
    session = dict(entry.observation.fields).get("session")
    if type(session) is not date:
        raise ContractError("typed trading session required")
    return session


def _check_sessions(
    evidence: EvidenceBundle,
    window: PriceArgs,
    seen: tuple[date, ...],
) -> None:
    expected = evidence.coverage.expected_sessions
    observed = set(seen)
    if (
        len(observed) != len(seen)
        or any(type(day) is not date for day in expected)
        or expected != tuple(sorted(set(expected)))
        or any(not window.start <= day <= window.end for day in expected)
        or not observed <= set(expected)
        or evidence.coverage.missing_sessions
        != tuple(day for day in expected if day not in observed)
    ):
        raise ContractError(
            "canonical price session coverage does not reconcile"
        )


def _failure(
    execution: RunExecution, error: ErrorCode | None
) -> CoverageStatus:
    if (
        error is ErrorCode.PIT_INELIGIBLE
        or execution.memory_error is MemoryCode.PIT_INELIGIBLE
    ):
        return CoverageStatus.PIT_INELIGIBLE
    if error in (
        ErrorCode.EVIDENCE_UNAVAILABLE,
        ErrorCode.REVISION_UNAVAILABLE,
    ):
        return CoverageStatus.INSUFFICIENT
    return CoverageStatus.BLOCKED
