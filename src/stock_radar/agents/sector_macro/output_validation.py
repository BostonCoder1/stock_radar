"""Exact validation of bounded broad-market comparison claims."""

from dataclasses import asdict, dataclass

from stock_radar.agents.harness.bundles import bundle_scope
from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import (
    AgentFinding,
    EvidenceRef,
    FindingStatus,
)
from stock_radar.agents.harness.model import InferenceError, strict_json
from stock_radar.agents.harness.state import RunState, StopReason
from stock_radar.agents.tools.contracts import canonical_json, fingerprint
from stock_radar.agents.technical.indicators import TechnicalIndicator

from .analysis import (
    ContextFeatureId,
    SectorContextFeature,
    SectorContextResult,
)
from .retrieval import AvailabilityStatus

_PROXY = "SPY_BROAD_MARKET"
_FIELDS = ("id", "citation", "value", "unit", "from", "through", "proxy")


@dataclass(frozen=True, slots=True)
class ComparisonCitation:
    reference: EvidenceRef
    target_ids: tuple[str, ...]
    proxy_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ClaimOption:
    comparison: SectorContextFeature
    citation: ComparisonCitation


def claims_for(
    run: RunState, context: SectorContextResult
) -> tuple[ClaimOption, ...]:
    sources = {row.reference.evidence_id for row in context.sources}
    available = (
        feature
        for feature in context.features
        if feature.status is AvailabilityStatus.AVAILABLE
    )
    return tuple(
        _option(run, context, feature, sources) for feature in available
    )


def _option(
    run: RunState,
    context: SectorContextResult,
    feature: SectorContextFeature,
    sources: set[str],
) -> ClaimOption:
    target, proxy = feature.target, feature.proxy
    if (
        feature.value is None
        or target is None
        or proxy is None
        or not target.evidence_ids
        or not proxy.evidence_ids
        or not set((*target.evidence_ids, *proxy.evidence_ids)) <= sources
        or not _same_window(target, proxy)
    ):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    reference = _reference(run, context, feature)
    if not reference.is_admissible(run.manifest):
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    return ClaimOption(
        feature,
        ComparisonCitation(reference, target.evidence_ids, proxy.evidence_ids),
    )


def _same_window(
    target: TechnicalIndicator, proxy: TechnicalIndicator
) -> bool:
    return (
        target.first_session is not None
        and target.last_session is not None
        and (target.first_session, target.last_session)
        == (proxy.first_session, proxy.last_session)
    )


def _reference(
    run: RunState, context: SectorContextResult, feature: SectorContextFeature
) -> EvidenceRef:
    target = run.target
    assert target is not None
    scope = bundle_scope(run.manifest)
    evidence_id = fingerprint((asdict(scope), context.digest, feature.feature))
    return EvidenceRef(
        evidence_id,
        "sector_context",
        context.digest,
        feature.feature.value,
        scope.dataset_manifest_id,
        scope.dataset_digest,
        run.policy.policy_id,
        run.policy.version,
        target.security_id,
        target.issuer_cik,
        True,
        target.identity_status,
        feature.pit_status,
        feature.known_at,
    )


def _claim(option: ClaimOption) -> dict[str, str]:
    value = option.comparison
    target = value.target
    assert target is not None
    return {
        "id": value.feature.value,
        "citation": f"comparison.{value.feature.value}",
        "value": str(value.value),
        "unit": value.unit,
        "from": str(target.first_session),
        "through": str(target.last_session),
        "proxy": _PROXY,
    }


def claim_schema(options: tuple[ClaimOption, ...]) -> str:
    items = _claim_schema_items(options)
    array = {
        "type": "array",
        "minItems": 1,
        "maxItems": len(options),
        "items": items,
    }
    return canonical_json(
        {
            "type": "object",
            "required": ["claims"],
            "additionalProperties": False,
            "properties": {"claims": array},
        }
    )


def _claim_schema_items(options: tuple[ClaimOption, ...]) -> dict[str, object]:
    claims = tuple(map(_claim, options))
    properties = {
        field: {"enum": sorted({claim[field] for claim in claims})}
        for field in _FIELDS
    }
    return {
        "type": "object",
        "required": _FIELDS,
        "additionalProperties": False,
        "properties": properties,
    }


def prompt(
    context: SectorContextResult, options: tuple[ClaimOption, ...]
) -> str:
    return (
        "Select one to three relevant claims and copy each exactly into a JSON claims array. "
        "SPY_BROAD_MARKET means SPY broad-market proxy. Use only claim_options. "
        "No free text, forecasts, sector claims, or recommendations.\n"
        + canonical_json(_prompt_data(context, options))
    )


def _prompt_data(
    context: SectorContextResult, options: tuple[ClaimOption, ...]
) -> dict[str, object]:
    return {
        "comparison": context.digest,
        "mode": (
            "archive"
            if context.target_scope.descriptive_only
            else "historical"
        ),
        "claim_options": tuple(map(_claim, options)),
        "sources": {
            option.comparison.feature: (
                option.citation.target_ids,
                option.citation.proxy_ids,
            )
            for option in options
        },
        "availability": tuple(asdict(item) for item in context.categories),
        "limitations": _warnings(context),
    }


def validate_finding(
    reply: str,
    context: SectorContextResult,
    options: tuple[ClaimOption, ...],
) -> AgentFinding:
    selected = _select(reply, options)
    return AgentFinding(
        Role.SECTOR_MACRO,
        FindingStatus.AVAILABLE,
        tuple(option.citation.reference.evidence_id for option in selected),
        _warnings(context),
        " | ".join(_describe(option) for option in selected),
        context.target_scope.cutoff,
    )


def _select(
    reply: str, options: tuple[ClaimOption, ...]
) -> tuple[ClaimOption, ...]:
    allowed = {option.comparison.feature.value: option for option in options}
    selected: dict[str, ClaimOption] = {}
    for claim in _claims(reply):
        if not isinstance(claim, dict) or claim.keys() != set(_FIELDS):
            raise InferenceError(StopReason.MALFORMED_RESULT)
        key = claim["id"]
        if not isinstance(key, str) or key not in allowed or key in selected:
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        option = allowed[key]
        if claim != _claim(option):
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        selected[key] = option
    return tuple(selected[key] for key in sorted(selected))


def _claims(reply: str) -> list[object]:
    body = strict_json(reply)
    if not isinstance(body, dict) or body.keys() != {"claims"}:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    claims = body["claims"]
    if not isinstance(claims, list) or not 1 <= len(claims) <= 3:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    return claims


def _warnings(context: SectorContextResult) -> tuple[str, ...]:
    warnings = set(context.limitations)
    warnings.update(
        f"{row.category}.{row.reason}"
        for row in context.categories
        if row.reason
    )
    warnings.update(
        f"{row.feature}.{row.reason}" for row in context.features if row.reason
    )
    directions = {
        row.value.compare(0)
        for row in context.features
        if row.value is not None
        and row.feature is not ContextFeatureId.VOLATILITY_SPREAD20
    }
    if {-1, 1} <= directions:
        warnings.add("conflicting_return_directions")
    if context.target_scope.descriptive_only:
        warnings.add("historical_availability_unknown")
    return tuple(sorted(warnings))


def _describe(option: ClaimOption) -> str:
    claim = _claim(option)
    return (
        f"{claim['id']} versus SPY broad-market proxy "
        f"({claim['from']} to {claim['through']}) = {claim['value']} {claim['unit']}"
    )
