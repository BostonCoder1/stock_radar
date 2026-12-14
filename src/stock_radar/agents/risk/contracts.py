"""Immutable inputs and audit records for the deterministic risk gate."""

from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
import re

from stock_radar.agents.harness.contracts import (
    ContractError,
    utc,
    validate_digests,
    validate_ids,
)
from stock_radar.agents.harness.evidence import (
    Action,
    EvidenceRef,
    PositionOrder,
)
from stock_radar.agents.tools.contracts import canonical_json


class RiskStatus(StrEnum):
    PASS = "pass"
    VETO = "veto"
    ABSTAIN = "abstain"
    ERROR = "error"


class RiskRule(StrEnum):
    SINGLE_POSITION = "single_position"
    SECTOR_CONCENTRATION = "sector_concentration"
    GROSS_EXPOSURE = "gross_exposure"
    NET_EXPOSURE = "net_exposure"
    MIN_PRICE = "min_price"
    MIN_LIQUIDITY = "min_liquidity"
    MIN_COVERAGE = "min_coverage"
    MAX_AGE = "max_age"


class RiskUnit(StrEnum):
    NAV_FRACTION = "nav_fraction"
    CURRENCY_PER_SHARE = "currency_per_share"
    CURRENCY_PER_SESSION = "currency_per_session"
    SESSION_FRACTION = "session_fraction"
    SECONDS = "seconds"


class RiskReason(StrEnum):
    MISSING_LIMIT = "missing_limit"
    MISSING_INPUT = "missing_input"
    MISSING_CERTIFICATION = "missing_certification"
    MISSING_OBSERVATION_TIME = "missing_observation_time"
    ARCHIVE_ONLY = "archive_only"
    PIT_INELIGIBLE = "pit_ineligible"
    SCOPE_MISMATCH = "scope_mismatch"
    UNREGISTERED_EVIDENCE = "unregistered_evidence"
    REVISION_CONFLICT = "revision_conflict"
    INVALID_INPUT = "invalid_input"
    INVALID_NAV = "invalid_nav"


@dataclass(frozen=True, slots=True)
class RiskConstraint:
    rule: RiskRule
    limit: Decimal
    unit: RiskUnit


@dataclass(frozen=True, slots=True)
class RiskPolicy:
    policy_id: str
    version: str
    portfolio_id: str
    currency: str
    constraints: tuple[RiskConstraint, ...]

    def __post_init__(self) -> None:
        validate_ids(self.policy_id, self.version, self.portfolio_id)
        check_currency(self.currency)
        if (
            type(self.constraints) is not tuple
            or len(self.constraints) > len(RiskRule)
            or any(
                type(item) is not RiskConstraint for item in self.constraints
            )
        ):
            raise ContractError("bounded risk constraints required")


@dataclass(frozen=True, slots=True)
class RiskProposal:
    run_id: str
    portfolio_id: str
    security_id: str
    quantity: Decimal
    action: Action | None = None

    def __post_init__(self) -> None:
        validate_ids(self.run_id, self.portfolio_id, self.security_id)


@dataclass(frozen=True, slots=True)
class EvidenceStamp:
    reference: EvidenceRef
    observed_at: datetime | None

    def __post_init__(self) -> None:
        if type(self.reference) is not EvidenceRef:
            raise ContractError("typed evidence reference required")
        if self.observed_at is not None:
            object.__setattr__(self, "observed_at", utc(self.observed_at))


@dataclass(frozen=True, slots=True)
class MarkedPosition:
    security_id: str
    quantity: Decimal
    mark: Decimal
    available_quantity: Decimal | None = None
    unit_cost: Decimal | None = None

    def __post_init__(self) -> None:
        validate_ids(self.security_id)


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    portfolio_id: str
    currency: str
    cash: Decimal | None
    positions: tuple[MarkedPosition, ...] | None
    stamp: EvidenceStamp

    def __post_init__(self) -> None:
        validate_ids(self.portfolio_id)
        check_currency(self.currency)
        if self.positions is not None and (
            type(self.positions) is not tuple
            or len(self.positions) > 256
            or any(type(row) is not MarkedPosition for row in self.positions)
        ):
            raise ContractError("bounded immutable position list required")


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    security_id: str
    currency: str
    price: Decimal | None
    traded_notional: Decimal | None
    observed_sessions: int | None
    expected_sessions: int | None
    stamp: EvidenceStamp

    def __post_init__(self) -> None:
        validate_ids(self.security_id)
        check_currency(self.currency)


@dataclass(frozen=True, slots=True)
class SectorMembership:
    security_id: str
    sector: str

    def __post_init__(self) -> None:
        validate_ids(self.security_id, self.sector)


@dataclass(frozen=True, slots=True)
class SectorSnapshot:
    portfolio_id: str
    taxonomy: str
    memberships: tuple[SectorMembership, ...]
    stamp: EvidenceStamp

    def __post_init__(self) -> None:
        validate_ids(self.portfolio_id, self.taxonomy)
        if (
            type(self.memberships) is not tuple
            or len(self.memberships) > 257
            or any(
                type(row) is not SectorMembership for row in self.memberships
            )
        ):
            raise ContractError(
                "bounded immutable sector memberships required"
            )


@dataclass(frozen=True, slots=True)
class RiskInputs:
    run_id: str
    portfolio_id: str
    security_id: str
    portfolio: PortfolioSnapshot | None = None
    market: MarketSnapshot | None = None
    sectors: SectorSnapshot | None = None

    def __post_init__(self) -> None:
        validate_ids(self.run_id, self.portfolio_id, self.security_id)


@dataclass(frozen=True, slots=True)
class RiskCertification:
    run_id: str
    manifest_digest: str
    policy_digest: str
    inputs_digest: str

    def __post_init__(self) -> None:
        validate_ids(self.run_id)
        validate_digests(
            self.manifest_digest, self.policy_digest, self.inputs_digest
        )


@dataclass(frozen=True, slots=True)
class RiskIssue:
    rule: RiskRule | None
    reason: RiskReason


@dataclass(frozen=True, slots=True)
class RiskViolation:
    constraint: RiskConstraint
    observed: Decimal
    evidence: tuple[EvidenceRef, ...]


@dataclass(frozen=True, slots=True)
class VerifiedPosition:
    quantity: Decimal
    stamp: EvidenceStamp
    available_quantity: Decimal | None = None
    unit_cost: Decimal | None = None


@dataclass(frozen=True, slots=True)
class RiskAssessment:
    run_id: str
    security_id: str | None
    portfolio_id: str | None
    policy_id: str | None
    policy_version: str | None
    status: RiskStatus
    violations: tuple[RiskViolation, ...]
    not_evaluable: tuple[RiskIssue, ...]
    checks: tuple[RiskRule, ...]
    certification: RiskCertification | None
    quantity: Decimal | None
    digest: str
    current_position: VerifiedPosition | None = None
    constraints: tuple[RiskConstraint, ...] = ()
    position_order: PositionOrder | None = None

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def check_currency(value: str) -> None:
    if not isinstance(value, str) or re.fullmatch("[A-Z]{3}", value) is None:
        raise ContractError("three-letter currency required")
