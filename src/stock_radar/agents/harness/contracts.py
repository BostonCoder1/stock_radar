"""Validated configuration for a single, immutable research run."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import re

from stock_radar.ingestion.contracts.financial_fact import is_issuer_cik


class ContractError(ValueError):
    """The input does not satisfy the run contract."""


class Experiment(StrEnum):
    E1 = "E1"
    E2 = "E2"
    E3 = "E3"
    E4 = "E4"


class Role(StrEnum):
    BASELINE = "baseline"
    GENERALIST = "generalist"
    FUNDAMENTAL = "fundamental"
    TECHNICAL = "technical"
    SECTOR_MACRO = "sector_macro"
    RISK = "risk"
    DECISION = "decision"
    CRITIC = "critic"


_SPECIALISTS = frozenset(
    {
        Role.FUNDAMENTAL,
        Role.TECHNICAL,
        Role.SECTOR_MACRO,
        Role.RISK,
        Role.DECISION,
    }
)
_ARM_ROLES = {
    Experiment.E1: frozenset({Role.BASELINE}),
    Experiment.E2: frozenset({Role.GENERALIST}),
    Experiment.E3: _SPECIALISTS,
    Experiment.E4: _SPECIALISTS | {Role.CRITIC},
}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_MAX_COUNT = 2**31 - 1


def validate_ids(*values: str) -> None:
    if any(
        not isinstance(value, str) or not _ID.fullmatch(value)
        for value in values
    ):
        raise ContractError("invalid identifier")


def validate_digests(*values: str) -> None:
    if any(
        not isinstance(value, str) or not _DIGEST.fullmatch(value)
        for value in values
    ):
        raise ContractError("invalid SHA-256 digest")


def utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ContractError("timezone-aware datetime required")
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError) as error:
        raise ContractError("datetime outside UTC range") from error


def validate_count(
    value: int, minimum: int = 0, maximum: int = _MAX_COUNT
) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ContractError("integer outside permitted bounds")


def validate_id_tuple(values: tuple[str, ...]) -> None:
    if type(values) is not tuple:
        raise ContractError("immutable identifier tuple required")
    validate_ids(*values)
    if len(values) != len(set(values)):
        raise ContractError("duplicate identifier")


@dataclass(frozen=True, slots=True)
class ResearchRunRequest:
    run_id: str
    security_id: str
    as_of: datetime
    experiment_id: Experiment
    dataset_manifest_id: str
    strategy_config_id: str

    def __post_init__(self) -> None:
        validate_ids(
            self.run_id,
            self.security_id,
            self.dataset_manifest_id,
            self.strategy_config_id,
        )
        if not isinstance(self.experiment_id, Experiment):
            raise ContractError("invalid experiment arm")
        object.__setattr__(self, "as_of", utc(self.as_of))


@dataclass(frozen=True, slots=True)
class ArchiveWalkthroughRequest:
    run_id: str
    issuer_cik: str
    dataset_manifest_id: str
    strategy_config_id: str
    security_id: str | None = None

    def __post_init__(self) -> None:
        validate_ids(
            self.run_id, self.dataset_manifest_id, self.strategy_config_id
        )
        if not is_issuer_cik(self.issuer_cik):
            raise ContractError("positive ten-digit issuer CIK required")
        if self.security_id is not None:
            validate_ids(self.security_id)


RUN_REQUEST = ResearchRunRequest | ArchiveWalkthroughRequest


@dataclass(frozen=True, slots=True)
class RunPolicy:
    policy_id: str
    version: str
    max_steps: int
    max_tool_calls: int
    max_tokens: int
    max_wall_ms: int
    call_timeout_ms: int
    max_transient_retries: int
    max_critic_revisions: int
    allowed_roles: tuple[Role, ...]
    allowed_tool_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        validate_ids(self.policy_id, self.version)
        for budget in (
            self.max_steps,
            self.max_tool_calls,
            self.max_tokens,
            self.max_wall_ms,
            self.call_timeout_ms,
        ):
            validate_count(budget, 1)
        validate_count(self.max_transient_retries)
        validate_count(self.max_critic_revisions, maximum=1)
        validate_id_tuple(self.allowed_tool_ids)
        if type(self.allowed_roles) is not tuple or any(
            not isinstance(role, Role) for role in self.allowed_roles
        ):
            raise ContractError("immutable role tuple required")
        if len(set(self.allowed_roles)) != len(self.allowed_roles):
            raise ContractError("duplicate role")
        if self.max_critic_revisions and Role.CRITIC not in self.allowed_roles:
            raise ContractError("revision budget requires Critic permission")

    def validate_for(self, request: RUN_REQUEST) -> None:
        if isinstance(request, ArchiveWalkthroughRequest):
            return
        if not set(self.allowed_roles) <= _ARM_ROLES[request.experiment_id]:
            raise ContractError("role unavailable for experiment arm")
        if (
            self.max_critic_revisions
            and request.experiment_id is not Experiment.E4
        ):
            raise ContractError("Critic revisions require E4")


@dataclass(frozen=True, slots=True)
class RunManifest:
    request: RUN_REQUEST
    dataset_digest: str
    strategy_digest: str
    policy: RunPolicy
    schema_version: str
    code_version: str
    calculator_version: str
    model_id: str
    prompt_id: str
    seed: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(
            self.request, (ResearchRunRequest, ArchiveWalkthroughRequest)
        ):
            raise ContractError("typed manifest request required")
        if not isinstance(self.policy, RunPolicy):
            raise ContractError("typed manifest policy required")
        validate_digests(self.dataset_digest, self.strategy_digest)
        validate_ids(
            self.schema_version,
            self.code_version,
            self.calculator_version,
            self.model_id,
            self.prompt_id,
        )
        if self.seed is not None:
            validate_count(self.seed)
        self.policy.validate_for(self.request)

    @property
    def dataset_manifest_id(self) -> str:
        return self.request.dataset_manifest_id
