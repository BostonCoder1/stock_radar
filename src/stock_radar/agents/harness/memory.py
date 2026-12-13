"""Run-scoped evidence admission, bounded reuse and role-specific context."""

from dataclasses import asdict, replace

from stock_radar.agents.tools.contracts import (
    TOOL_ARGS,
    ToolId,
    canonical_json,
    fingerprint,
    operation_id,
)
from stock_radar.agents.tools.gateway import (
    GATEWAY_VERSION,
    GatewayReceipt,
    ToolGateway,
)

from .artifacts import CacheHit, RunArtifact, build_artifact
from .bundles import (
    ContextPackage,
    EvidenceBundle,
    MemoryCode,
    MemoryEntry,
    MemoryError,
    MemoryLimits,
    assemble_bundle,
    bundle_scope,
)
from .contracts import ContractError, Role, validate_digests, validate_id_tuple
from .evidence import EvidenceRef, IdentityStatus, PitStatus
from .state import EventKind, Phase, RunState


class WithinRunMemory:
    """One trusted controller owns mutation of one instance per run."""

    def __init__(
        self,
        state: RunState,
        gateway: ToolGateway,
        limits: MemoryLimits = MemoryLimits(),
    ) -> None:
        if state.phase is not Phase.RUNNING or state.target is None:
            raise MemoryError(MemoryCode.RUN_SCOPE_MISMATCH)
        self._manifest = state.manifest
        self._started_ns = state.started_ns
        self._target = state.target
        self._trace = state.trace
        self._gateway = gateway
        self._limits = limits
        self._bundles: dict[str, EvidenceBundle] = {}
        self._entries: dict[str, MemoryEntry] = {}
        self._observations: dict[str, str] = {}
        self._cache: dict[str, str] = {}
        self._hits: list[CacheHit] = []
        self._contexts: set[str] = set()
        self._closed = False
        self._frozen = False

    def admit(
        self, state: RunState, receipt: GatewayReceipt
    ) -> EvidenceBundle:
        self._check_state(state, mutable=True)
        role = self._receipt_role(state, receipt)
        if receipt.result.count > self._limits.observations_per_bundle:
            raise MemoryError(MemoryCode.MEMORY_LIMIT_EXCEEDED)
        try:
            bundle, entries = assemble_bundle(state, receipt, role)
            key = _cache_key(
                state, role, receipt.result.tool_id, receipt.arguments
            )
        except MemoryError:
            raise
        except (ValueError, TypeError, AttributeError) as error:
            raise MemoryError(MemoryCode.INVALID_EVIDENCE) from error
        _check_registered(state, entries)
        return self._store(state, bundle, entries, key)

    def _receipt_role(self, state: RunState, receipt: GatewayReceipt) -> Role:
        if not self._gateway.issued(receipt):
            raise MemoryError(MemoryCode.INVALID_EVIDENCE)
        if receipt.manifest != state.manifest:
            raise MemoryError(MemoryCode.MANIFEST_MISMATCH)
        if receipt.started_ns != state.started_ns:
            raise MemoryError(MemoryCode.RUN_SCOPE_MISMATCH)
        dispatch = receipt.dispatch
        if dispatch.run_id != state.request.run_id:
            raise MemoryError(MemoryCode.RUN_SCOPE_MISMATCH)
        if not _completed(state, receipt):
            raise MemoryError(MemoryCode.INVALID_EVIDENCE)
        return self._role(state, dispatch.role)

    def _store(
        self,
        state: RunState,
        bundle: EvidenceBundle,
        entries: tuple[MemoryEntry, ...],
        key: str,
    ) -> EvidenceBundle:
        previous = self._bundles.get(bundle.bundle_id)
        if previous is not None and previous != bundle:
            raise MemoryError(MemoryCode.EVIDENCE_CONFLICT)
        if any(
            item.target != bundle.target for item in self._bundles.values()
        ):
            raise MemoryError(MemoryCode.TARGET_MISMATCH)
        additions, observations = self._new_entries(entries)
        if self._cache.get(key, bundle.bundle_id) != bundle.bundle_id:
            raise MemoryError(MemoryCode.EVIDENCE_CONFLICT)
        self._capacity(bundle.bundle_id, key, len(additions))
        self._entries.update(additions)
        self._observations.update(observations)
        self._cache[key] = bundle.bundle_id
        self._trace = state.trace
        return self._bundles.setdefault(bundle.bundle_id, bundle)

    def _new_entries(
        self,
        entries: tuple[MemoryEntry, ...],
    ) -> tuple[dict[str, MemoryEntry], dict[str, str]]:
        additions: dict[str, MemoryEntry] = {}
        observations: dict[str, str] = {}
        for entry in entries:
            key = entry.reference.evidence_id
            observation = entry.provenance.observation_id
            prior = observations.get(
                observation, self._observations.get(observation, key)
            )
            if prior != key:
                raise MemoryError(MemoryCode.REVISION_CONFLICT)
            saved = self._entries.get(key, additions.get(key))
            if saved is not None and saved != entry:
                raise MemoryError(MemoryCode.EVIDENCE_CONFLICT)
            if saved is None:
                additions[key] = entry
                observations[observation] = key
        return additions, observations

    def _capacity(self, bundle_id: str, key: str, new_entries: int) -> None:
        if (
            len(self._entries) + new_entries > self._limits.entries
            or len(self._bundles) + (bundle_id not in self._bundles)
            > self._limits.bundles
            or len(self._cache) + (key not in self._cache)
            > self._limits.cache_entries
        ):
            raise MemoryError(MemoryCode.MEMORY_LIMIT_EXCEEDED)

    def bundle(
        self, state: RunState, role: Role, bundle_id: str
    ) -> EvidenceBundle:
        self._check_state(state)
        self._role(state, role)
        result = self._bundles.get(bundle_id)
        if result is None or result.role is not role:
            raise MemoryError(MemoryCode.ROLE_NOT_AUTHORIZED)
        return result

    def entries(
        self, state: RunState, role: Role, bundle_id: str
    ) -> tuple[MemoryEntry, ...]:
        bundle = self.bundle(state, role, bundle_id)
        return tuple(self._entries[key] for key in bundle.evidence_ids)

    def reuse(
        self,
        state: RunState,
        dispatch_id: str,
        tool: ToolId,
        args: TOOL_ARGS,
    ) -> EvidenceBundle | None:
        self._check_state(state, mutable=True)
        active = state.active
        if active is None or active.dispatch.event_id != dispatch_id:
            raise MemoryError(MemoryCode.INVALID_EVIDENCE)
        operation = active.dispatch
        role = self._role(state, operation.role)
        _validate_reuse(operation.tool_id, operation.operation_id, tool, args)
        key = _cache_key(state, role, tool, args)
        bundle_id = self._cache.get(key)
        if bundle_id is None:
            return None
        return self._claim_hit(state, dispatch_id, tool, args, key, bundle_id)

    def _claim_hit(
        self,
        state: RunState,
        dispatch_id: str,
        tool: ToolId,
        args: TOOL_ARGS,
        key: str,
        bundle_id: str,
    ) -> EvidenceBundle:
        if len(self._hits) >= min(
            self._limits.cache_hits, state.policy.max_tool_calls
        ):
            raise MemoryError(MemoryCode.MEMORY_LIMIT_EXCEEDED)
        if (
            self._gateway.claim_reuse(state, dispatch_id, tool, args)
            is not None
        ):
            raise MemoryError(MemoryCode.ROLE_NOT_AUTHORIZED)
        bundle = self._bundles[bundle_id]
        self._hits.append(
            CacheHit(dispatch_id, key, bundle_id, bundle.result_id)
        )
        self._trace = state.trace
        return bundle

    def context(
        self,
        state: RunState,
        role: Role,
        bundle_ids: tuple[str, ...],
    ) -> ContextPackage:
        self._check_state(state, mutable=True)
        self._role(state, role)
        _selection(bundle_ids, self._limits.bundles)
        bundles = tuple(
            self.bundle(state, role, key) for key in sorted(bundle_ids)
        )
        ids = sorted(
            {key for bundle in bundles for key in bundle.evidence_ids}
        )
        if len(ids) > self._limits.context_records:
            raise MemoryError(MemoryCode.CONTEXT_LIMIT_EXCEEDED)
        entries = tuple(self._entries[key] for key in ids)
        _check_registered(state, entries)
        _check_revisions(entries)
        data = _context(state, role, bundles, entries)
        self._record_context(state, data)
        return data

    def record_derived_context(
        self,
        state: RunState,
        role: Role,
        context_id: str,
        refs: tuple[EvidenceRef, ...],
    ) -> None:
        self._check_state(state, mutable=True)
        source_id, limit = _derived_context_policy(self._role(state, role))
        validate_digests(context_id)
        _selection(tuple(ref.evidence_id for ref in refs), limit)
        if any(
            not _derived_reference(state, context_id, ref, source_id)
            for ref in refs
        ):
            raise MemoryError(MemoryCode.INVALID_EVIDENCE)
        self._remember_context(state, context_id)

    def record_generalist_context(
        self, state: RunState, context_id: str, refs: tuple[EvidenceRef, ...]
    ) -> None:
        self._check_state(state, mutable=True)
        self._role(state, Role.GENERALIST)
        validate_digests(context_id)
        _selection(
            tuple(ref.evidence_id for ref in refs),
            self._limits.context_records,
        )
        if not set(refs) <= set(state.references) or any(
            not ref.is_admissible(state.manifest) for ref in refs
        ):
            raise MemoryError(MemoryCode.INVALID_EVIDENCE)
        self._remember_context(state, context_id)

    def _record_context(self, state: RunState, data: ContextPackage) -> None:
        if _size(data) > self._limits.context_bytes:
            raise MemoryError(MemoryCode.CONTEXT_LIMIT_EXCEEDED)
        self._remember_context(state, data.context_id)

    def _remember_context(self, state: RunState, context_id: str) -> None:
        if len(self._contexts | {context_id}) > self._limits.context_digests:
            raise MemoryError(MemoryCode.MEMORY_LIMIT_EXCEEDED)
        self._contexts.add(context_id)
        self._trace = state.trace

    def _role(self, state: RunState, role: Role | None) -> Role:
        if (
            not isinstance(role, Role)
            or role not in state.policy.allowed_roles
        ):
            raise MemoryError(MemoryCode.ROLE_NOT_AUTHORIZED)
        return role

    def _check_state(self, state: RunState, *, mutable: bool = False) -> None:
        if self._closed or (mutable and self._frozen):
            raise MemoryError(MemoryCode.MEMORY_CLOSED)
        if (
            state.request.run_id != self._manifest.request.run_id
            or state.started_ns != self._started_ns
        ):
            raise MemoryError(MemoryCode.RUN_SCOPE_MISMATCH)
        if state.manifest.dataset_digest != self._manifest.dataset_digest:
            raise MemoryError(MemoryCode.MANIFEST_MISMATCH)
        if state.target != self._target:
            raise MemoryError(MemoryCode.TARGET_MISMATCH)
        if state.manifest != self._manifest:
            raise MemoryError(MemoryCode.MANIFEST_MISMATCH)
        if state.trace[: len(self._trace)] != self._trace or (
            mutable and state.phase is not Phase.RUNNING
        ):
            raise MemoryError(MemoryCode.RUN_SCOPE_MISMATCH)

    def close(self) -> None:
        self._closed = True
        self._bundles.clear()
        self._entries.clear()
        self._observations.clear()
        self._cache.clear()
        self._hits.clear()
        self._contexts.clear()
        self._trace = ()

    def freeze(self, state: RunState) -> RunArtifact:
        self._check_state(state)
        if len(state.trace) > self._limits.artifact_bytes // 64:
            raise MemoryError(MemoryCode.MEMORY_LIMIT_EXCEEDED)
        artifact = build_artifact(
            state,
            tuple(self._bundles.values()),
            tuple(self._entries.values()),
            tuple(self._hits),
            tuple(sorted(self._contexts)),
        )
        if _size(artifact) > self._limits.artifact_bytes:
            raise MemoryError(MemoryCode.MEMORY_LIMIT_EXCEEDED)
        self._frozen = True
        self._trace = state.trace
        return artifact


