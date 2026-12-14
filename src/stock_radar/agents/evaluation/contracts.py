"""Shared historical experiment, frozen decision and outcome contracts."""

from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Context, Decimal, ROUND_HALF_EVEN
from enum import StrEnum

from stock_radar.agents.decision.explanation import DecisionExplanation
from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    ResearchRunRequest,
    RunManifest,
    RunPolicy,
    utc,
    validate_count,
    validate_digests,
    validate_ids,
)
from stock_radar.agents.harness.evidence import (
    EvidenceRef,
    IdentityStatus,
    TargetVerification,
)
from stock_radar.agents.harness.state import RunResult
from stock_radar.agents.risk.contracts import (
    RiskAssessment,
    RiskPolicy,
    check_currency,
)
from stock_radar.agents.tools.contracts import fingerprint

VERSION = "8a-v1"
PRECISION = Context(prec=50, rounding=ROUND_HALF_EVEN)
SIMULATED = "SIMULATED"


class EvidenceOrigin(StrEnum):
    CERTIFIED_HISTORICAL = "certified_historical"
    CERTIFIED_SYNTHETIC = "certified_synthetic"


class DecisionIssue(StrEnum):
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    INVALID_EVIDENCE = "invalid_evidence"
    RISK_UNAVAILABLE = "risk_unavailable"
    RISK_VETO = "risk_veto"
    RISK_ERROR = "risk_error"
    EXECUTION_FAILURE = "execution_failure"


class OutcomeStatus(StrEnum):
    SCORED = "scored"
    NO_DECISION = "no_decision"
    MISSING_ENTRY = "missing_entry"
    MISSING_EXIT = "missing_exit"
    CAPITAL_LIMIT = "capital_limit"
    INVALID_OUTCOME = "invalid_outcome"


def finite_decimal(value: Decimal) -> None:
    if (
        type(value) is not Decimal
        or not value.is_finite()
        or len(value.as_tuple().digits) > 50
        or not -128 <= value.adjusted() <= 128
    ):
        raise ContractError("bounded finite Decimal required")


@dataclass(frozen=True, slots=True)
class BaselineRule:
    avoid_below: Decimal
    buy_above: Decimal
    minimum_eps_yoy_pct: Decimal | None = None

    def __post_init__(self) -> None:
        finite_decimal(self.avoid_below)
        finite_decimal(self.buy_above)
        if self.avoid_below > self.buy_above:
            raise ContractError("ordered return thresholds required")
        if self.minimum_eps_yoy_pct is not None:
            finite_decimal(self.minimum_eps_yoy_pct)


@dataclass(frozen=True, slots=True)
class FillPolicy:
    currency: str
    shares: int
    capital: Decimal
    horizon_sessions: int
    slippage: Decimal
    fee_per_side: Decimal

    def __post_init__(self) -> None:
        check_currency(self.currency)
        validate_count(self.shares, 1, 1_000_000)
        validate_count(self.horizon_sessions, 1, 252)
        for amount in (self.capital, self.slippage, self.fee_per_side):
            finite_decimal(amount)
        if (
            self.capital <= 0
            or not 0 <= self.slippage < 1
            or self.fee_per_side < 0
        ):
            raise ContractError("invalid funding or friction policy")


@dataclass(frozen=True, slots=True)
class EvaluationCase:
    case_id: str
    as_of: datetime
    signal_session: date
    target: TargetVerification
    references: tuple[EvidenceRef, ...]
    inputs_digest: str
    calendar_digest: str

    def __post_init__(self) -> None:
        validate_ids(self.case_id)
        validate_digests(self.inputs_digest, self.calendar_digest)
        object.__setattr__(self, "as_of", utc(self.as_of))
        if (
            type(self.signal_session) is not date
            or self.signal_session > self.as_of.date()
            or type(self.target) is not TargetVerification
            or self.target.identity_status is not IdentityStatus.VERIFIED
            or self.target.security_id is None
            or self.target.identity_date != self.as_of.date()
        ):
            raise ContractError(
                "certified decision clock and dated security required"
            )
        self._normalize_references()

    def _normalize_references(self) -> None:
        _typed_tuple(self.references, EvidenceRef, 128)
        ids = tuple(ref.evidence_id for ref in self.references)
        if len(set(ids)) != len(ids):
            raise ContractError("duplicate opportunity evidence")
        object.__setattr__(
            self,
            "references",
            tuple(sorted(self.references, key=lambda ref: ref.evidence_id)),
        )


