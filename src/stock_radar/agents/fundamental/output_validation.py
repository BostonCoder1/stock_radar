"""Validation of Fundamental claims against admitted facts and metrics."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from stock_radar.agents.harness.bundles import (
    ContextPackage,
    MemoryEntry,
    bundle_scope,
)
from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import (
    AgentFinding,
    FindingStatus,
    PitStatus,
)
from stock_radar.agents.harness.model import InferenceError, strict_json
from stock_radar.agents.harness.state import RunState, StopReason
from stock_radar.agents.tools.contracts import ToolId, canonical_json

from .contracts import FundamentalEvidenceBundle
from .metrics import DerivedFinancialMetric, Formula, MetricStatus
from .selection import field, label

MAX_CLAIMS = 4
CLAIM_SCHEMA = canonical_json(
    {
        "type": "object",
        "required": ["claims"],
        "additionalProperties": False,
        "properties": {
            "claims": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_CLAIMS,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "kind", "value", "unit"],
                    "properties": {
                        "id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 128,
                        },
                        "kind": {
                            "enum": ["strength", "weakness", "observation"]
                        },
                        "value": {"type": ["string", "null"]},
                        "unit": {"type": ["string", "null"]},
                    },
                },
            }
        },
    }
)
_DIRECTIONAL = frozenset(
    {
        Formula.YEAR_OVER_YEAR,
        Formula.SEQUENTIAL,
        Formula.MARGIN,
        Formula.FREE_CASH_FLOW,
        Formula.FREE_CASH_FLOW_MARGIN,
    }
)


@dataclass(frozen=True, slots=True)
class _ClaimSource:
    kind: str
    value: str | None
    unit: str | None
    evidence_ids: tuple[str, ...]
    label: str
    period: str


def visible_entries(
    run: RunState, bundle: FundamentalEvidenceBundle, context: ContextPackage
) -> tuple[MemoryEntry, ...]:
    _validate_scope(run, bundle, context)
    visible = {row.reference.evidence_id: row for row in context.entries}
    registered = {ref.evidence_id: ref for ref in run.references}
    rows = (*bundle.facts, *bundle.filings)
    if any(
        visible.get(ref.evidence_id) != row
        or registered.get(ref.evidence_id) != ref
        or not ref.is_admissible(run.manifest)
        for row in rows
        for ref in (row.reference,)
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return rows


def _validate_scope(
    run: RunState, bundle: FundamentalEvidenceBundle, context: ContextPackage
) -> None:
    target, verified = context.target, run.target
    if (
        context.role is not Role.FUNDAMENTAL
        or Role.FUNDAMENTAL not in run.policy.allowed_roles
        or context.scope != bundle.scope
        or context.scope != bundle_scope(run.manifest)
        or target != bundle.target
        or verified is None
        or target.issuer_cik != verified.issuer_cik
        or target.security_id != verified.security_id
        or target.identity_date != verified.identity_date
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def claim_sources(
    bundle: FundamentalEvidenceBundle,
    rows: tuple[MemoryEntry, ...],
    metrics: tuple[DerivedFinancialMetric, ...],
) -> dict[str, _ClaimSource]:
    visible = {row.reference.evidence_id: row for row in rows}
    facts = {key: _source(row) for key, row in visible.items()}
    for metric in metrics:
        if metric.status is MetricStatus.CALCULATED:
            claim = _metric_source(metric, bundle, visible)
            if facts.setdefault(metric.digest, claim) != claim:
                raise InferenceError(StopReason.INVALID_EVIDENCE)
    return facts


def _source(row: MemoryEntry) -> _ClaimSource:
    refs = (row.reference.evidence_id,)
    if row.observation.kind is ToolId.SEC_FILINGS:
        return _filing_source(row, refs)
    amount = field(row, "value")
    if not isinstance(amount, Decimal) or not amount.is_finite():
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    period = _period(field(row, "period_start"), field(row, "period_end"))
    return _ClaimSource(
        "observation",
        str(amount),
        label(row, "unit"),
        refs,
        label(row, "concept"),
        period,
    )


def _filing_source(row: MemoryEntry, refs: tuple[str, ...]) -> _ClaimSource:
    name = f"{label(row, 'form_type')} filing {label(row, 'accession_number')}"
    return _ClaimSource(
        "observation",
        None,
        None,
        refs,
        name,
        _period(None, field(row, "filing_date")),
    )


def _period(start: object, end: object) -> str:
    return f"{start} to {end}" if start is not None else str(end)


def _metric_source(
    metric: DerivedFinancialMetric,
    bundle: FundamentalEvidenceBundle,
    visible: Mapping[str, MemoryEntry],
) -> _ClaimSource:
    if metric.period is None or metric.amount is None or metric.unit is None:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    _validate_metric(metric, bundle, visible)
    kind = "observation"
    if metric.formula in _DIRECTIONAL and metric.amount:
        kind = "strength" if metric.amount > 0 else "weakness"
    return _ClaimSource(
        kind,
        str(metric.amount),
        metric.unit,
        tuple(item.reference.evidence_id for item in metric.inputs),
        str(metric.request.metric),
        _period(metric.period.start, metric.period.end),
    )


def _validate_metric(
    metric: DerivedFinancialMetric,
    bundle: FundamentalEvidenceBundle,
    visible: Mapping[str, MemoryEntry],
) -> None:
    if (
        bundle.target is None
        or metric.issuer_cik != bundle.target.issuer_cik
        or metric.scope != bundle.scope
        or not metric.inputs
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    cutoff = bundle.scope.cutoff
    if cutoff is not None and not _metric_available(metric, cutoff):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    if any(
        (entry := visible.get(item.reference.evidence_id)) is None
        or entry.reference != item.reference
        or entry.provenance != item.provenance
        for item in metric.inputs
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)


def _metric_available(
    metric: DerivedFinancialMetric, cutoff: datetime
) -> bool:
    return (
        metric.pit_status is PitStatus.PIT_ELIGIBLE
        and metric.known_at is not None
        and metric.known_at <= cutoff
    )


def claim_options(
    sources: Mapping[str, _ClaimSource]
) -> tuple[dict[str, object], ...]:
    return tuple(
        {
            "id": key,
            "kind": source.kind,
            "value": source.value,
            "unit": source.unit,
        }
        for key, source in sorted(sources.items())
    )


def validate_finding(
    reply: str,
    sources: Mapping[str, _ClaimSource],
    bundle: FundamentalEvidenceBundle,
    metrics: tuple[DerivedFinancialMetric, ...],
) -> AgentFinding:
    selected = _select_claims(reply, sources)
    citations = tuple(
        sorted({ref for item in selected for ref in item.evidence_ids})
    )
    return AgentFinding(
        Role.FUNDAMENTAL,
        FindingStatus.AVAILABLE,
        citations,
        _warnings(bundle, metrics),
        " | ".join(map(_render, selected)),
        bundle.scope.cutoff,
    )


def _select_claims(
    reply: str,
    sources: Mapping[str, _ClaimSource],
) -> tuple[_ClaimSource, ...]:
    payload = strict_json(reply)
    if not isinstance(payload, dict) or payload.keys() != {"claims"}:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    claims = payload["claims"]
    if not isinstance(claims, list) or not 1 <= len(claims) <= MAX_CLAIMS:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    chosen: dict[str, _ClaimSource] = {}
    periods: set[tuple[str, str, str | None]] = set()
    for claim in claims:
        key, source = _check_claim(claim, sources)
        period_key = (source.label, source.period, source.unit)
        if key in chosen or period_key in periods:
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        chosen[key] = source
        periods.add(period_key)
    return tuple(chosen[key] for key in sorted(chosen))


def _check_claim(
    claim: object,
    sources: Mapping[str, _ClaimSource],
) -> tuple[str, _ClaimSource]:
    if not isinstance(claim, dict) or claim.keys() != {
        "id",
        "kind",
        "value",
        "unit",
    }:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    key = claim["id"]
    if not isinstance(key, str) or key not in sources:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    source = sources[key]
    if (claim["kind"], claim["value"], claim["unit"]) != (
        source.kind,
        source.value,
        source.unit,
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return key, source


def _render(source: _ClaimSource) -> str:
    result = f"{source.kind.capitalize()} — {source.label} ({source.period})"
    if source.value is not None:
        result += f" = {source.value} {source.unit}"
    return result


def _warnings(
    bundle: FundamentalEvidenceBundle,
    metrics: tuple[DerivedFinancialMetric, ...],
) -> tuple[str, ...]:
    warnings = {str(item.code) for item in bundle.coverage}
    warnings.update(
        f"metric.{metric.status}"
        for metric in metrics
        if metric.status is not MetricStatus.CALCULATED
    )
    if bundle.scope.descriptive_only:
        warnings.add("descriptive_only")
    if any(
        row.reference.pit_status is PitStatus.PIT_UNKNOWN
        for row in (*bundle.facts, *bundle.filings)
    ):
        warnings.add("historical_availability_unknown")
    return tuple(sorted(warnings))