def _derived_context_policy(role: Role) -> tuple[str, int]:
    if role is Role.SECTOR_MACRO:
        return "sector_context", 3
    if role is Role.DECISION:
        return "decision_context", 4
    if role is Role.CRITIC:
        return "critic_context", 1
    raise MemoryError(MemoryCode.ROLE_NOT_AUTHORIZED)


def _derived_reference(
    state: RunState, digest: str, ref: EvidenceRef, source_id: str
) -> bool:
    target = state.target
    return (
        target is not None
        and ref.security_id == target.security_id
        and ref.issuer_cik == target.issuer_cik
        and ref.source_id == source_id
        and ref.revision_id == digest
        and ref.raw_payload_id is None
        and ref.identity_status is IdentityStatus.VERIFIED
        and ref.is_admissible(state.manifest)
        and _derived_mode(state, ref, source_id)
    )


def _derived_mode(state: RunState, ref: EvidenceRef, source_id: str) -> bool:
    if not bundle_scope(state.manifest).descriptive_only:
        return True
    return (
        source_id == "sector_context"
        and ref.pit_status is PitStatus.PIT_UNKNOWN
        and ref.known_at is None
    )


def _selection(ids: tuple[str, ...], limit: int) -> None:
    if not ids or len(ids) > limit:
        raise MemoryError(MemoryCode.CONTEXT_LIMIT_EXCEEDED)
    try:
        validate_id_tuple(ids)
    except ContractError as error:
        raise MemoryError(MemoryCode.INVALID_EVIDENCE) from error


