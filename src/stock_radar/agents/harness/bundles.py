"""Immutable evidence contracts and the verified gateway handoff."""

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from stock_radar.agents.tools.contracts import (
    Limitation,
    PriceRow,
    Provenance,
    ReadTarget,
    ToolId,
    ToolResult,
    TOOL_ROW,
    fingerprint,
)
from stock_radar.agents.tools.gateway import GATEWAY_VERSION, GatewayReceipt
from stock_radar.ingestion.contracts.financial_fact import UNIT_PATTERN
from stock_radar.ingestion.persistence.financial_readback import (
    FilingRow,
    FinancialPeriodRow,
)

from .contracts import (
    ContractError,
    ResearchRunRequest,
    Role,
    RunManifest,
    validate_count,
    validate_digests,
    validate_ids,
)
from .evidence import EvidenceRef, IdentityStatus, PitStatus
from .state import RunState


class MemoryCode(StrEnum):
    INVALID_EVIDENCE = "invalid_evidence"
    RUN_SCOPE_MISMATCH = "run_scope_mismatch"
    TARGET_MISMATCH = "target_mismatch"
    MANIFEST_MISMATCH = "manifest_mismatch"
    ROLE_NOT_AUTHORIZED = "role_not_authorized"
    PIT_INELIGIBLE = "pit_ineligible"
    IDENTITY_UNRESOLVED = "identity_unresolved"
    REVISION_CONFLICT = "revision_conflict"
    EVIDENCE_CONFLICT = "evidence_conflict"
    CONTEXT_LIMIT_EXCEEDED = "context_limit_exceeded"
    MEMORY_LIMIT_EXCEEDED = "memory_limit_exceeded"
    MEMORY_CLOSED = "memory_closed"
    ARTIFACT_INVALID = "artifact_invalid"
    SERIALIZATION_FAILURE = "serialization_failure"