@dataclass(frozen=True, slots=True)
class ArmProtocol:
    arm: Experiment
    policy: RunPolicy
    calculator: str
    model: str
    prompt: str
    seed: int | None = None

    def __post_init__(self) -> None:
        if (
            type(self.arm) is not Experiment
            or type(self.policy) is not RunPolicy
        ):
            raise ContractError("typed experiment arm and policy required")
        validate_ids(self.calculator, self.model, self.prompt)
        if self.seed is not None:
            validate_count(self.seed)


@dataclass(frozen=True, slots=True)
class ExperimentManifest:
    dataset_manifest_id: str
    dataset_digest: str
    strategy_digest: str
    schema_version: str
    code_version: str
    origin: EvidenceOrigin
    risk_policy: RiskPolicy
    baseline: BaselineRule
    fills: FillPolicy
    arms: tuple[ArmProtocol, ...]
    cases: tuple[EvaluationCase, ...]

    def __post_init__(self) -> None:
        validate_ids(
            self.dataset_manifest_id, self.schema_version, self.code_version
        )
        validate_digests(self.dataset_digest, self.strategy_digest)
        _check_protocol(self)
        object.__setattr__(
            self, "arms", tuple(sorted(self.arms, key=lambda row: row.arm))
        )
        object.__setattr__(
            self,
            "cases",
            tuple(
                sorted(self.cases, key=lambda row: (row.as_of, row.case_id))
            ),
        )

    @property
    def digest(self) -> str:
        return fingerprint((VERSION, asdict(self)))

    def opportunity(self, case_id: str) -> EvaluationCase:
        case = next(
            (row for row in self.cases if row.case_id == case_id), None
        )
        if case is None:
            raise ContractError("unknown evaluation opportunity")
        return case

    def run_manifest(self, case_id: str, arm: Experiment) -> RunManifest:
        case = self.opportunity(case_id)
        if type(arm) is not Experiment:
            raise ContractError("typed experiment arm required")
        version = next(row for row in self.arms if row.arm is arm)
        request = self._research_request(case, arm)
        return RunManifest(
            request,
            self.dataset_digest,
            self.strategy_digest,
            version.policy,
            self.schema_version,
            self.code_version,
            version.calculator,
            version.model,
            version.prompt,
            version.seed,
        )

    def _research_request(
        self, case: EvaluationCase, arm: Experiment
    ) -> ResearchRunRequest:
        security = case.target.security_id
        assert security is not None
        return ResearchRunRequest(
            fingerprint((self.digest, case.case_id, arm)),
            security,
            case.as_of,
            arm,
            self.dataset_manifest_id,
            self.strategy_digest,
        )


def _typed_tuple(
    rows: tuple[object, ...], item_type: type[object], cap: int
) -> None:
    if (
        type(rows) is not tuple
        or len(rows) > cap
        or any(type(row) is not item_type for row in rows)
    ):
        raise ContractError("bounded immutable records required")


def _check_protocol(manifest: ExperimentManifest) -> None:
    if (
        type(manifest.origin) is not EvidenceOrigin
        or type(manifest.risk_policy) is not RiskPolicy
        or type(manifest.baseline) is not BaselineRule
        or type(manifest.fills) is not FillPolicy
        or manifest.risk_policy.currency != manifest.fills.currency
    ):
        raise ContractError(
            "typed and currency-aligned evaluation protocol required"
        )
    _check_arms(manifest)
    _check_cases(manifest)


def _check_arms(manifest: ExperimentManifest) -> None:
    _typed_tuple(manifest.cases, EvaluationCase, 256)
    _typed_tuple(manifest.arms, ArmProtocol, len(Experiment))
    if (
        set(row.arm for row in manifest.arms) != set(Experiment)
        or not manifest.cases
    ):
        raise ContractError(
            "all arms and at least one decision opportunity required"
        )
    if (
        len(
            {
                (row.policy.policy_id, row.policy.version)
                for row in manifest.arms
            }
        )
        != 1
    ):
        raise ContractError("shared harness policy identity required")
    _validate_arm_manifests(manifest)