def _validate_reuse(
    tool_id: str | None, op_id: str | None, tool: ToolId, args: TOOL_ARGS
) -> None:
    try:
        if (
            not isinstance(tool, ToolId)
            or tool_id != tool.value
            or (
                op_id
                != operation_id(tool, args, (op_id or "").partition(":")[0])
            )
        ):
            raise MemoryError(MemoryCode.INVALID_EVIDENCE)
    except (TypeError, ValueError) as error:
        raise MemoryError(MemoryCode.INVALID_EVIDENCE) from error


def _cache_key(
    state: RunState, role: Role, tool: ToolId, args: TOOL_ARGS
) -> str:
    return fingerprint(
        (
            asdict(state.manifest),
            asdict(state.target) if state.target else None,
            role,
            tool,
            GATEWAY_VERSION,
            asdict(args),
        )
    )


def _size(value: ContextPackage | RunArtifact) -> int:
    try:
        return len(canonical_json(asdict(value)).encode("utf-8"))
    except (TypeError, ValueError, OverflowError) as error:
        raise MemoryError(MemoryCode.SERIALIZATION_FAILURE) from error


def _check_registered(
    state: RunState, entries: tuple[MemoryEntry, ...]
) -> None:
    references = {item.evidence_id: item for item in state.references}
    if any(
        references.get(entry.reference.evidence_id, entry.reference)
        != entry.reference
        for entry in entries
    ):
        raise MemoryError(MemoryCode.EVIDENCE_CONFLICT)


