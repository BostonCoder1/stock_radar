"""Validate Technical model selections against authoritative 3B outputs."""

from collections.abc import Mapping

from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import (
    AgentFinding,
    FindingStatus,
    PitStatus,
)
from stock_radar.agents.harness.model import InferenceError, strict_json
from stock_radar.agents.harness.state import StopReason
from stock_radar.agents.tools.contracts import canonical_json

from .feature_inputs import IndicatorStatus
from .indicators import IndicatorId, TechnicalFeatureSet, TechnicalIndicator

CLAIM_SCHEMA = canonical_json(
    {
        "type": "object",
        "required": ["claims"],
        "additionalProperties": False,
        "properties": {
            "claims": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "kind", "value", "unit"],
                    "properties": {
                        "id": {"type": "string", "maxLength": 32},
                        "kind": {
                            "enum": [
                                "positive",
                                "negative",
                                "flat",
                                "observation",
                            ]
                        },
                        "value": {"type": "string", "maxLength": 128},
                        "unit": {"type": "string", "maxLength": 32},
                    },
                },
            }
        },
    }
)
_SIGNED = frozenset(
    {
        IndicatorId.RETURN1,
        IndicatorId.RETURN5,
        IndicatorId.RETURN20,
        IndicatorId.MOMENTUM20,
        IndicatorId.MACD,
        IndicatorId.MACD_SIGNAL,
        IndicatorId.MACD_HISTOGRAM,
    }
)


def claim_options(
    features: TechnicalFeatureSet,
) -> dict[str, TechnicalIndicator]:
    source_ids = {row.reference.evidence_id for row in features.sources}
    options: dict[str, TechnicalIndicator] = {}
    for item in features.indicators:
        if item.status is not IndicatorStatus.AVAILABLE:
            continue
        if not item.evidence_ids or not set(item.evidence_ids) <= source_ids:
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        cutoff = features.scope.cutoff
        if cutoff is not None and (
            item.pit_status is not PitStatus.PIT_ELIGIBLE
            or item.known_at is None
            or item.known_at > cutoff
        ):
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        options[item.indicator.value] = item
    return options


def _kind(item: TechnicalIndicator) -> str:
    value = item.value
    if value is None:
        raise InferenceError(StopReason.INVALID_EVIDENCE)
    if item.indicator not in _SIGNED:
        return "observation"
    if value == 0:
        return "flat"
    return "positive" if value > 0 else "negative"


def _claim(item: TechnicalIndicator) -> dict[str, str]:
    return {
        "id": item.indicator.value,
        "kind": _kind(item),
        "value": str(item.value),
        "unit": item.unit,
    }


def prompt(
    features: TechnicalFeatureSet, options: Mapping[str, TechnicalIndicator]
) -> str:
    payload = {
        "feature_set": features.digest,
        "mode": "archive" if features.scope.descriptive_only else "historical",
        "claim_options": tuple(
            _claim(options[key]) for key in sorted(options)
        ),
        "limitations": _warnings(features, options),
    }
    return (
        "Select one to four distinct relevant Technical observations. "
        "Return JSON with claims copied exactly from claim_options. "
        "Use both directions when reporting a conflict. "
        "Do not add text, calculations, or recommendations.\n"
        + canonical_json(payload)
    )


def validate_finding(
    reply: str,
    features: TechnicalFeatureSet,
    options: Mapping[str, TechnicalIndicator],
) -> AgentFinding:
    selected = _select(reply, options)
    return AgentFinding(
        Role.TECHNICAL,
        FindingStatus.AVAILABLE,
        tuple(sorted({ref for item in selected for ref in item.evidence_ids})),
        _warnings(features, options),
        " | ".join(_describe(item) for item in selected),
        features.scope.cutoff,
    )


def _select(
    reply: str, options: Mapping[str, TechnicalIndicator]
) -> tuple[TechnicalIndicator, ...]:
    claims = _claims(reply)
    selected: dict[str, TechnicalIndicator] = {}
    for claim in claims:
        if not isinstance(claim, dict) or claim.keys() != {
            "id",
            "kind",
            "value",
            "unit",
        }:
            raise InferenceError(StopReason.MALFORMED_RESULT)
        key = claim["id"]
        if not isinstance(key, str) or key not in options or key in selected:
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        option = options[key]
        if claim != _claim(option):
            raise InferenceError(StopReason.INVALID_EVIDENCE)
        selected[key] = option
    return tuple(selected[key] for key in sorted(selected))


def _claims(reply: str) -> list[object]:
    obj = strict_json(reply)
    if not isinstance(obj, dict) or obj.keys() != {"claims"}:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    claims = obj["claims"]
    if not isinstance(claims, list) or not 1 <= len(claims) <= 4:
        raise InferenceError(StopReason.MALFORMED_RESULT)
    return claims


def _warnings(
    features: TechnicalFeatureSet, options: Mapping[str, TechnicalIndicator]
) -> tuple[str, ...]:
    warnings = set(features.limitations)
    warnings.update(
        f"{item.indicator}.{item.status}"
        for item in features.indicators
        if item.status is not IndicatorStatus.AVAILABLE
    )
    directions = {_kind(item) for item in options.values()}
    if {"positive", "negative"} <= directions:
        warnings.add("conflicting_directions")
    if features.scope.descriptive_only:
        warnings.add("historical_availability_unknown")
    return tuple(sorted(warnings))


def _describe(item: TechnicalIndicator) -> str:
    return (
        f"{item.indicator.value} {_kind(item)} ({item.first_session} to "
        f"{item.last_session}) = {item.value} {item.unit}"
    )
