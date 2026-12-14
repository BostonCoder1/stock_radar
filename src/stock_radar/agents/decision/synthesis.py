"""Deterministic preparation of specialist evidence for Decision."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import StrEnum

from stock_radar.agents.fundamental.interpretation import (
    PROMPT_ID as FUNDAMENTAL_PROMPT,
)
from stock_radar.agents.fundamental.metrics import CALCULATOR_VERSION
from stock_radar.agents.harness.artifacts import RunArtifact
from stock_radar.agents.harness.bundles import (
    BundleScope,
    Coverage,
    EvidenceBundle,
    MemoryLimits,
    bundle_scope,
)
from stock_radar.agents.harness.contracts import Role, RunManifest
from stock_radar.agents.harness.evidence import (
    AgentFinding,
    EvidenceRef,
    FindingStatus,
    IdentityStatus,
    PitStatus,
    TargetVerification,
)
from stock_radar.agents.harness.model import InferenceError
from stock_radar.agents.harness.orchestration import ModelStep, RunExecution
from stock_radar.agents.harness.state import (
    EventKind,
    Phase,
    RunResult,
    RunState,
    StopReason,
)
from stock_radar.agents.risk.contracts import (
    RiskAssessment,
    RiskRule,
    RiskStatus,
)
from stock_radar.agents.risk.findings import (
    VERSION as RISK_VERSION,
    RiskFinding,
)
from stock_radar.agents.risk.metrics import RiskMetricResult
from stock_radar.agents.sector_macro.analysis import (
    VERSION as CONTEXT_VERSION,
    SectorContextFeature,
)
from stock_radar.agents.sector_macro.interpretation import (
    PROMPT_ID as SECTOR_PROMPT,
    SectorMacroInterpretation,
)
from stock_radar.agents.sector_macro.output_validation import (
    ComparisonCitation,
)
from stock_radar.agents.sector_macro.retrieval import CategoryAvailability
from stock_radar.agents.technical.indicators import (
    VERSION as TECHNICAL_VERSION,
)
from stock_radar.agents.technical.interpretation import (
    PROMPT_ID as TECHNICAL_PROMPT,
)
from stock_radar.agents.tools.contracts import (
    Provenance,
    canonical_json,
    fingerprint,
)

VERSION = "6a-v1"
_ROLES = (Role.FUNDAMENTAL, Role.TECHNICAL, Role.SECTOR_MACRO, Role.RISK)
_MODELS = {
    Role.FUNDAMENTAL: (FUNDAMENTAL_PROMPT, CALCULATOR_VERSION),
    Role.TECHNICAL: (TECHNICAL_PROMPT, TECHNICAL_VERSION),
    Role.SECTOR_MACRO: (SECTOR_PROMPT, CONTEXT_VERSION),
}
_LIMITS = MemoryLimits()


class DecisionReadiness(StrEnum):
    READY = "ready"
    BLOCKED = "blocked"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    ERROR = "error"


class ReadinessReason(StrEnum):
    INVALID_SCOPE = "invalid_scope"
    INVALID_EVIDENCE = "invalid_evidence"
    REVISION_CONFLICT = "revision_conflict"
    CONTEXT_LIMIT = "context_limit"
    PERMISSION_DENIED = "permission_denied"
    ARCHIVE_ONLY = "archive_only"
    FUNDAMENTAL_UNAVAILABLE = "fundamental_unavailable"
    TECHNICAL_UNAVAILABLE = "technical_unavailable"
    SECTOR_MACRO_UNAVAILABLE = "sector_macro_unavailable"
    RISK_UNAVAILABLE = "risk_unavailable"
    RISK_VETO = "risk_veto"
    RISK_ERROR = "risk_error"


class _Rejected(ValueError):
    def __init__(self, reason: ReadinessReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SpecialistHandoff:
    role: Role
    execution: RunExecution
    risk: RiskFinding | None = None
    sector: SectorMacroInterpretation | None = None


@dataclass(frozen=True, slots=True)
class DecisionEvidenceRequest:
    approved_manifests: tuple[tuple[Role, RunManifest], ...]
    handoffs: tuple[SpecialistHandoff, ...]
    risk_policy_digest: str | None = None


@dataclass(frozen=True, slots=True)
class ComparisonEvidence:
    citation: ComparisonCitation
    feature: SectorContextFeature


@dataclass(frozen=True, slots=True)
class SpecialistEvidence:
    role: Role
    manifest: RunManifest
    execution_digest: str
    stop_reason: StopReason
    finding: AgentFinding | None
    references: tuple[EvidenceRef, ...]
    provenance: tuple[tuple[str, Provenance], ...]
    coverage: tuple[tuple[str, Coverage], ...]
    comparisons: tuple[ComparisonEvidence, ...] = ()
    categories: tuple[CategoryAvailability, ...] = ()


@dataclass(frozen=True, slots=True)
class DecisionEvidenceBundle:
    scope: BundleScope
    manifest_digest: str
    target: TargetVerification
    specialists: tuple[SpecialistEvidence, ...]
    risk_assessment: RiskAssessment | None
    risk_metrics: tuple[RiskMetricResult, ...]
    risk_finding_digest: str | None
    risk_provenance: tuple[tuple[str, Provenance], ...]
    version: str = VERSION
    digest: str = ""


@dataclass(frozen=True, slots=True)
class DecisionReadinessResult:
    status: DecisionReadiness
    reasons: tuple[ReadinessReason, ...]
    bundle: DecisionEvidenceBundle | None
    version: str = VERSION
    digest: str = ""

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def synthesize_decision_evidence(
    state: RunState, request: DecisionEvidenceRequest
) -> DecisionReadinessResult:
    try:
        bundle = _assemble(state, request)
        reasons = _reasons(bundle)
        result = DecisionReadinessResult(_status(reasons), reasons, bundle)
    except _Rejected as error:
        result = DecisionReadinessResult(
            DecisionReadiness.ERROR, (error.reason,), None
        )
    return replace(result, digest=fingerprint(asdict(result)))


def _assemble(
    state: RunState, request: DecisionEvidenceRequest
) -> DecisionEvidenceBundle:
    target = _target(state)
    handoffs = _approved(state, request)
    rows = tuple(_specialist(state, target, handoff) for handoff in handoffs)
    risk = _risk(state, rows, handoffs, request.risk_policy_digest)
    bundle = DecisionEvidenceBundle(
        bundle_scope(state.manifest),
        fingerprint(asdict(state.manifest)),
        target,
        rows,
        risk.assessment if risk else None,
        risk.metrics.metrics if risk else (),
        risk.digest if risk else None,
        _risk_provenance(risk),
    )
    return _bounded_bundle(bundle)


def _bounded_bundle(bundle: DecisionEvidenceBundle) -> DecisionEvidenceBundle:
    _check_references(bundle)
    bundle = replace(bundle, digest=fingerprint(asdict(bundle)))
    if (
        len(canonical_json(asdict(bundle)).encode("utf-8"))
        > _LIMITS.artifact_bytes
    ):
        raise _Rejected(ReadinessReason.CONTEXT_LIMIT)
    return bundle


def _target(state: RunState) -> TargetVerification:
    if (
        type(state) is not RunState
        or state.phase is not Phase.RUNNING
        or state.active is not None
    ):
        raise _Rejected(ReadinessReason.INVALID_SCOPE)
    if Role.DECISION not in state.policy.allowed_roles:
        raise _Rejected(ReadinessReason.PERMISSION_DENIED)
    if (
        state.target is None
        or state.target.identity_status is not IdentityStatus.VERIFIED
    ):
        raise _Rejected(ReadinessReason.INVALID_SCOPE)
    return state.target


def _approved(
    state: RunState, request: DecisionEvidenceRequest
) -> tuple[SpecialistHandoff, ...]:
    if (
        type(request) is not DecisionEvidenceRequest
        or type(request.handoffs) is not tuple
        or len(request.handoffs) > len(_ROLES)
        or type(request.approved_manifests) is not tuple
        or len(request.approved_manifests) > len(_ROLES)
    ):
        raise _Rejected(ReadinessReason.INVALID_SCOPE)
    approved = _manifest_map(state, request.approved_manifests)
    selected = {}
    for handoff in request.handoffs:
        _authorize_handoff(handoff, approved)
        if handoff.role in selected:
            raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
        selected[handoff.role] = handoff
    return tuple(selected[role] for role in _ROLES if role in selected)


def _manifest_map(
    state: RunState, approvals: tuple[tuple[Role, RunManifest], ...]
) -> dict[Role, RunManifest]:
    manifests: dict[Role, RunManifest] = {}
    for approval in approvals:
        if type(approval) is not tuple or len(approval) != 2:
            raise _Rejected(ReadinessReason.INVALID_SCOPE)
        role, manifest = approval
        if type(role) is not Role or type(manifest) is not RunManifest:
            raise _Rejected(ReadinessReason.INVALID_SCOPE)
        if (
            role not in _ROLES
            or role in manifests
            or role not in manifest.policy.allowed_roles
        ):
            raise _Rejected(ReadinessReason.PERMISSION_DENIED)
        _check_manifest(state.manifest, manifest, role)
        manifests[role] = manifest
    return manifests


def _check_manifest(
    current: RunManifest, source: RunManifest, role: Role
) -> None:
    if not _same_scope(current, source):
        raise _Rejected(ReadinessReason.INVALID_SCOPE)
    if role in _MODELS and _MODELS[role] != (
        source.prompt_id,
        source.calculator_version,
    ):
        raise _Rejected(ReadinessReason.INVALID_SCOPE)


def _same_scope(current: RunManifest, other: RunManifest) -> bool:
    return (
        current.request
        == replace(other.request, run_id=current.request.run_id)
        and current.dataset_digest == other.dataset_digest
        and current.strategy_digest == other.strategy_digest
        and current.schema_version == other.schema_version
        and current.code_version == other.code_version
        and current.policy.policy_id == other.policy.policy_id
        and current.policy.version == other.policy.version
    )


def _authorize_handoff(
    handoff: SpecialistHandoff, approved: dict[Role, RunManifest]
) -> None:
    if (
        type(handoff) is not SpecialistHandoff
        or type(handoff.role) is not Role
        or type(handoff.execution) is not RunExecution
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    if approved.get(handoff.role) != handoff.execution.result.manifest:
        raise _Rejected(ReadinessReason.INVALID_SCOPE)
    if handoff.risk is not None and (
        handoff.role is not Role.RISK or type(handoff.risk) is not RiskFinding
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    if handoff.sector is not None and (
        handoff.role is not Role.SECTOR_MACRO
        or type(handoff.sector) is not SectorMacroInterpretation
        or handoff.sector.execution != handoff.execution
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)


def _specialist(
    state: RunState, target: TargetVerification, handoff: SpecialistHandoff
) -> SpecialistEvidence:
    execution = handoff.execution
    result = execution.result
    _check_result(result, target)
    finding = _completed_finding(result, handoff.role)
    refs = _registered_citations(result, finding)
    artifact = _artifact(execution, finding)
    provenance, coverage = _lineage(artifact, handoff.role, refs)
    comparisons, categories, sources = _comparisons(state, handoff, refs)
    refs += tuple(ref for ref, _ in sources)
    provenance += tuple((ref.evidence_id, source) for ref, source in sources)
    evidence = _SpecialistLineage(
        refs, provenance, coverage, comparisons, categories
    )
    return _specialist_record(handoff, finding, evidence)


@dataclass(frozen=True, slots=True)
class _SpecialistLineage:
    refs: tuple[EvidenceRef, ...]
    provenance: tuple[tuple[str, Provenance], ...]
    coverage: tuple[tuple[str, Coverage], ...]
    comparisons: tuple[ComparisonEvidence, ...]
    categories: tuple[CategoryAvailability, ...]


def _specialist_record(
    handoff: SpecialistHandoff,
    finding: AgentFinding | None,
    data: _SpecialistLineage,
) -> SpecialistEvidence:
    execution = handoff.execution
    return SpecialistEvidence(
        handoff.role,
        execution.result.manifest,
        execution.digest,
        execution.result.stop_reason,
        finding,
        data.refs,
        data.provenance,
        data.coverage,
        data.comparisons,
        data.categories,
    )


def _check_result(result: RunResult, target: TargetVerification) -> None:
    if (
        type(result) is not RunResult
        or result.target != target
        or result.status is not Phase.ABSTAIN
        or result.proposal is not None
    ):
        raise _Rejected(ReadinessReason.INVALID_SCOPE)


def _completed_finding(result: RunResult, role: Role) -> AgentFinding | None:
    if not result.findings:
        return None
    if (
        len(result.findings) != 1
        or result.stop_reason is not StopReason.RETRIEVAL_ONLY
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    finding = result.findings[0]
    if (
        finding.role is not role
        or finding.as_of != bundle_scope(result.manifest).cutoff
        or finding.score is not None
        or finding.signal is not None
        or finding.status is FindingStatus.AVAILABLE
        and not finding.evidence_ids
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    if not _completed(result, finding):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    return finding


def _completed(result: RunResult, finding: AgentFinding) -> bool:
    return any(
        event.kind is EventKind.COMPLETE
        and event.role is finding.role
        and event.operation_id == f"{finding.role.value}.interpretation"
        and event.reference_ids == finding.evidence_ids
        for event in result.trace
    )


def _registered_citations(
    result: RunResult, finding: AgentFinding | None
) -> tuple[EvidenceRef, ...]:
    registered = {ref.evidence_id: ref for ref in result.references}
    if len(registered) != len(result.references):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    ids = finding.evidence_ids if finding else ()
    refs = []
    for key in sorted(ids):
        ref = registered.get(key)
        if ref is None or not ref.is_admissible(result.manifest):
            raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
        target = result.target
        if (
            target is None
            or ref.security_id not in (None, target.security_id)
            or ref.issuer_cik != target.issuer_cik
        ):
            raise _Rejected(ReadinessReason.INVALID_SCOPE)
        refs.append(ref)
    return tuple(refs)


def _artifact(
    execution: RunExecution, finding: AgentFinding | None
) -> RunArtifact | None:
    artifact, result = execution.artifact, execution.result
    if artifact is None:
        if finding is not None:
            raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
        return None
    if (
        artifact.manifest_digest != fingerprint(asdict(result.manifest))
        or artifact.scope != bundle_scope(result.manifest)
        or artifact.preflight_target != result.target
        or (artifact.status, artifact.reason)
        != (result.status, result.stop_reason)
        or artifact.artifact_id != execution.digest
        or artifact.artifact_id
        != fingerprint(asdict(replace(artifact, artifact_id="")))
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    return artifact


def _lineage(
    artifact: RunArtifact | None, role: Role, refs: tuple[EvidenceRef, ...]
) -> tuple[
    tuple[tuple[str, Provenance], ...], tuple[tuple[str, Coverage], ...]
]:
    if artifact is None:
        return (), ()
    ids = {ref.evidence_id for ref in refs}
    bundles = _relevant_bundles(artifact, role, ids)
    sources = dict(artifact.sources)
    if len(sources) != len(artifact.sources):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    claimed = {key for row in bundles for key in row.evidence_ids}
    if role in (Role.FUNDAMENTAL, Role.TECHNICAL) and not ids <= claimed:
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    provenance = tuple(
        (ref.evidence_id, _source(ref, sources))
        for ref in refs
        if ref.evidence_id in claimed
    )
    return provenance, tuple((row.bundle_id, row.coverage) for row in bundles)


def _relevant_bundles(
    artifact: RunArtifact, role: Role, ids: set[str]
) -> tuple[EvidenceBundle, ...]:
    return tuple(
        row
        for row in artifact.bundles
        if row.role is role
        or role is Role.RISK
        and ids.intersection(row.evidence_ids)
    )


def _source(ref: EvidenceRef, sources: dict[str, Provenance]) -> Provenance:
    source = sources.get(ref.evidence_id)
    if source is None or (
        source.provider,
        source.revision_id,
        source.source_locator,
        source.raw_payload_id,
        source.known_at,
    ) != (
        ref.source_id,
        ref.revision_id,
        ref.record_locator,
        ref.raw_payload_id,
        ref.known_at,
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    return source


_LINEAGE = tuple[tuple[EvidenceRef, Provenance], ...]


def _comparisons(
    state: RunState, handoff: SpecialistHandoff, refs: tuple[EvidenceRef, ...]
) -> tuple[
    tuple[ComparisonEvidence, ...], tuple[CategoryAvailability, ...], _LINEAGE
]:
    sector = handoff.sector
    if sector is None:
        if handoff.role is Role.SECTOR_MACRO and refs:
            raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
        return (), (), ()
    context = sector.context
    if context.digest != fingerprint(asdict(replace(context, digest=""))) or (
        refs and context.digest not in handoff.execution.context_ids
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    rows = _selected_comparisons(sector, refs)
    sources = _comparison_sources(state, sector, rows)
    return rows, context.categories, sources


def _selected_comparisons(
    sector: SectorMacroInterpretation, refs: tuple[EvidenceRef, ...]
) -> tuple[ComparisonEvidence, ...]:
    citations = {row.reference.evidence_id: row for row in sector.citations}
    if len(citations) != len(sector.citations):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    result = []
    for ref in refs:
        citation = citations.get(ref.evidence_id)
        if citation is None or citation.reference != ref:
            raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
        item = _comparison_feature(sector, ref.record_locator)
        _check_comparison(sector, citation, item)
        result.append(ComparisonEvidence(citation, item))
    return tuple(result)


def _comparison_feature(
    sector: SectorMacroInterpretation, locator: str
) -> SectorContextFeature:
    for item in sector.context.features:
        if item.feature.value == locator:
            return item
    raise _Rejected(ReadinessReason.INVALID_EVIDENCE)


def _check_comparison(
    sector: SectorMacroInterpretation,
    citation: ComparisonCitation,
    item: SectorContextFeature,
) -> None:
    scope = bundle_scope(sector.execution.result.manifest)
    ref = citation.reference
    if (
        ref.source_id != "sector_context"
        or ref.revision_id != sector.context.digest
        or ref.evidence_id
        != fingerprint((asdict(scope), sector.context.digest, item.feature))
        or item.value is None
        or item.target is None
        or item.proxy is None
        or item.target.evidence_ids != citation.target_ids
        or item.proxy.evidence_ids != citation.proxy_ids
        or (ref.pit_status, ref.known_at) != (item.pit_status, item.known_at)
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)


def _comparison_sources(
    state: RunState,
    sector: SectorMacroInterpretation,
    rows: tuple[ComparisonEvidence, ...],
) -> _LINEAGE:
    sources = {
        entry.reference.evidence_id: entry for entry in sector.context.sources
    }
    ids = {
        key
        for row in rows
        for key in (*row.citation.target_ids, *row.citation.proxy_ids)
    }
    if not ids <= sources.keys() or len(sources) != len(
        sector.context.sources
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    provenance = {key: sources[key].provenance for key in ids}
    refs = tuple(sources[key].reference for key in sorted(ids))
    for ref in refs:
        _check_availability(ref, bundle_scope(state.manifest))
    return tuple((ref, _source(ref, provenance)) for ref in refs)


def _check_availability(ref: EvidenceRef, scope: BundleScope) -> None:
    if (
        not ref.revision_verified
        or ref.pit_status is PitStatus.INVALID
        or (ref.dataset_manifest_id, ref.dataset_digest)
        != (scope.dataset_manifest_id, scope.dataset_digest)
        or scope.cutoff is not None
        and not _historical(ref, scope.cutoff)
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)


def _historical(ref: EvidenceRef, cutoff: datetime) -> bool:
    return (
        ref.identity_status is IdentityStatus.VERIFIED
        and ref.pit_status is PitStatus.PIT_ELIGIBLE
        and ref.known_at is not None
        and ref.known_at <= cutoff
    )


def _risk(
    state: RunState,
    rows: tuple[SpecialistEvidence, ...],
    handoffs: tuple[SpecialistHandoff, ...],
    policy_digest: str | None,
) -> RiskFinding | None:
    handoff = next((row for row in handoffs if row.role is Role.RISK), None)
    if handoff is None:
        return None
    row = next(row for row in rows if row.role is Role.RISK)
    risk = handoff.risk
    if risk is None and row.finding is None:
        return None
    if risk is None or row.finding is None:
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    _check_risk_binding(handoff, row, risk, policy_digest)
    _check_risk_status(state, risk)
    return risk


def _check_risk_binding(
    handoff: SpecialistHandoff,
    row: SpecialistEvidence,
    risk: RiskFinding,
    policy_digest: str | None,
) -> None:
    manifest_digest = fingerprint(asdict(row.manifest))
    if (
        risk.version != RISK_VERSION
        or risk.finding != row.finding
        or risk.manifest_digest != manifest_digest
        or risk.target != handoff.execution.result.target
        or risk.metrics.scope != bundle_scope(row.manifest)
        or risk.policy_digest != policy_digest
        or set(risk.citations) != set(row.references)
        or risk.digest not in handoff.execution.context_ids
        or risk.digest != fingerprint(asdict(replace(risk, digest="")))
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)


def _check_risk_status(state: RunState, risk: RiskFinding) -> None:
    assessment = risk.assessment
    if assessment.status not in (RiskStatus.PASS, RiskStatus.VETO):
        return
    certificate = assessment.certification
    if (
        bundle_scope(state.manifest).descriptive_only
        or certificate is None
        or certificate.run_id != assessment.run_id
        or certificate.manifest_digest != risk.manifest_digest
        or certificate.policy_digest != risk.policy_digest
    ):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    if assessment.status is RiskStatus.PASS and not _verified_pass(risk):
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    if assessment.status is RiskStatus.VETO and not assessment.violations:
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)


def _verified_pass(risk: RiskFinding) -> bool:
    assessment = risk.assessment
    return (
        not assessment.violations
        and not assessment.not_evaluable
        and set(assessment.checks) == set(RiskRule)
    )


def _check_references(bundle: DecisionEvidenceBundle) -> None:
    refs: dict[str, EvidenceRef] = {}
    provenance = _reference_provenance(bundle)
    revisions: dict[tuple[str, str], tuple[str, str]] = {}
    locators: dict[tuple[str, str], list[tuple[str, str | None, str]]] = {}
    groups = (
        *(row.references for row in bundle.specialists),
        *(metric.evidence for metric in bundle.risk_metrics),
    )
    for group in groups:
        for ref in group:
            _check_availability(ref, bundle.scope)
            if refs.setdefault(ref.evidence_id, ref) != ref:
                raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
            source = provenance.get(ref.evidence_id)
            if source is not None:
                _source(ref, provenance)
            _check_record_revision(ref, source, revisions, locators)
    if len(refs) > _LIMITS.context_records:
        raise _Rejected(ReadinessReason.CONTEXT_LIMIT)


def _reference_provenance(
    bundle: DecisionEvidenceBundle,
) -> dict[str, Provenance]:
    entries = (
        tuple(entry for row in bundle.specialists for entry in row.provenance)
        + bundle.risk_provenance
    )
    sources: dict[str, Provenance] = {}
    for evidence_id, source in entries:
        if evidence_id in sources and sources[evidence_id] != source:
            raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
        sources[evidence_id] = source
    return sources


def _check_record_revision(
    ref: EvidenceRef,
    source: Provenance | None,
    revisions: dict[tuple[str, str], tuple[str, str]],
    locators: dict[tuple[str, str], list[tuple[str, str | None, str]]],
) -> None:
    record_key = source.source_record_key if source is not None else None
    if source is not None and record_key:
        _check_stable_revision(ref, source, record_key, revisions)
    locator = (ref.source_id, ref.record_locator)
    _check_ambiguous_locator(ref, record_key, locators.setdefault(locator, []))
    locators[locator].append((ref.evidence_id, record_key, ref.revision_id))


def _check_stable_revision(
    ref: EvidenceRef,
    source: Provenance,
    record_key: str,
    revisions: dict[tuple[str, str], tuple[str, str]],
) -> None:
    fingerprint_value = source.source_revision_fingerprint
    if not fingerprint_value:
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)
    key = (source.provider, record_key)
    current = (ref.revision_id, fingerprint_value)
    previous = revisions.setdefault(key, current)
    if previous[0] != current[0]:
        raise _Rejected(ReadinessReason.REVISION_CONFLICT)
    if previous[1] != current[1]:
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)


def _check_ambiguous_locator(
    ref: EvidenceRef,
    record_key: str | None,
    previous: list[tuple[str, str | None, str]],
) -> None:
    for evidence_id, prior_key, revision_id in previous:
        if evidence_id == ref.evidence_id:
            continue
        if prior_key is not None and record_key is not None:
            continue
        if revision_id != ref.revision_id:
            raise _Rejected(ReadinessReason.REVISION_CONFLICT)
        raise _Rejected(ReadinessReason.INVALID_EVIDENCE)


def bundle_reference_problem(
    bundle: DecisionEvidenceBundle,
) -> ReadinessReason | None:
    """Check the same source, revision and PIT rules on an accepted bundle."""
    try:
        _check_references(bundle)
    except _Rejected as error:
        return error.reason
    return None


def _risk_provenance(
    risk: RiskFinding | None,
) -> tuple[tuple[str, Provenance], ...]:
    if risk is None:
        return ()
    sources = {
        entry.reference.evidence_id: entry.provenance
        for entry in risk.metrics.sources
    }
    return tuple(
        sorted(
            {
                ref.evidence_id: _source(ref, sources)
                for metric in risk.metrics.metrics
                for ref in metric.evidence
                if ref.evidence_id in sources
            }.items()
        )
    )


def _reasons(bundle: DecisionEvidenceBundle) -> tuple[ReadinessReason, ...]:
    available = {
        row.role
        for row in bundle.specialists
        if row.finding is not None
        and row.finding.status is FindingStatus.AVAILABLE
    }
    reasons = set()
    for role, reason in (
        (Role.FUNDAMENTAL, ReadinessReason.FUNDAMENTAL_UNAVAILABLE),
        (Role.TECHNICAL, ReadinessReason.TECHNICAL_UNAVAILABLE),
        (Role.SECTOR_MACRO, ReadinessReason.SECTOR_MACRO_UNAVAILABLE),
    ):
        if role not in available:
            reasons.add(reason)
    if bundle.scope.descriptive_only:
        reasons.add(ReadinessReason.ARCHIVE_ONLY)
    status = bundle.risk_assessment.status if bundle.risk_assessment else None
    if status is not RiskStatus.PASS:
        reasons.add(_risk_reason(status))
    return tuple(sorted(reasons))


def _risk_reason(status: RiskStatus | None) -> ReadinessReason:
    if status is RiskStatus.VETO:
        return ReadinessReason.RISK_VETO
    if status is RiskStatus.ERROR:
        return ReadinessReason.RISK_ERROR
    return ReadinessReason.RISK_UNAVAILABLE


def _status(reasons: tuple[ReadinessReason, ...]) -> DecisionReadiness:
    if ReadinessReason.RISK_ERROR in reasons:
        return DecisionReadiness.ERROR
    if (
        ReadinessReason.RISK_VETO in reasons
        or ReadinessReason.ARCHIVE_ONLY in reasons
    ):
        return DecisionReadiness.BLOCKED
    if set(reasons) - {ReadinessReason.SECTOR_MACRO_UNAVAILABLE}:
        return DecisionReadiness.INSUFFICIENT_EVIDENCE
    return DecisionReadiness.READY


def prepare_decision_evidence(
    state: RunState, request: DecisionEvidenceRequest
) -> tuple[DecisionReadinessResult, ModelStep]:
    """Prepare a status-only, zero-token handoff for the existing 1D graph."""
    result = synthesize_decision_evidence(state, request)
    if result.bundle is None:
        reason = (
            StopReason.PERMISSION_DENIED
            if ReadinessReason.PERMISSION_DENIED in result.reasons
            else StopReason.INVALID_EVIDENCE
        )
        raise InferenceError(reason)
    finding = _summary(result)

    def invoke(timeout: int) -> AgentFinding:
        return finding

    return result, ModelStep(
        result.bundle.digest,
        (),
        0,
        state.policy.call_timeout_ms,
        invoke,
        Role.DECISION,
    )


def _summary(result: DecisionReadinessResult) -> AgentFinding:
    assert result.bundle is not None
    status = {
        DecisionReadiness.READY: FindingStatus.AVAILABLE,
        DecisionReadiness.INSUFFICIENT_EVIDENCE: FindingStatus.UNAVAILABLE,
        DecisionReadiness.BLOCKED: FindingStatus.BLOCKED,
        DecisionReadiness.ERROR: FindingStatus.BLOCKED,
    }[result.status]
    return AgentFinding(
        Role.DECISION,
        status,
        (),
        tuple(reason.value for reason in result.reasons),
        f"Evidence readiness: {result.status.value}.",
        result.bundle.scope.cutoff,
    )