def _check_revisions(entries: tuple[MemoryEntry, ...]) -> None:
    versions: dict[tuple[str, str], str] = {}
    for entry in entries:
        prov = entry.provenance
        if prov.source_record_key is None:
            continue
        key = (prov.provider, prov.source_record_key)
        if versions.setdefault(key, prov.revision_id) != prov.revision_id:
            raise MemoryError(MemoryCode.REVISION_CONFLICT)


def _context(
    state: RunState,
    role: Role,
    bundles: tuple[EvidenceBundle, ...],
    entries: tuple[MemoryEntry, ...],
) -> ContextPackage:
    coverage = tuple((bundle.bundle_id, bundle.coverage) for bundle in bundles)
    limits = tuple(
        sorted(
            {
                code
                for bundle in bundles
                for code in bundle.coverage.limitations
            }
        )
    )
    context = ContextPackage(
        bundle_scope(state.manifest),
        bundles[0].target,
        role,
        entries,
        coverage,
        limits,
        "",
    )
    return replace(context, context_id=fingerprint(asdict(context)))


def _completed(state: RunState, receipt: GatewayReceipt) -> bool:
    dispatch = receipt.dispatch
    return dispatch in state.trace and any(
        event.kind is EventKind.COMPLETE
        and event.responds_to == dispatch.event_id
        for event in state.trace
    )