class MemoryError(ContractError):
    def __init__(self, code: MemoryCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class MemoryLimits:
    entries: int = 128
    observations_per_bundle: int = 100
    bundles: int = 32
    cache_entries: int = 32
    context_records: int = 64
    context_bytes: int = 32_768
    context_digests: int = 32
    artifact_bytes: int = 131_072
    cache_hits: int = 128

    def __post_init__(self) -> None:
        ceilings = (128, 100, 32, 32, 64, 32_768, 32, 131_072, 128)
        for value, ceiling in zip(
            asdict(self).values(), ceilings, strict=True
        ):
            validate_count(value, 1, ceiling)


@dataclass(frozen=True, slots=True)
class BundleScope:
    run_id: str
    dataset_manifest_id: str
    dataset_digest: str
    descriptive_only: bool
    cutoff: datetime | None


def bundle_scope(manifest: RunManifest) -> BundleScope:
    request = manifest.request
    cutoff = request.as_of if isinstance(request, ResearchRunRequest) else None
    return BundleScope(
        request.run_id,
        request.dataset_manifest_id,
        manifest.dataset_digest,
        cutoff is None,
        cutoff,
    )


OBSERVATION_VALUE = str | int | date | Decimal | None


@dataclass(frozen=True, slots=True)
class Observation:
    kind: ToolId
    fields: tuple[tuple[str, OBSERVATION_VALUE], ...]


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    reference: EvidenceRef
    provenance: Provenance
    observation: Observation


@dataclass(frozen=True, slots=True)
class Coverage:
    expected_sessions: tuple[date, ...]
    missing_sessions: tuple[date, ...]
    limitations: tuple[Limitation, ...]


@dataclass(frozen=True, slots=True)
class EvidenceBundle:
    scope: BundleScope
    target: ReadTarget
    tool: ToolId
    tool_version: str
    role: Role
    result_id: str
    revision_id: str | None
    evidence_ids: tuple[str, ...]
    coverage: Coverage
    bundle_id: str


@dataclass(frozen=True, slots=True)
class ContextPackage:
    scope: BundleScope
    target: ReadTarget
    role: Role
    entries: tuple[MemoryEntry, ...]
    coverage: tuple[tuple[str, Coverage], ...]
    limitations: tuple[Limitation, ...]
    context_id: str


_FACT_FIELDS = (
    "taxonomy",
    "concept",
    "canonical_metric",
    "value",
    "unit",
    "period_kind",
    "period_type",
    "period_start",
    "period_end",
    "filing_date",
    "fiscal_year",
    "fiscal_period",
    "observation_fy",
    "observation_fp",
    "fiscal_status",
    "filing_relation",
    "accession_number",
    "form_type",
)
_FILING_FIELDS = (
    "accession_number",
    "form_type",
    "filing_date",
    "report_date",
)
_PRICE_FIELDS = (
    "session",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "adjustment",
    "timestamp_ms",
)


def _view(row: TOOL_ROW, tool: ToolId, descriptive: bool) -> Observation:
    names: tuple[str, ...]
    if isinstance(row, FinancialPeriodRow) and tool is ToolId.FINANCIAL_FACTS:
        names = _FACT_FIELDS + (
            ("filing_observation_id",) if descriptive else ()
        )
    elif isinstance(row, FilingRow) and tool is ToolId.SEC_FILINGS:
        names = _FILING_FIELDS
    elif isinstance(row, PriceRow) and tool is ToolId.CANONICAL_PRICES:
        names = _PRICE_FIELDS
    else:
        raise MemoryError(MemoryCode.INVALID_EVIDENCE)
    return Observation(
        tool,
        tuple(
            (name, _value(getattr(row, name), unit=name == "unit"))
            for name in names
        ),
    )


def _value(
    value: OBSERVATION_VALUE, *, unit: bool = False
) -> OBSERVATION_VALUE:
    if isinstance(value, str):
        if unit and len(value) <= 128 and UNIT_PATTERN.fullmatch(value):
            return value
        validate_ids(value)
        return value
    if value is None or type(value) in (int, date):
        return value
    if isinstance(value, Decimal) and value.is_finite():
        return value
    raise MemoryError(MemoryCode.INVALID_EVIDENCE)


def _match_target(state: RunState, target: ReadTarget) -> None:
    basis = state.target
    if basis is None or basis.identity_status is not IdentityStatus.VERIFIED:
        raise MemoryError(MemoryCode.IDENTITY_UNRESOLVED)
    if target.security_id != basis.security_id or (
        basis.issuer_cik is not None and target.issuer_cik != basis.issuer_cik
    ):
        raise MemoryError(MemoryCode.TARGET_MISMATCH)
    if target.security_id is not None and (
        not target.binding_id
        or not target.ticker
        or not target.exchange
        or basis.identity_date is None
        or target.identity_date != basis.identity_date
    ):
        raise MemoryError(MemoryCode.IDENTITY_UNRESOLVED)
    for value in (target.ticker, target.exchange, target.binding_id):
        if value is not None:
            validate_ids(value)


def _check_row_ref(
    row: TOOL_ROW, prov: Provenance, target: ReadTarget
) -> None:
    if isinstance(row, PriceRow):
        if (
            row.security_id != target.security_id
            or row.ticker != target.ticker
        ):
            raise MemoryError(MemoryCode.TARGET_MISMATCH)
        if prov.provider != "massive" or not prov.binding_id:
            raise MemoryError(MemoryCode.INVALID_EVIDENCE)
        return
    if isinstance(row, FinancialPeriodRow) and row.security_id not in (
        None,
        target.security_id,
    ):
        raise MemoryError(MemoryCode.TARGET_MISMATCH)
    if isinstance(row, ReadTarget) or row.issuer_cik != target.issuer_cik:
        raise MemoryError(MemoryCode.TARGET_MISMATCH)
    _check_sec_ref(row, prov)


def _check_sec_ref(
    row: FilingRow | FinancialPeriodRow, prov: Provenance
) -> None:
    recorded = (
        row.observation_id,
        row.revision_id,
        row.raw_payload_id,
        row.pit_status,
        row.available_at,
    )
    source = (
        prov.observation_id,
        prov.revision_id,
        prov.raw_payload_id,
        prov.pit_status,
        prov.known_at,
    )
    if recorded != source or prov.provider != "sec_edgar":
        raise MemoryError(MemoryCode.INVALID_EVIDENCE)


def _validate_provenance(prov: Provenance) -> None:
    validate_ids(
        prov.provider,
        prov.observation_id,
        prov.revision_id,
        prov.raw_payload_id,
        prov.source_locator,
        prov.run_id,
        prov.request_id,
    )
    validate_digests(prov.sha256)
    validate_count(prov.attempt, 1)
    for value in (
        prov.source_record_key,
        prov.source_revision_fingerprint,
        prov.binding_id,
    ):
        if value is not None:
            validate_ids(value)
    _check_branch(prov.fact_branch)


def _check_branch(branch: tuple[str, str, str] | None) -> None:
    if branch is None:
        return
    if type(branch) is not tuple or len(branch) != 3:
        raise MemoryError(MemoryCode.INVALID_EVIDENCE)
    validate_ids(*branch[:2])
    _value(branch[2], unit=True)


def _reference(
    manifest: RunManifest, target: ReadTarget, prov: Provenance
) -> EvidenceRef:
    status = PitStatus(prov.pit_status.lower())
    scope = bundle_scope(manifest)
    _check_availability(status, scope, target, prov)
    ref = _make_reference(manifest, scope, target, prov, status)
    if not ref.is_admissible(manifest):
        raise MemoryError(MemoryCode.PIT_INELIGIBLE)
    return ref


def _check_availability(
    status: PitStatus, scope: BundleScope, target: ReadTarget, prov: Provenance
) -> None:
    if prov.known_at is not None and prov.known_at.utcoffset() != timedelta(0):
        raise MemoryError(MemoryCode.PIT_INELIGIBLE)
    if status is PitStatus.INVALID or (status is PitStatus.PIT_ELIGIBLE) != (
        prov.known_at is not None
    ):
        raise MemoryError(MemoryCode.PIT_INELIGIBLE)
    if scope.cutoff is not None and not target.binding_id:
        raise MemoryError(MemoryCode.IDENTITY_UNRESOLVED)


def _evidence_id(scope: BundleScope, prov: Provenance) -> str:
    return fingerprint(
        (
            asdict(scope),
            prov.provider,
            prov.observation_id,
            prov.revision_id,
            prov.raw_payload_id,
        )
    )


def _make_reference(
    manifest: RunManifest,
    scope: BundleScope,
    target: ReadTarget,
    prov: Provenance,
    status: PitStatus,
) -> EvidenceRef:
    return EvidenceRef(
        _evidence_id(scope, prov),
        prov.provider,
        prov.revision_id,
        prov.source_locator,
        scope.dataset_manifest_id,
        scope.dataset_digest,
        manifest.policy.policy_id,
        manifest.policy.version,
        target.security_id,
        target.issuer_cik,
        True,
        IdentityStatus.VERIFIED,
        status,
        prov.known_at,
        prov.raw_payload_id,
    )


def _entries(
    state: RunState, receipt: GatewayReceipt
) -> tuple[MemoryEntry, ...]:
    result = receipt.result
    data, target = result.data, result.target
    _match_target(state, target)
    if _identity_only(result, bundle_scope(state.manifest)):
        return ()
    if len(data.rows) != len(data.provenance):
        raise MemoryError(MemoryCode.INVALID_EVIDENCE)
    return tuple(
        _entry(state.manifest, receipt, row, ref)
        for row, ref in zip(data.rows, data.provenance, strict=True)
    )


def _identity_only(result: ToolResult, scope: BundleScope) -> bool:
    if (result.cutoff, result.descriptive_only) != (
        scope.cutoff,
        scope.descriptive_only,
    ):
        raise MemoryError(MemoryCode.PIT_INELIGIBLE)
    if result.tool_id is not ToolId.IDENTITY_PROVENANCE:
        return False
    if (
        scope.cutoff is not None
        or result.data.provenance
        or result.data.rows != (result.target,)
    ):
        raise MemoryError(MemoryCode.INVALID_EVIDENCE)
    return True


def _entry(
    manifest: RunManifest,
    receipt: GatewayReceipt,
    row: TOOL_ROW,
    prov: Provenance,
) -> MemoryEntry:
    result = receipt.result
    _validate_provenance(prov)
    _check_row_ref(row, prov, result.target)
    if (
        result.revision_id is not None
        and result.revision_id != prov.revision_id
    ):
        raise MemoryError(MemoryCode.REVISION_CONFLICT)
    _check_observation_date(row, manifest)
    ref = _reference(manifest, result.target, prov)
    return MemoryEntry(
        ref, prov, _view(row, result.tool_id, result.descriptive_only)
    )


def _check_observation_date(row: TOOL_ROW, manifest: RunManifest) -> None:
    cutoff = bundle_scope(manifest).cutoff
    if cutoff is None:
        return
    if isinstance(row, PriceRow):
        day = row.session
    elif isinstance(row, FinancialPeriodRow):
        day = max(row.filing_date, row.period_end)
    elif isinstance(row, FilingRow):
        day = row.filing_date
    else:
        raise MemoryError(MemoryCode.INVALID_EVIDENCE)
    if day > cutoff.date():
        raise MemoryError(MemoryCode.PIT_INELIGIBLE)


def assemble_bundle(
    state: RunState,
    receipt: GatewayReceipt,
    role: Role,
) -> tuple[EvidenceBundle, tuple[MemoryEntry, ...]]:
    result = receipt.result
    validate_digests(result.result_id)
    entries = _entries(state, receipt)
    ids = tuple(sorted(entry.reference.evidence_id for entry in entries))
    if len(ids) != len(set(ids)):
        raise MemoryError(MemoryCode.EVIDENCE_CONFLICT)
    return _bundle(bundle_scope(state.manifest), result, role, ids), entries


def _bundle(
    scope: BundleScope, result: ToolResult, role: Role, ids: tuple[str, ...]
) -> EvidenceBundle:
    coverage = _coverage(scope, result)
    bundle_id = fingerprint((asdict(scope), result.result_id, role))
    return EvidenceBundle(
        scope,
        result.target,
        result.tool_id,
        GATEWAY_VERSION,
        role,
        result.result_id,
        result.revision_id,
        ids,
        coverage,
        bundle_id,
    )


def _coverage(scope: BundleScope, result: ToolResult) -> Coverage:
    data = result.data
    limitations = set(data.limitations)
    if scope.descriptive_only:
        limitations.add(Limitation.DESCRIPTIVE_ONLY)
    return Coverage(
        data.expected_sessions,
        data.missing_sessions,
        tuple(sorted(limitations)),
    )
