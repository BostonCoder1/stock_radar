"""Sanitized in-memory artifacts for the 1C evidence lifecycle."""

from dataclasses import asdict, dataclass, replace

from stock_radar.agents.tools.contracts import (
    Provenance,
    canonical_json,
    fingerprint,
)
from stock_radar.agents.tools.gateway import GATEWAY_VERSION

from .bundles import (
    BundleScope,
    EvidenceBundle,
    MemoryCode,
    MemoryEntry,
    MemoryError,
    bundle_scope,
)
from .evidence import TargetVerification
from .state import EventKind, Phase, RunState, StepEvent, StopReason


@dataclass(frozen=True, slots=True)
class CacheHit:
    dispatch_id: str
    cache_key: str
    bundle_id: str
    result_id: str


@dataclass(frozen=True, slots=True)
class TraceRef:
    sequence: int
    event_ref: str
    kind: EventKind
    responds_to_ref: str | None


@dataclass(frozen=True, slots=True)
class RunArtifact:
    schema_version: str
    tool_version: str
    scope: BundleScope
    preflight_target: TargetVerification
    manifest_digest: str
    bundles: tuple[EvidenceBundle, ...]
    sources: tuple[tuple[str, Provenance], ...]
    cache_hits: tuple[CacheHit, ...]
    context_ids: tuple[str, ...]
    trace: tuple[TraceRef, ...]
    status: Phase | None
    reason: StopReason | None
    artifact_id: str

    def to_json(self) -> str:
        try:
            return canonical_json(asdict(self))
        except (TypeError, ValueError, OverflowError) as error:
            raise MemoryError(MemoryCode.SERIALIZATION_FAILURE) from error


def build_artifact(
    state: RunState,
    bundles: tuple[EvidenceBundle, ...],
    entries: tuple[MemoryEntry, ...],
    hits: tuple[CacheHit, ...],
    contexts: tuple[str, ...],
) -> RunArtifact:
    if state.target is None:
        raise MemoryError(MemoryCode.ARTIFACT_INVALID)
    scope = bundle_scope(state.manifest)
    if any(bundle.scope != scope for bundle in bundles):
        raise MemoryError(MemoryCode.ARTIFACT_INVALID)
    trace, redacted_hits = _trace(state, hits)
    artifact = _assemble(
        state,
        scope,
        state.target,
        bundles,
        entries,
        redacted_hits,
        contexts,
        trace,
    )
    try:
        return replace(artifact, artifact_id=fingerprint(asdict(artifact)))
    except (TypeError, ValueError, OverflowError) as error:
        raise MemoryError(MemoryCode.SERIALIZATION_FAILURE) from error


def _assemble(
    state: RunState,
    scope: BundleScope,
    target: TargetVerification,
    bundles: tuple[EvidenceBundle, ...],
    entries: tuple[MemoryEntry, ...],
    hits: tuple[CacheHit, ...],
    contexts: tuple[str, ...],
    trace: tuple[TraceRef, ...],
) -> RunArtifact:
    return RunArtifact(
        "1c-v1",
        GATEWAY_VERSION,
        scope,
        target,
        fingerprint(asdict(state.manifest)),
        tuple(sorted(bundles, key=_bundle_key)),
        _source_refs(entries),
        hits,
        tuple(sorted(contexts)),
        trace,
        state.result.status if state.result else None,
        state.result.stop_reason if state.result else None,
        "",
    )


def _source_refs(
    entries: tuple[MemoryEntry, ...]
) -> tuple[tuple[str, Provenance], ...]:
    return tuple(
        sorted(
            (entry.reference.evidence_id, entry.provenance)
            for entry in entries
        )
    )


def _bundle_key(bundle: EvidenceBundle) -> str:
    return bundle.bundle_id


def _trace(
    state: RunState,
    hits: tuple[CacheHit, ...],
) -> tuple[tuple[TraceRef, ...], tuple[CacheHit, ...]]:
    trace = tuple(_trace_ref(event) for event in state.trace)
    dispatches = {
        event.event_id
        for event in state.trace
        if event.kind is EventKind.START
    }
    if any(hit.dispatch_id not in dispatches for hit in hits):
        raise MemoryError(MemoryCode.ARTIFACT_INVALID)
    return trace, tuple(
        replace(hit, dispatch_id=fingerprint(hit.dispatch_id)) for hit in hits
    )


def _trace_ref(event: StepEvent) -> TraceRef:
    origin = (
        fingerprint(event.responds_to)
        if event.responds_to is not None
        else None
    )
    return TraceRef(
        event.sequence, fingerprint(event.event_id), event.kind, origin
    )
