"""Settle versioned long-only decisions against certified replay outcomes."""

from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, localcontext

from stock_radar.agents.harness.contracts import (
    ContractError,
    Experiment,
    RunManifest,
)
from stock_radar.agents.harness.evidence import (
    Action,
    EvidenceRef,
    PORTFOLIO_VERSION,
    PositionOrder,
)
from stock_radar.agents.risk.contracts import RiskRule
from stock_radar.agents.tools.contracts import canonical_json

from .contracts import (
    PRECISION,
    CertifiedOutcome,
    EvaluationCase,
    ExperimentManifest,
    FillPolicy,
    FrozenDecision,
    OutcomeBook,
)
from .scoring import certified_portfolio_window, execution_price


@dataclass(frozen=True, slots=True)
class PortfolioBalance:
    cash: Decimal
    owned: Decimal
    available: Decimal
    unit_cost: Decimal | None


@dataclass(frozen=True, slots=True)
class PortfolioOpening:
    portfolio_id: str
    security_id: str
    currency: str
    balance: PortfolioBalance
    observed_at: datetime
    reference: EvidenceRef


@dataclass(frozen=True, slots=True)
class PortfolioTransition:
    decision: FrozenDecision
    action: Action
    before: PortfolioBalance
    after: PortfolioBalance
    execution_price: Decimal | None
    fee: Decimal
    proceeds: Decimal
    realized_pnl: Decimal | None
    unrealized_pnl: Decimal | None
    opening_nav: Decimal
    closing_nav: Decimal
    outcome_digest: str


@dataclass(frozen=True, slots=True)
class PortfolioReplay:
    arm: Experiment
    experiment_digest: str
    outcome_digest: str
    opening: PortfolioOpening
    transitions: tuple[PortfolioTransition, ...]
    net_return: Decimal
    label: str = "SIMULATED"
    version: str = PORTFOLIO_VERSION

    def to_json(self) -> str:
        return canonical_json(asdict(self))


def evaluate_portfolio(
    manifest: ExperimentManifest,
    arm: Experiment,
    decisions: tuple[FrozenDecision, ...],
    outcomes: OutcomeBook,
    opening: PortfolioOpening,
) -> PortfolioReplay:
    validate_portfolio_opening(manifest, arm, opening)
    pairs = _ordered_windows(manifest, arm, decisions, outcomes)
    with localcontext(PRECISION):
        rows = _settle(manifest, opening.balance, pairs)
        net = rows[-1].closing_nav / rows[0].opening_nav - Decimal(1)
    return PortfolioReplay(
        arm, manifest.digest, outcomes.digest, opening, rows, net
    )


def validate_portfolio_opening(
    manifest: ExperimentManifest, arm: Experiment, opening: PortfolioOpening
) -> None:
    case = manifest.cases[0]
    scope = manifest.run_manifest(case.case_id, arm)
    ref = opening.reference
    if not _opening_in_scope(manifest, opening, case, scope, ref):
        raise ContractError("uncertified opening portfolio")
    _validate_balance(opening.balance)
    _check_opening_age(manifest, opening, case.as_of)


def _opening_in_scope(
    manifest: ExperimentManifest,
    opening: PortfolioOpening,
    case: EvaluationCase,
    scope: RunManifest,
    ref: EvidenceRef,
) -> bool:
    return not (
        manifest.schema_version != PORTFOLIO_VERSION
        or opening.portfolio_id != manifest.risk_policy.portfolio_id
        or opening.currency != manifest.fills.currency
        or opening.security_id != case.target.security_id
        or ref not in case.references
        or not ref.is_admissible(scope)
        or ref.security_id != opening.security_id
        or ref.known_at is None
        or not opening.observed_at <= ref.known_at <= case.as_of
    )


def _check_opening_age(
    manifest: ExperimentManifest, opening: PortfolioOpening, cutoff: datetime
) -> None:
    limit = next(
        (
            rule.limit
            for rule in manifest.risk_policy.constraints
            if rule.rule is RiskRule.MAX_AGE
        ),
        None,
    )
    elapsed = cutoff - opening.observed_at
    seconds = Decimal(elapsed.days * 86400 + elapsed.seconds) + Decimal(
        elapsed.microseconds
    ).scaleb(-6)
    if limit is None or seconds > limit:
        raise ContractError("opening portfolio exceeds permitted snapshot age")


def _validate_balance(balance: PortfolioBalance) -> None:
    amounts: tuple[Decimal, ...] = (
        balance.cash,
        balance.owned,
        balance.available,
    )
    if balance.unit_cost is not None:
        amounts += (balance.unit_cost,)
    if any(
        type(amount) is not Decimal or not amount.is_finite() or amount < 0
        for amount in amounts
    ):
        raise ContractError("invalid portfolio balances")
    if balance.available > balance.owned:
        raise ContractError("available shares exceed ownership")


