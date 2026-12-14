"""Pure, fail-closed evaluation of certified pre-trade risk inputs."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from decimal import (
    Context,
    Decimal,
    DecimalException,
    Inexact,
    ROUND_HALF_EVEN,
    localcontext,
)

from stock_radar.agents.harness.contracts import (
    ContractError,
    ResearchRunRequest,
)
from stock_radar.agents.harness.evidence import (
    Action,
    EvidenceRef,
    IdentityStatus,
    PORTFOLIO_VERSION,
    PositionOrder,
)
from stock_radar.agents.harness.state import Phase, RunState
from stock_radar.agents.tools.contracts import fingerprint

from .contracts import (
    EvidenceStamp,
    MarketSnapshot,
    MarkedPosition,
    PortfolioSnapshot,
    RiskAssessment,
    RiskCertification,
    RiskConstraint,
    RiskInputs,
    RiskIssue,
    RiskPolicy,
    RiskProposal,
    RiskReason,
    RiskRule,
    RiskStatus,
    RiskUnit,
    RiskViolation,
    VerifiedPosition,
    SectorSnapshot,
)

_UNITS = {
    RiskRule.SINGLE_POSITION: RiskUnit.NAV_FRACTION,
    RiskRule.SECTOR_CONCENTRATION: RiskUnit.NAV_FRACTION,
    RiskRule.GROSS_EXPOSURE: RiskUnit.NAV_FRACTION,
    RiskRule.NET_EXPOSURE: RiskUnit.NAV_FRACTION,
    RiskRule.MIN_PRICE: RiskUnit.CURRENCY_PER_SHARE,
    RiskRule.MIN_LIQUIDITY: RiskUnit.CURRENCY_PER_SESSION,
    RiskRule.MIN_COVERAGE: RiskUnit.SESSION_FRACTION,
    RiskRule.MAX_AGE: RiskUnit.SECONDS,
}
_MINIMUM = frozenset(
    {RiskRule.MIN_PRICE, RiskRule.MIN_LIQUIDITY, RiskRule.MIN_COVERAGE}
)
_EXACT = Context(prec=1024, rounding=ROUND_HALF_EVEN, traps=[Inexact])
_REPORT = Context(prec=50, rounding=ROUND_HALF_EVEN)


class _Rejected(ValueError):
    def __init__(
        self, reason: RiskReason, status: RiskStatus = RiskStatus.ERROR
    ) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.status = status


@dataclass(frozen=True, slots=True)
class _Measure:
    numerator: Decimal
    denominator: Decimal
    evidence: tuple[EvidenceRef, ...]


@dataclass(frozen=True, slots=True)
class _Projection:
    amounts: tuple[tuple[str, Decimal], ...]
    cash: Decimal
    nav: Decimal
    evidence: tuple[EvidenceRef, ...]


@dataclass(frozen=True, slots=True)
class _Measurements:
    entries: tuple[tuple[RiskRule, _Measure], ...] = ()
    projection: _Projection | None = None
    position: VerifiedPosition | None = None
    order: PositionOrder | None = None


@dataclass(frozen=True, slots=True)
class _Checks:
    status: RiskStatus
    violations: tuple[RiskViolation, ...] = ()
    issues: tuple[RiskIssue, ...] = ()
    verified: tuple[RiskRule, ...] = ()


def evaluate_risk(
    state: RunState,
    policy: RiskPolicy,
    proposal: RiskProposal,
    inputs: RiskInputs,
    *,
    certification: RiskCertification | None = None,
) -> RiskAssessment:
    return _evaluate_with_measures(
        state, policy, proposal, inputs, certification
    )[0]


def _evaluate_with_measures(
    state: RunState,
    policy: RiskPolicy,
    proposal: RiskProposal,
    inputs: RiskInputs,
    certification: RiskCertification | None,
) -> tuple[RiskAssessment, _Measurements]:
    _require_evaluation_contract(state, policy, proposal)
    outcome, measurements = _checked_measures(
        state, policy, proposal, inputs, certification
    )
    return (
        _assessment(
            state,
            policy,
            proposal,
            certification,
            outcome,
            measurements,
        ),
        measurements,
    )


def _checked_measures(
    state: RunState,
    policy: RiskPolicy,
    proposal: RiskProposal,
    inputs: RiskInputs,
    certification: RiskCertification | None,
) -> tuple[_Checks, _Measurements]:
    measurements = _Measurements()
    try:
        with localcontext(_EXACT):
            outcome, measurements = _evaluate(
                state, policy, proposal, inputs, certification
            )
    except _Rejected as error:
        outcome = _Checks(
            error.status, issues=(RiskIssue(None, error.reason),)
        )
    except (DecimalException, TypeError, ValueError, OverflowError):
        outcome = _Checks(
            RiskStatus.ERROR,
            issues=(RiskIssue(None, RiskReason.INVALID_INPUT),),
        )
    return outcome, measurements


def _require_evaluation_contract(
    state: RunState, policy: RiskPolicy, proposal: RiskProposal
) -> None:
    if (
        type(state) is not RunState
        or type(policy) is not RiskPolicy
        or type(proposal) is not RiskProposal
    ):
        raise ContractError("typed run, policy and proposed quantity required")


def _evaluate(
    state: RunState,
    policy: RiskPolicy,
    proposal: RiskProposal,
    inputs: RiskInputs,
    certification: RiskCertification | None,
) -> tuple[_Checks, _Measurements]:
    _scope(state, policy, proposal, inputs)
    _check_quantity(state, proposal)
    constraints = _constraints(policy)
    _validate_inputs(inputs, policy)
    if not isinstance(state.request, ResearchRunRequest):
        raise _Rejected(RiskReason.ARCHIVE_ONLY, RiskStatus.ABSTAIN)
    stamps = _stamps(inputs)
    _verify_evidence(state, stamps, state.request.as_of)
    _certify(state, policy, inputs, stamps, certification)
    data = _collect_measures(
        proposal, inputs, _age(stamps, state.request.as_of), certification
    )
    order = _position_order(state, proposal, inputs, data.position)
    return _apply(constraints, dict(data.entries)), replace(data, order=order)


def _collect_measures(
    proposal: RiskProposal,
    inputs: RiskInputs,
    age: _Measure | None,
    certification: RiskCertification | None,
) -> _Measurements:
    measures = _market_measures(inputs.market)
    projection = _portfolio_projection(proposal, inputs)
    measures.update(_portfolio_measures(projection, inputs.sectors))
    if age is not None:
        measures[RiskRule.MAX_AGE] = age
    return _Measurements(
        tuple(sorted(measures.items())),
        projection,
        (
            _verified_position(inputs.portfolio, proposal.security_id)
            if certification
            else None
        ),
    )


def _verified_position(
    portfolio: PortfolioSnapshot | None, security_id: str
) -> VerifiedPosition | None:
    if portfolio is None or portfolio.positions is None:
        return None
    holding = next(
        (row for row in portfolio.positions if row.security_id == security_id),
        None,
    )
    if holding is None:
        return VerifiedPosition(Decimal(0), portfolio.stamp, Decimal(0))
    return VerifiedPosition(
        holding.quantity,
        portfolio.stamp,
        holding.available_quantity,
        holding.unit_cost,
    )


def _position_order(
    state: RunState,
    proposal: RiskProposal,
    inputs: RiskInputs,
    position: VerifiedPosition | None,
) -> PositionOrder | None:
    if state.manifest.schema_version != PORTFOLIO_VERSION:
        if proposal.action is not None:
            raise _Rejected(RiskReason.INVALID_INPUT)
        return None
    portfolio = inputs.portfolio
    if position is None or portfolio is None or portfolio.positions is None:
        raise _Rejected(RiskReason.MISSING_INPUT, RiskStatus.ABSTAIN)
    if any(
        row.security_id != proposal.security_id for row in portfolio.positions
    ):
        raise _Rejected(RiskReason.SCOPE_MISMATCH)
    if proposal.action in (Action.AVOID, Action.ABSTAIN):
        if proposal.quantity == 0 and position.quantity >= 0:
            return None
        raise _Rejected(RiskReason.INVALID_INPUT)
    return _checked_order(state, proposal, portfolio, position, inputs.market)


def _checked_order(
    state: RunState,
    proposal: RiskProposal,
    portfolio: PortfolioSnapshot,
    position: VerifiedPosition,
    market: MarketSnapshot | None,
) -> PositionOrder:
    order = replace(
        _build_order(proposal, portfolio, position),
        cutoff=(
            state.request.as_of
            if isinstance(state.request, ResearchRunRequest)
            else None
        ),
        strategy_digest=state.manifest.strategy_digest,
    )
    if state.target is None or not order.admissible(
        state.manifest, state.target
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)
    if order.action is Action.BUY and (
        market is None
        or market.price is None
        or order.change * market.price > order.cash
    ):
        raise _Rejected(RiskReason.MISSING_INPUT, RiskStatus.ABSTAIN)
    return order


def _build_order(
    proposal: RiskProposal,
    portfolio: PortfolioSnapshot,
    position: VerifiedPosition,
) -> PositionOrder:
    if (
        proposal.action is None
        or portfolio.cash is None
        or position.available_quantity is None
        or position.stamp.observed_at is None
    ):
        raise _Rejected(RiskReason.MISSING_INPUT, RiskStatus.ABSTAIN)
    return PositionOrder(
        proposal.action,
        proposal.portfolio_id,
        proposal.security_id,
        position.quantity,
        position.available_quantity,
        proposal.quantity,
        portfolio.cash,
        portfolio.currency,
        position.stamp.observed_at,
        position.stamp.reference,
        position.unit_cost,
    )


def _scope(
    state: RunState,
    policy: RiskPolicy,
    proposal: RiskProposal,
    inputs: RiskInputs,
) -> None:
    if type(inputs) is not RiskInputs:
        raise _Rejected(RiskReason.INVALID_INPUT)
    if (
        state.phase is not Phase.RUNNING
        or state.active is not None
        or state.target is None
        or state.target.identity_status is not IdentityStatus.VERIFIED
        or state.target.security_id != proposal.security_id
        or (proposal.run_id, proposal.portfolio_id, proposal.security_id)
        != (
            state.request.run_id,
            policy.portfolio_id,
            state.request.security_id,
        )
        or (inputs.run_id, inputs.portfolio_id, inputs.security_id)
        != (proposal.run_id, proposal.portfolio_id, proposal.security_id)
    ):
        raise _Rejected(RiskReason.SCOPE_MISMATCH)


def _check_quantity(state: RunState, proposal: RiskProposal) -> None:
    if (
        not _decimal(proposal.quantity)
        and state.manifest.schema_version != PORTFOLIO_VERSION
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)


def _constraints(policy: RiskPolicy) -> dict[RiskRule, RiskConstraint]:
    result: dict[RiskRule, RiskConstraint] = {}
    for item in policy.constraints:
        if (
            type(item.rule) is not RiskRule
            or item.rule in result
            or item.unit is not _UNITS[item.rule]
        ):
            raise _Rejected(RiskReason.INVALID_INPUT)
        limit = _decimal(item.limit)
        if limit < 0 or (item.rule is RiskRule.MIN_COVERAGE and limit > 1):
            raise _Rejected(RiskReason.INVALID_INPUT)
        result[item.rule] = item
    return result


def _decimal(value: object) -> Decimal:
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or not -128 <= value.adjusted() <= 128
        or len(value.as_tuple().digits) > 128
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)
    return value


def _validate_inputs(inputs: RiskInputs, policy: RiskPolicy) -> None:
    if inputs.portfolio is not None:
        _check_portfolio(inputs.portfolio, policy)
    if inputs.market is not None:
        _check_market(inputs.market, inputs.security_id, policy)
    if inputs.sectors is not None:
        _check_sectors(inputs.sectors, policy)


def _check_portfolio(data: PortfolioSnapshot, policy: RiskPolicy) -> None:
    if (
        type(data) is not PortfolioSnapshot
        or type(data.stamp) is not EvidenceStamp
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)
    if (data.portfolio_id, data.currency) != (
        policy.portfolio_id,
        policy.currency,
    ):
        raise _Rejected(RiskReason.SCOPE_MISMATCH)
    if data.cash is not None:
        _decimal(data.cash)
    positions = data.positions or ()
    if len({row.security_id for row in positions}) != len(positions):
        raise _Rejected(RiskReason.INVALID_INPUT)
    for row in positions:
        if not _decimal(row.quantity) or _decimal(row.mark) <= 0:
            raise _Rejected(RiskReason.INVALID_INPUT)


def _check_market(
    data: MarketSnapshot, security_id: str, policy: RiskPolicy
) -> None:
    if (
        type(data) is not MarketSnapshot
        or type(data.stamp) is not EvidenceStamp
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)
    if (data.security_id, data.currency) != (security_id, policy.currency):
        raise _Rejected(RiskReason.SCOPE_MISMATCH)
    if data.price is not None and _decimal(data.price) <= 0:
        raise _Rejected(RiskReason.INVALID_INPUT)
    if data.traded_notional is not None and _decimal(data.traded_notional) < 0:
        raise _Rejected(RiskReason.INVALID_INPUT)
    _coverage(data.observed_sessions, data.expected_sessions)


def _check_sectors(data: SectorSnapshot, policy: RiskPolicy) -> None:
    if (
        type(data) is not SectorSnapshot
        or type(data.stamp) is not EvidenceStamp
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)
    if data.portfolio_id != policy.portfolio_id:
        raise _Rejected(RiskReason.SCOPE_MISMATCH)
    if len({row.security_id for row in data.memberships}) != len(
        data.memberships
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)


def _coverage(observed: int | None, expected: int | None) -> None:
    if observed is not None and (
        type(observed) is not int or not 0 <= observed <= 1000000
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)
    if expected is not None and (
        type(expected) is not int or not 1 <= expected <= 1000000
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)
    if observed is not None and expected is not None and observed > expected:
        raise _Rejected(RiskReason.INVALID_INPUT)


def _stamps(inputs: RiskInputs) -> tuple[EvidenceStamp, ...]:
    return tuple(
        snapshot.stamp
        for snapshot in (inputs.portfolio, inputs.market, inputs.sectors)
        if snapshot is not None
    )


def _verify_evidence(
    state: RunState, stamps: tuple[EvidenceStamp, ...], cutoff: datetime
) -> None:
    registered = {ref.evidence_id: ref for ref in state.references}
    revisions: dict[tuple[str, str], str] = {}
    for stamp in stamps:
        ref = stamp.reference
        _verify_stamp(state, stamp, cutoff)
        if registered.get(ref.evidence_id) != ref:
            raise _Rejected(RiskReason.UNREGISTERED_EVIDENCE)
        key = (ref.source_id, ref.record_locator)
        if revisions.setdefault(key, ref.revision_id) != ref.revision_id:
            raise _Rejected(RiskReason.REVISION_CONFLICT)


def _verify_stamp(
    state: RunState, stamp: EvidenceStamp, cutoff: datetime
) -> None:
    ref = stamp.reference
    assert state.target is not None
    _reference_scope(state, ref)
    if not ref.is_admissible(state.manifest):
        raise _Rejected(RiskReason.PIT_INELIGIBLE, RiskStatus.ABSTAIN)
    observed = stamp.observed_at
    if observed is not None and observed > cutoff:
        raise _Rejected(RiskReason.PIT_INELIGIBLE, RiskStatus.ABSTAIN)
    if (
        observed is not None
        and ref.known_at is not None
        and observed > ref.known_at
    ):
        raise _Rejected(RiskReason.INVALID_INPUT)


def _reference_scope(state: RunState, ref: EvidenceRef) -> None:
    assert state.target is not None
    if (
        ref.security_id != state.target.security_id
        or ref.issuer_cik != state.target.issuer_cik
        or ref.identity_status is not IdentityStatus.VERIFIED
        or ref.dataset_digest != state.manifest.dataset_digest
        or ref.dataset_manifest_id != state.manifest.dataset_manifest_id
        or (ref.policy_id, ref.policy_version)
        != (state.policy.policy_id, state.policy.version)
    ):
        raise _Rejected(RiskReason.SCOPE_MISMATCH)


def _certify(
    state: RunState,
    policy: RiskPolicy,
    inputs: RiskInputs,
    stamps: tuple[EvidenceStamp, ...],
    certification: RiskCertification | None,
) -> None:
    if certification is None:
        if stamps:
            raise _Rejected(
                RiskReason.MISSING_CERTIFICATION, RiskStatus.ABSTAIN
            )
        return
    expected = RiskCertification(
        state.request.run_id,
        fingerprint(asdict(state.manifest)),
        fingerprint(asdict(policy)),
        fingerprint(asdict(inputs)),
    )
    if (
        type(certification) is not RiskCertification
        or certification != expected
    ):
        raise _Rejected(RiskReason.SCOPE_MISMATCH)


def _market_measures(data: MarketSnapshot | None) -> dict[RiskRule, _Measure]:
    if data is None:
        return {}
    ref = (data.stamp.reference,)
    values = {}
    if data.price is not None:
        values[RiskRule.MIN_PRICE] = _Measure(data.price, Decimal(1), ref)
    if data.traded_notional is not None:
        values[RiskRule.MIN_LIQUIDITY] = _Measure(
            data.traded_notional, Decimal(1), ref
        )
    if (
        data.observed_sessions is not None
        and data.expected_sessions is not None
    ):
        values[RiskRule.MIN_COVERAGE] = _Measure(
            Decimal(data.observed_sessions),
            Decimal(data.expected_sessions),
            ref,
        )
    return values


def _portfolio_projection(
    proposal: RiskProposal,
    inputs: RiskInputs,
) -> _Projection | None:
    portfolio, market = inputs.portfolio, inputs.market
    if (
        portfolio is None
        or portfolio.cash is None
        or portfolio.positions is None
    ):
        return None
    nav = _nav(portfolio.cash, portfolio.positions)
    if market is None or market.price is None:
        return None
    projected = _project(proposal, portfolio.positions, market.price)
    evidence = (portfolio.stamp.reference, market.stamp.reference)
    cash = portfolio.cash - proposal.quantity * market.price
    return _Projection(tuple(sorted(projected.items())), cash, nav, evidence)


def _portfolio_measures(
    projection: _Projection | None,
    sectors: SectorSnapshot | None,
) -> dict[RiskRule, _Measure]:
    if projection is None:
        return {}
    projected = dict(projection.amounts)
    nav, evidence = projection.nav, projection.evidence
    values = _exposure_measurements(projected, nav, evidence)
    sector = _sector_measure(projected, nav, evidence, sectors)
    if sector is not None:
        values[RiskRule.SECTOR_CONCENTRATION] = sector
    return values


def _nav(cash: Decimal, positions: tuple[MarkedPosition, ...]) -> Decimal:
    nav = cash + sum(
        (row.quantity * row.mark for row in positions), Decimal(0)
    )
    if nav <= 0:
        raise _Rejected(RiskReason.INVALID_NAV)
    return nav


def _project(
    proposal: RiskProposal,
    positions: tuple[MarkedPosition, ...],
    price: Decimal,
) -> dict[str, Decimal]:
    target = next(
        (row for row in positions if row.security_id == proposal.security_id),
        None,
    )
    if target is not None and target.mark != price:
        raise _Rejected(RiskReason.SCOPE_MISMATCH)
    amounts = {row.security_id: row.quantity * row.mark for row in positions}
    amounts[proposal.security_id] = (
        amounts.get(proposal.security_id, Decimal(0))
        + proposal.quantity * price
    )
    return amounts


def _exposure_measurements(
    projected: dict[str, Decimal],
    nav: Decimal,
    evidence: tuple[EvidenceRef, ...],
) -> dict[RiskRule, _Measure]:
    return {
        RiskRule.SINGLE_POSITION: _Measure(
            max(map(abs, projected.values()), default=Decimal(0)),
            nav,
            evidence,
        ),
        RiskRule.GROSS_EXPOSURE: _Measure(
            sum(map(abs, projected.values()), Decimal(0)), nav, evidence
        ),
        RiskRule.NET_EXPOSURE: _Measure(
            abs(sum(projected.values(), Decimal(0))), nav, evidence
        ),
    }


def _sector_measure(
    projected: dict[str, Decimal],
    nav: Decimal,
    evidence: tuple[EvidenceRef, ...],
    data: SectorSnapshot | None,
) -> _Measure | None:
    if data is None:
        return None
    sector = {item.security_id: item.sector for item in data.memberships}
    totals: dict[str, Decimal] = {}
    for security, amount in projected.items():
        if not amount:
            continue
        group = sector.get(security)
        if group is None:
            return None
        totals[group] = totals.get(group, Decimal(0)) + abs(amount)
    return _Measure(
        max(totals.values(), default=Decimal(0)),
        nav,
        (*evidence, data.stamp.reference),
    )


def _age(
    stamps: tuple[EvidenceStamp, ...], cutoff: datetime
) -> _Measure | None:
    observed = tuple(
        item.observed_at for item in stamps if item.observed_at is not None
    )
    if not stamps or len(observed) != len(stamps):
        return None
    elapsed = cutoff - min(observed)
    return _Measure(
        _seconds(elapsed), Decimal(1), tuple(item.reference for item in stamps)
    )


def _seconds(age: timedelta) -> Decimal:
    return Decimal(age.days * 86400 + age.seconds) + Decimal(
        age.microseconds
    ).scaleb(-6)


def _apply(
    constraints: dict[RiskRule, RiskConstraint],
    measures: dict[RiskRule, _Measure],
) -> _Checks:
    issues: list[RiskIssue] = []
    verified: list[RiskRule] = []
    violations: list[RiskViolation] = []
    for key in sorted(_UNITS):
        rule, measure = constraints.get(key), measures.get(key)
        if rule is None:
            issues.append(RiskIssue(key, RiskReason.MISSING_LIMIT))
        elif measure is None:
            issues.append(_missing_measure(key))
        else:
            verified.append(key)
            if _breach(rule, measure):
                violations.append(_violation(rule, measure))
    status = _verdict(bool(violations), bool(issues))
    return _Checks(status, tuple(violations), tuple(issues), tuple(verified))


def _missing_measure(key: RiskRule) -> RiskIssue:
    reason = (
        RiskReason.MISSING_OBSERVATION_TIME
        if key is RiskRule.MAX_AGE
        else RiskReason.MISSING_INPUT
    )
    return RiskIssue(key, reason)


def _verdict(breached: bool, incomplete: bool) -> RiskStatus:
    if breached:
        return RiskStatus.VETO
    return RiskStatus.ABSTAIN if incomplete else RiskStatus.PASS


def _breach(rule: RiskConstraint, measure: _Measure) -> bool:
    bound = rule.limit * measure.denominator
    return (
        measure.numerator < bound
        if rule.rule in _MINIMUM
        else measure.numerator > bound
    )


def _violation(rule: RiskConstraint, measure: _Measure) -> RiskViolation:
    evidence = {ref.evidence_id: ref for ref in measure.evidence}
    with localcontext(_REPORT):
        observed = measure.numerator / measure.denominator
    return RiskViolation(
        rule, observed, tuple(evidence[key] for key in sorted(evidence))
    )


def _assessment(
    state: RunState,
    policy: RiskPolicy,
    proposal: RiskProposal,
    cert: RiskCertification | None,
    outcome: _Checks,
    measurements: _Measurements,
) -> RiskAssessment:
    result = RiskAssessment(
        state.request.run_id,
        state.request.security_id,
        policy.portfolio_id,
        policy.policy_id,
        policy.version,
        outcome.status,
        outcome.violations,
        outcome.issues,
        outcome.verified,
        cert if type(cert) is RiskCertification else None,
        _reported_quantity(proposal.quantity),
        "",
        measurements.position,
        policy.constraints,
        measurements.order if outcome.status is RiskStatus.PASS else None,
    )
    return replace(result, digest=fingerprint(asdict(result)))


def _reported_quantity(value: object) -> Decimal | None:
    return value if isinstance(value, Decimal) and value.is_finite() else None
