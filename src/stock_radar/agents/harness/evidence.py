"""Evidence and typed handoffs consumed by the run controller."""

from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik
from stock_radar.agents.tools.contracts import fingerprint

from .contracts import (
    ContractError,
    ResearchRunRequest,
    Role,
    RunManifest,
    utc,
    validate_digests,
    validate_ids,
    validate_id_tuple,
)


class IdentityStatus(StrEnum):
    VERIFIED = "verified"
    UNRESOLVED = "unresolved"
    CONFLICT = "conflict"
    REFERENCE_ONLY = "reference_only"


class PitStatus(StrEnum):
    PIT_ELIGIBLE = "pit_eligible"
    PIT_UNKNOWN = "pit_unknown"
    INVALID = "invalid"


class Action(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    TRIM = "TRIM"
    HOLD = "HOLD"
    AVOID = "AVOID"
    ABSTAIN = "ABSTAIN"


class FindingStatus(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class TargetVerification:
    """Controller-supplied preflight attestation for an exact target/date."""

    security_id: str | None
    issuer_cik: str | None
    identity_status: IdentityStatus
    identity_date: date | None
    dataset_digest: str

    def __post_init__(self) -> None:
        validate_digests(self.dataset_digest)
        _validate_target(
            self.security_id, self.issuer_cik, self.identity_status
        )
        if (
            self.identity_date is not None
            and type(self.identity_date) is not date
        ):
            raise ContractError("identity binding requires a calendar date")


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    evidence_id: str
    source_id: str
    revision_id: str
    record_locator: str
    dataset_manifest_id: str
    dataset_digest: str
    policy_id: str
    policy_version: str
    security_id: str | None
    issuer_cik: str | None
    revision_verified: bool
    identity_status: IdentityStatus
    pit_status: PitStatus
    known_at: datetime | None = None
    raw_payload_id: str | None = None

    def __post_init__(self) -> None:
        validate_ids(
            self.evidence_id,
            self.source_id,
            self.revision_id,
            self.record_locator,
            self.dataset_manifest_id,
            self.policy_id,
            self.policy_version,
        )
        self._validate_source_identity()
        if type(self.revision_verified) is not bool:
            raise ContractError("revision verification flag must be boolean")
        if not isinstance(self.pit_status, PitStatus):
            raise ContractError("invalid PIT status")
        if self.known_at is not None:
            object.__setattr__(self, "known_at", utc(self.known_at))

    def _validate_source_identity(self) -> None:
        validate_digests(self.dataset_digest)
        _validate_target(
            self.security_id, self.issuer_cik, self.identity_status
        )
        if self.raw_payload_id is not None:
            validate_ids(self.raw_payload_id)

    def is_admissible(self, manifest: RunManifest) -> bool:
        request = manifest.request
        if not self.revision_verified or self.pit_status is PitStatus.INVALID:
            return False
        if not self._matches_manifest(manifest):
            return False
        if isinstance(request, ResearchRunRequest):
            return (
                self.security_id == request.security_id
                and self.identity_status is IdentityStatus.VERIFIED
                and self.pit_status is PitStatus.PIT_ELIGIBLE
                and self.known_at is not None
                and self.known_at <= request.as_of
            )
        security_matches = self.security_id in (None, request.security_id)
        return (
            self.issuer_cik == request.issuer_cik
            and self.identity_status is not IdentityStatus.CONFLICT
            and security_matches
        )

    def _matches_manifest(self, manifest: RunManifest) -> bool:
        return (
            self.dataset_manifest_id == manifest.dataset_manifest_id
            and self.dataset_digest == manifest.dataset_digest
            and self.policy_id == manifest.policy.policy_id
            and self.policy_version == manifest.policy.version
        )


def _validate_target(
    security_id: str | None,
    issuer_cik: str | None,
    status: IdentityStatus,
) -> None:
    if not isinstance(status, IdentityStatus):
        raise ContractError("invalid identity status")
    if security_id is not None:
        validate_ids(security_id)
    if issuer_cik is not None and not is_issuer_cik(issuer_cik):
        raise ContractError("invalid issuer CIK")


def _validate_text(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 4096
        or any(
            ord(character) < 32 or ord(character) == 127 for character in value
        )
    ):
        raise ContractError("bounded single-line text required")


@dataclass(frozen=True, slots=True)
class AgentFinding:
    role: Role
    status: FindingStatus
    evidence_ids: tuple[str, ...]
    warnings: tuple[str, ...]
    rationale: str
    as_of: datetime | None
    score: Decimal | None = None
    signal: Action | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.role, Role) or not isinstance(
            self.status, FindingStatus
        ):
            raise ContractError("invalid finding role or status")
        validate_id_tuple(self.evidence_ids)
        validate_id_tuple(self.warnings)
        _validate_text(self.rationale)
        if self.score is not None and (
            not isinstance(self.score, Decimal) or not self.score.is_finite()
        ):
            raise ContractError("finite Decimal score required")
        if self.signal is not None and not isinstance(self.signal, Action):
            raise ContractError("invalid finding signal")
        if self.as_of is not None:
            object.__setattr__(self, "as_of", utc(self.as_of))


PORTFOLIO_VERSION = "portfolio-v2"
RESEARCH_ACTIONS = (Action.BUY, Action.HOLD, Action.AVOID, Action.ABSTAIN)
REDUCTIONS = (Action.SELL, Action.TRIM)


@dataclass(frozen=True, slots=True)
class PositionOrder:
    action: Action
    portfolio_id: str
    security_id: str
    owned: Decimal
    available: Decimal
    change: Decimal
    cash: Decimal
    currency: str
    observed_at: datetime
    reference: EvidenceRef
    unit_cost: Decimal | None = None
    cutoff: datetime | None = None
    strategy_digest: str | None = None

    def citation_id(self, context_digest: str) -> str:
        return fingerprint(("portfolio-order", context_digest, asdict(self)))

    @property
    def residual(self) -> Decimal:
        return self.owned + self.change

    def valid(self) -> bool:
        if not self._valid_balances():
            return False
        if self.action is Action.SELL:
            return (
                self.owned > 0 and self.available == self.owned == -self.change
            )
        if self.action is Action.TRIM:
            return 0 < -self.change < self.available
        if self.action is Action.HOLD:
            return self.change == 0
        return self.action is Action.BUY and self.change > 0

    def _valid_balances(self) -> bool:
        amounts = (self.owned, self.available, self.change, self.cash)
        if any(
            type(value) is not Decimal or not value.is_finite()
            for value in amounts
        ):
            return False
        if not 0 <= self.available <= self.owned or self.cash < 0:
            return False
        if self.unit_cost is not None and (
            type(self.unit_cost) is not Decimal
            or not self.unit_cost.is_finite()
            or self.unit_cost < 0
        ):
            return False
        return True

    def admissible(
        self, manifest: RunManifest, target: TargetVerification
    ) -> bool:
        request = manifest.request
        return (
            self.valid()
            and manifest.schema_version == PORTFOLIO_VERSION
            and isinstance(request, ResearchRunRequest)
            and self.security_id == request.security_id == target.security_id
            and self.cutoff == request.as_of
            and self.strategy_digest == manifest.strategy_digest
            and self.reference.is_admissible(manifest)
            and self.reference.security_id == self.security_id
            and self.reference.known_at is not None
            and self.observed_at <= self.reference.known_at <= request.as_of
        )


@dataclass(frozen=True, slots=True)
class DecisionProposal:
    action: Action
    rationale: str
    evidence_ids: tuple[str, ...]
    uncertainty: str
    dissent: tuple[str, ...] = ()
    missing_evidence: tuple[str, ...] = ()
    position_order: PositionOrder | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.action, Action):
            raise ContractError("invalid proposal action")
        for value in (self.rationale, self.uncertainty):
            _validate_text(value)
        for values in (self.evidence_ids, self.dissent, self.missing_evidence):
            validate_id_tuple(values)