def _validate_arm_manifests(manifest: ExperimentManifest) -> None:
    for arm in manifest.arms:
        manifest.run_manifest(manifest.cases[0].case_id, arm.arm)


def _check_cases(manifest: ExperimentManifest) -> None:
    if len({row.case_id for row in manifest.cases}) != len(manifest.cases):
        raise ContractError("unique case IDs required")
    clocks = {(row.as_of, row.target.security_id) for row in manifest.cases}
    if len(clocks) != len(manifest.cases):
        raise ContractError("duplicate decision opportunity")
    if any(
        row.target.dataset_digest != manifest.dataset_digest
        for row in manifest.cases
    ):
        raise ContractError("opportunity dataset mismatch")


@dataclass(frozen=True, slots=True)
class FrozenDecision:
    experiment_digest: str
    case_id: str
    arm: Experiment
    gate: RunResult | None
    risk: RiskAssessment | None
    issue: DecisionIssue | None = None
    selection_status: str | None = None
    selection_digest: str | None = None
    explanation: DecisionExplanation | None = None


@dataclass(frozen=True, slots=True)
class TradingSession:
    session: date
    opens_at: datetime
    closes_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "opens_at", utc(self.opens_at))
        object.__setattr__(self, "closes_at", utc(self.closes_at))
        if type(self.session) is not date or self.opens_at >= self.closes_at:
            raise ContractError("invalid exchange session")
        if self.opens_at.date() != self.session:
            raise ContractError("session label must match UTC open date")


@dataclass(frozen=True, slots=True)
class OutcomeQuote:
    session: date
    open_price: Decimal | None
    close_price: Decimal | None
    reference: EvidenceRef

    def __post_init__(self) -> None:
        if (
            type(self.session) is not date
            or type(self.reference) is not EvidenceRef
        ):
            raise ContractError("dated, source-linked quote required")
        for amount in (self.open_price, self.close_price):
            if amount is not None:
                finite_decimal(amount)
                if amount <= 0:
                    raise ContractError(
                        "strictly positive outcome quotes required"
                    )


@dataclass(frozen=True, slots=True)
class OutcomeWindow:
    case_id: str
    security_id: str
    currency: str
    origin: EvidenceOrigin
    adjustment: str
    schedule: tuple[TradingSession, ...]
    quotes: tuple[OutcomeQuote, ...]

    def __post_init__(self) -> None:
        validate_ids(self.case_id, self.security_id)
        check_currency(self.currency)
        if (
            type(self.origin) is not EvidenceOrigin
            or self.adjustment != "unadjusted"
        ):
            raise ContractError("certified unadjusted outcome series required")
        _typed_tuple(self.schedule, TradingSession, 252)
        _typed_tuple(self.quotes, OutcomeQuote, 252)
        if len({row.session for row in self.quotes}) != len(self.quotes):
            raise ContractError("duplicate outcome session")
        object.__setattr__(
            self,
            "quotes",
            tuple(sorted(self.quotes, key=lambda row: row.session)),
        )

    @property
    def digest(self) -> str:
        return fingerprint(asdict(self))


@dataclass(frozen=True, slots=True)
class CertifiedOutcome:
    window: OutcomeWindow
    approved_digest: str

    def __post_init__(self) -> None:
        validate_digests(self.approved_digest)


@dataclass(frozen=True, slots=True)
class OutcomeBook:
    """Evaluator-only approval, shared across all arms of one experiment."""

    experiment_digest: str
    windows: tuple[CertifiedOutcome, ...]

    def __post_init__(self) -> None:
        validate_digests(self.experiment_digest)
        _typed_tuple(self.windows, CertifiedOutcome, 256)
        by_case = {row.window.case_id: row for row in self.windows}
        if len(by_case) != len(self.windows):
            raise ContractError(
                "multiple approved outcomes for one opportunity"
            )
        object.__setattr__(
            self, "windows", tuple(by_case[key] for key in sorted(by_case))
        )

    @property
    def digest(self) -> str:
        return fingerprint(
            (
                self.experiment_digest,
                tuple(
                    (row.window.case_id, row.approved_digest)
                    for row in self.windows
                ),
            )
        )