def _ordered_windows(
    manifest: ExperimentManifest,
    arm: Experiment,
    decisions: tuple[FrozenDecision, ...],
    outcomes: OutcomeBook,
) -> tuple[tuple[FrozenDecision, CertifiedOutcome], ...]:
    expected = tuple(case.case_id for case in manifest.cases)
    selected = {row.case_id: row for row in decisions}
    windows = {row.window.case_id: row for row in outcomes.windows}
    if (
        outcomes.experiment_digest != manifest.digest
        or len(decisions) != len(expected)
        or selected.keys() != set(expected)
        or windows.keys() != set(expected)
        or any(row.arm is not arm for row in decisions)
    ):
        raise ContractError(
            "portfolio replay requires complete matched cases and windows"
        )
    return tuple((selected[key], windows[key]) for key in expected)


def _settle(
    manifest: ExperimentManifest,
    balance: PortfolioBalance,
    pairs: tuple[tuple[FrozenDecision, CertifiedOutcome], ...],
) -> tuple[PortfolioTransition, ...]:
    rows = []
    last_close = None
    target = manifest.cases[0].target.security_id
    for decision, outcome in pairs:
        case = manifest.opportunity(decision.case_id)
        if case.target.security_id != target or (
            last_close is not None and case.as_of < last_close
        ):
            raise ContractError(
                "portfolio replay requires one security and nonoverlapping windows"
            )
        row = _transition(manifest, balance, decision, outcome)
        rows.append(row)
        balance = row.after
        last_close = outcome.window.schedule[-1].closes_at
    return tuple(rows)


def _transition(
    manifest: ExperimentManifest,
    balance: PortfolioBalance,
    decision: FrozenDecision,
    outcome: CertifiedOutcome,
) -> PortfolioTransition:
    action, entry, mark = certified_portfolio_window(
        manifest, decision, outcome
    )
    order = _settled_order(action, decision)
    fill = _fill(manifest.fills, balance, order, entry)
    return _valued_transition(
        decision, action, balance, fill, entry, mark, outcome.approved_digest
    )


def _settled_order(
    action: Action, decision: FrozenDecision
) -> PositionOrder | None:
    proposal = decision.gate.proposal if decision.gate else None
    return (
        proposal.position_order
        if proposal and action is not Action.ABSTAIN
        else None
    )


_SETTLEMENT = tuple[
    PortfolioBalance, Decimal | None, Decimal, Decimal, Decimal | None
]


def _valued_transition(
    decision: FrozenDecision,
    action: Action,
    balance: PortfolioBalance,
    fill: _SETTLEMENT,
    entry: Decimal,
    mark: Decimal,
    outcome_digest: str,
) -> PortfolioTransition:
    after = fill[0]
    nav = balance.cash + balance.owned * entry
    if nav <= 0:
        raise ContractError("nonpositive opening NAV")
    unrealized = (
        (mark - after.unit_cost) * after.owned
        if after.unit_cost is not None
        else None
    )
    return PortfolioTransition(
        decision,
        action,
        balance,
        *fill,
        unrealized,
        nav,
        after.cash + after.owned * mark,
        outcome_digest,
    )


def _fill(
    policy: FillPolicy,
    balance: PortfolioBalance,
    order: PositionOrder | None,
    entry: Decimal,
) -> _SETTLEMENT:
    zero = Decimal(0)
    if order is None:
        return balance, None, zero, zero, zero
    if balance != PortfolioBalance(
        order.cash, order.owned, order.available, order.unit_cost
    ):
        raise ContractError(
            "certified order does not match carried cash and holdings"
        )
    if order.change == 0:
        return balance, None, zero, zero, zero
    price = execution_price(policy, entry, buying=order.change > 0)
    fee = policy.fee_per_side
    cash = balance.cash - order.change * price - fee
    basis, realized = _basis(balance, order, price, fee)
    after = _balance_after(balance, order, cash, basis)
    _validate_balance(after)
    proceeds = -order.change * price - fee if order.change < 0 else zero
    return after, price, fee, proceeds, realized


def _balance_after(
    balance: PortfolioBalance,
    order: PositionOrder,
    cash: Decimal,
    basis: Decimal | None,
) -> PortfolioBalance:
    return PortfolioBalance(
        cash, order.residual, balance.available + order.change, basis
    )


def _basis(
    balance: PortfolioBalance,
    order: PositionOrder,
    price: Decimal,
    fee: Decimal,
) -> tuple[Decimal | None, Decimal | None]:
    if order.change < 0:
        prior = balance.unit_cost
        gain = (
            -order.change * (price - prior) - fee
            if prior is not None
            else None
        )
        return prior if order.residual else None, gain
    if balance.owned and balance.unit_cost is None:
        return None, Decimal(0)
    amount = (
        (balance.unit_cost or Decimal(0)) * balance.owned
        + order.change * price
        + fee
    )
    return amount / order.residual, Decimal(0)
