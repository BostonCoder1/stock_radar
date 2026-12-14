"""Match publication claims to quality decisions without granting trust."""

import json
from dataclasses import asdict, dataclass, field
from enum import Enum

from stock_radar.ingestion.contracts.publication_evidence import (
    PublicationClaim,
    PublicationSemantics,
)
from stock_radar.ingestion.contracts.quality_pit import (
    QualityClassification,
    QualityFinding,
    QualityPitResult,
    RecordRevisionRef,
)

PUBLICATION_PIT_POLICY_VERSION = "publication-pit-v1"
PUBLICATION_PIT_SCHEMA_VERSION = 1
_EVALUATOR_ISSUANCE = object()


class PublicationPitReason(str, Enum):
    QUALITY_INVALID = "quality_invalid"
    NO_PUBLICATION_CLAIMS = "no_publication_claims"
    NO_EXACT_REVISION_MATCH = "no_exact_revision_match"
    UNRESOLVED_PUBLICATION_TIMESTAMP = "unresolved_publication_timestamp"
    UNVERIFIED_PUBLICATION_CLAIMS = "unverified_publication_claims"


@dataclass(frozen=True, slots=True)
class PublicationPitDecision:
    """A quality decision and an assessment of unverified publication claims."""

    quality: QualityPitResult = field(repr=False)
    claims: tuple[PublicationClaim, ...] = ()
    policy_version: str = PUBLICATION_PIT_POLICY_VERSION
    schema_version: int = PUBLICATION_PIT_SCHEMA_VERSION
    classification: QualityClassification = field(init=False)
    reason: PublicationPitReason = field(init=False)
    available_at: None = field(init=False, default=None)
    verified_semantics: PublicationSemantics | None = field(
        init=False, default=None
    )
    evidence_references: tuple[PublicationClaim, ...] = field(init=False)
    _issuance: object | None = field(
        init=False, default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        _validate_decision_inputs(self)
        _validate_decision_version(self)
        claims = _canonical_claims(self.claims)
        matches = tuple(
            claim for claim in claims if claim.target == self.revision
        )
        classification = self.quality.classification
        reason = _publication_reason(classification, claims, matches)
        object.__setattr__(self, "claims", claims)
        object.__setattr__(self, "evidence_references", matches)
        object.__setattr__(self, "classification", classification)
        object.__setattr__(self, "reason", reason)

    @property
    def revision(self) -> RecordRevisionRef:
        return self.quality.revision

    @property
    def findings(self) -> tuple[QualityFinding, ...]:
        return self.quality.findings

    @property
    def is_evaluator_issued(self) -> bool:
        """Indicate local evaluation, independent of evidence authenticity."""
        return self._issuance is _EVALUATOR_ISSUANCE


def evaluate_publication_pit(
    quality: QualityPitResult,
    claims: tuple[PublicationClaim, ...] = (),
) -> PublicationPitDecision:
    """Issue a decision without authenticating any publication claims."""
    decision = PublicationPitDecision(quality, claims)
    object.__setattr__(decision, "_issuance", _EVALUATOR_ISSUANCE)
    return decision


def _validate_decision_inputs(decision: PublicationPitDecision) -> None:
    quality = decision.quality
    if (
        type(quality) is not QualityPitResult
        or not quality.is_evaluator_issued
    ):
        raise ValueError("publication PIT requires evaluator-issued quality")
    if (
        quality.classification is not QualityClassification.INVALID
        and quality.classification is not QualityClassification.PIT_UNKNOWN
    ) or (quality.available_at is not None):
        raise ValueError("unsupported publication PIT quality state")
    if type(decision.claims) is not tuple or any(
        type(claim) is not PublicationClaim for claim in decision.claims
    ):
        raise ValueError("invalid publication PIT claims")


def _validate_decision_version(decision: PublicationPitDecision) -> None:
    if (
        type(decision.policy_version) is not str
        or decision.policy_version != PUBLICATION_PIT_POLICY_VERSION
        or type(decision.schema_version) is not int
        or decision.schema_version != PUBLICATION_PIT_SCHEMA_VERSION
    ):
        raise ValueError("unsupported publication PIT version")


def _canonical_claims(
    claims: tuple[PublicationClaim, ...],
) -> tuple[PublicationClaim, ...]:
    return tuple(sorted(set(claims), key=_claim_sort_key))


def _claim_sort_key(claim: PublicationClaim) -> tuple[str, ...]:
    return (
        json.dumps(asdict(claim.target), sort_keys=True),
        claim.authority_id,
        claim.semantics.value,
        json.dumps(asdict(claim.artifact), sort_keys=True),
        claim.timestamp.original,
        claim.timestamp.precision.value,
    )


def _publication_reason(
    classification: QualityClassification,
    claims: tuple[PublicationClaim, ...],
    matches: tuple[PublicationClaim, ...],
) -> PublicationPitReason:
    if classification is QualityClassification.INVALID:
        return PublicationPitReason.QUALITY_INVALID
    if not claims:
        return PublicationPitReason.NO_PUBLICATION_CLAIMS
    if not matches:
        return PublicationPitReason.NO_EXACT_REVISION_MATCH
    if all(claim.timestamp.utc_timestamp is None for claim in matches):
        return PublicationPitReason.UNRESOLVED_PUBLICATION_TIMESTAMP
    return PublicationPitReason.UNVERIFIED_PUBLICATION_CLAIMS
