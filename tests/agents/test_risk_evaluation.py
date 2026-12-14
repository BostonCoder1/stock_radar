"""Certified synthetic cases for the hard risk policy evaluator."""

from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from typing import cast

import pytest

from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import (
    AgentFinding,
    EvidenceRef,
    FindingStatus,
    IdentityStatus,
    PitStatus,
)
from stock_radar.agents.harness.state import (
    EventKind,
    RunState,
    StepEvent,
    advance,
)
from stock_radar.agents.risk.contracts import (
    EvidenceStamp,
    MarketSnapshot,
    MarkedPosition,
    PortfolioSnapshot,
    RiskCertification,
    RiskConstraint,
    RiskInputs,
    RiskAssessment,
    RiskPolicy,
    RiskProposal,
    RiskReason,
    RiskRule,
    RiskStatus,
    RiskUnit,
    SectorMembership,
    SectorSnapshot,
)
from stock_radar.agents.risk.evaluation import evaluate_risk
from stock_radar.agents.tools.contracts import fingerprint
from test_tool_gateway import AAPL, CUTOFF, clock, running

CIK = "0000320193"
PORTFOLIO = "paper-fixture"
OTHER = "fixture-other"
CONSTRAINTS = (
    RiskConstraint(
        RiskRule.SINGLE_POSITION, Decimal(".3"), RiskUnit.NAV_FRACTION
    ),
    RiskConstraint(
        RiskRule.SECTOR_CONCENTRATION, Decimal(".4"), RiskUnit.NAV_FRACTION
    ),
    RiskConstraint(
        RiskRule.GROSS_EXPOSURE, Decimal(".4"), RiskUnit.NAV_FRACTION
    ),
    RiskConstraint(
        RiskRule.NET_EXPOSURE, Decimal(".2"), RiskUnit.NAV_FRACTION
    ),
    RiskConstraint(
        RiskRule.MIN_PRICE, Decimal(10), RiskUnit.CURRENCY_PER_SHARE
    ),
    RiskConstraint(
        RiskRule.MIN_LIQUIDITY, Decimal(200000), RiskUnit.CURRENCY_PER_SESSION
    ),
    RiskConstraint(
        RiskRule.MIN_COVERAGE, Decimal(".95"), RiskUnit.SESSION_FRACTION
    ),
    RiskConstraint(RiskRule.MAX_AGE, Decimal(60), RiskUnit.SECONDS),
)


def _stamp(state: RunState, key: str, defect: str) -> EvidenceStamp:
    availability = _known_at(key, defect)
    unknown = defect == "unknown" and key == "market"
    ref = EvidenceRef(
        key,
        "fixture",
        "v2" if key == "market" else "v1",
        "one" if defect == "revision" else key,
        state.manifest.dataset_manifest_id,
        state.manifest.dataset_digest,
        state.policy.policy_id,
        state.policy.version,
        AAPL,
        CIK,
        True,
        IdentityStatus.VERIFIED,
        PitStatus.PIT_UNKNOWN if unknown else PitStatus.PIT_ELIGIBLE,
        None if unknown else availability,
    )
    return EvidenceStamp(ref, CUTOFF - timedelta(seconds=60))


def _known_at(key: str, defect: str) -> datetime:
    availability = CUTOFF
    if defect == "future" and key == "market":
        availability += timedelta(seconds=1)
    return availability


def _inputs(state: RunState, defect: str) -> RiskInputs:
    return RiskInputs(
        state.request.run_id,
        PORTFOLIO,
        AAPL,
        _portfolio(state, defect),
        _market(state, defect),
        _sectors(state, defect),
    )


def _portfolio(state: RunState, defect: str) -> PortfolioSnapshot:
    positions = (
        MarkedPosition(AAPL, Decimal(20), Decimal(10)),
        MarkedPosition(OTHER, Decimal(-10), Decimal(10)),
    )
    return PortfolioSnapshot(
        PORTFOLIO,
        "USD",
        Decimal(900),
        positions,
        _stamp(state, "portfolio", defect),
    )


def _market(state: RunState, defect: str) -> MarketSnapshot:
    return MarketSnapshot(
        AAPL,
        "USD",
        Decimal(10),
        Decimal(200000),
        19,
        20,
        _stamp(state, "market", defect),
    )


def _sectors(state: RunState, defect: str) -> SectorSnapshot:
    members = (
        SectorMembership(AAPL, "fixture-sector"),
        SectorMembership(OTHER, "fixture-sector"),
    )
    return SectorSnapshot(
        PORTFOLIO,
        "fixture-taxonomy",
        members,
        _stamp(state, "sectors", defect),
    )


def _register(state: RunState, inputs: RiskInputs) -> RunState:
    refs = tuple(
        row.stamp.reference
        for row in (inputs.portfolio, inputs.market, inputs.sectors)
        if row is not None
        and row.stamp.reference.is_admissible(state.manifest)
    )
    event = StepEvent(
        state.request.run_id,
        "register-risk",
        state.next_sequence,
        EventKind.REGISTER_EVIDENCE,
        reference_ids=tuple(ref.evidence_id for ref in refs),
    )
    return advance(state, event, references=refs, clock=clock)


_CASE = tuple[RunState, RiskPolicy, RiskProposal, RiskInputs]


def _fixture(historical: bool = True, defect: str = "") -> _CASE:
    state = running(historical=historical, cik=CIK, security=AAPL)
    data = _inputs(state, defect)
    policy = RiskPolicy("fixture-policy", "v1", PORTFOLIO, "USD", CONSTRAINTS)
    proposal = RiskProposal(state.request.run_id, PORTFOLIO, AAPL, Decimal(10))
    return _register(state, data), policy, proposal, data


def _cert(
    state: RunState, policy: RiskPolicy, data: RiskInputs
) -> RiskCertification:
    return RiskCertification(
        state.request.run_id,
        fingerprint(asdict(state.manifest)),
        fingerprint(asdict(policy)),
        fingerprint(asdict(data)),
    )


def _assess(
    state: RunState,
    policy: RiskPolicy,
    proposal: RiskProposal,
    data: RiskInputs,
) -> RiskAssessment:
    return evaluate_risk(
        state, policy, proposal, data, certification=_cert(state, policy, data)
    )


def test_inclusive_boundaries_pass_with_registered_evidence_and_replay() -> (
    None
):
    case = _fixture()
    first = _assess(*case)
    assert first.status is RiskStatus.PASS
    assert first.checks == tuple(sorted(RiskRule))
    assert first.certification is not None and not first.violations
    with localcontext() as ambient:
        ambient.prec = 2
        assert _assess(*case).to_json() == first.to_json()


@pytest.mark.parametrize(
    "key,limit,observed",
    [
        (RiskRule.SINGLE_POSITION, ".299", ".3"),
        (RiskRule.SECTOR_CONCENTRATION, ".39", ".4"),
        (RiskRule.GROSS_EXPOSURE, ".39", ".4"),
        (RiskRule.NET_EXPOSURE, ".19", ".2"),
        (RiskRule.MIN_PRICE, "10.01", "10"),
        (RiskRule.MIN_LIQUIDITY, "200001", "200000"),
        (RiskRule.MIN_COVERAGE, ".951", ".95"),
        (RiskRule.MAX_AGE, "59.999999", "60"),
    ],
)
def test_verified_violations_preserve_values_and_lineage(
    key: RiskRule, limit: str, observed: str
) -> None:
    state, policy, proposal, data = _fixture()
    constraints = tuple(
        replace(row, limit=Decimal(limit)) if row.rule is key else row
        for row in policy.constraints
    )
    result = _assess(
        state, replace(policy, constraints=constraints), proposal, data
    )
    (violation,) = result.violations
    assert (
        result.status is RiskStatus.VETO and violation.constraint.rule is key
    )
    assert violation.observed == Decimal(observed)
    assert violation.evidence
    assert set(violation.evidence) <= set(state.references)


def test_all_violations_are_sorted_and_advisory_cannot_override() -> None:
    state, policy, proposal, data = _fixture()
    policy = _tight_exposure_policy(policy)
    original = _assess(state, policy, proposal, data)
    assert original.status is RiskStatus.VETO
    assert [row.constraint.rule for row in original.violations] == [
        RiskRule.GROSS_EXPOSURE,
        RiskRule.NET_EXPOSURE,
    ]
    assert any(
        row.reason is RiskReason.MISSING_LIMIT
        for row in original.not_evaluable
    )
    opinion = _advisory()
    forged = evaluate_risk(state, policy, proposal, cast(RiskInputs, opinion))
    assert forged.status is RiskStatus.ERROR
    assert (
        _assess(state, policy, proposal, data).to_json() == original.to_json()
    )


def _tight_exposure_policy(policy: RiskPolicy) -> RiskPolicy:
    stricter = tuple(
        replace(row, limit=Decimal(0))
        for row in reversed(policy.constraints)
        if row.rule in (RiskRule.NET_EXPOSURE, RiskRule.GROSS_EXPOSURE)
    )
    return replace(policy, constraints=stricter)


def _advisory() -> AgentFinding:
    return AgentFinding(
        Role.RISK,
        FindingStatus.AVAILABLE,
        (),
        (),
        "Advisory only",
        CUTOFF,
        Decimal(0),
    )


@pytest.mark.parametrize(
    "defect,reason",
    [
        ("portfolio", RiskReason.MISSING_INPUT),
        ("cash", RiskReason.MISSING_INPUT),
        ("sectors", RiskReason.MISSING_INPUT),
        ("liquidity", RiskReason.MISSING_INPUT),
        ("limit", RiskReason.MISSING_LIMIT),
        ("certification", RiskReason.MISSING_CERTIFICATION),
    ],
)
def test_missing_inputs_or_limits_abstain(
    defect: str, reason: RiskReason
) -> None:
    state, policy, proposal, data = _fixture()
    policy, data = _remove(policy, data, defect)
    cert = None if defect == "certification" else _cert(state, policy, data)
    result = evaluate_risk(state, policy, proposal, data, certification=cert)
    assert result.status is RiskStatus.ABSTAIN
    assert any(row.reason is reason for row in result.not_evaluable)


def _remove(
    policy: RiskPolicy, data: RiskInputs, defect: str
) -> tuple[RiskPolicy, RiskInputs]:
    portfolio, market = data.portfolio, data.market
    assert portfolio is not None and market is not None
    if defect == "portfolio":
        data = replace(data, portfolio=None)
    if defect == "cash":
        data = replace(data, portfolio=replace(portfolio, cash=None))
    if defect == "sectors":
        data = replace(data, sectors=None)
    if defect == "liquidity":
        data = replace(data, market=replace(market, traded_notional=None))
    if defect == "limit":
        policy = replace(policy, constraints=())
    return policy, data


@pytest.mark.parametrize(
    "defect,status,reason",
    [
        ("unknown", RiskStatus.ABSTAIN, RiskReason.PIT_INELIGIBLE),
        ("future", RiskStatus.ABSTAIN, RiskReason.PIT_INELIGIBLE),
        ("revision", RiskStatus.ERROR, RiskReason.REVISION_CONFLICT),
    ],
)
def test_pit_and_competing_revisions_cannot_pass(
    defect: str, status: RiskStatus, reason: RiskReason
) -> None:
    outcome = _assess(*_fixture(defect=defect))
    assert (
        outcome.status is status and outcome.not_evaluable[0].reason is reason
    )
    assert not outcome.violations


def test_archive_cannot_pass() -> None:
    outcome = _assess(*_fixture(historical=False))
    assert outcome.status is RiskStatus.ABSTAIN
    assert outcome.not_evaluable[0].reason is RiskReason.ARCHIVE_ONLY


@pytest.mark.parametrize(
    "quantity", [Decimal(0), Decimal("NaN"), Decimal("Infinity"), True, 1.0]
)
def test_invalid_quantity_is_an_error(quantity: object) -> None:
    state, policy, proposal, data = _fixture()
    proposed = replace(proposal, quantity=cast(Decimal, quantity))
    outcome = _assess(state, policy, proposed, data)
    assert outcome.status is RiskStatus.ERROR
    assert outcome.not_evaluable[0].reason is RiskReason.INVALID_INPUT


@pytest.mark.parametrize(
    "field,value",
    [("security_id", "other"), ("portfolio_id", "other"), ("run_id", "other")],
)
def test_wrong_proposed_scope_is_rejected(field: str, value: str) -> None:
    state, policy, proposal, data = _fixture()
    params = {
        "security_id": proposal.security_id,
        "portfolio_id": proposal.portfolio_id,
        "run_id": proposal.run_id,
    }
    params[field] = value
    altered = RiskProposal(
        params["run_id"],
        params["portfolio_id"],
        params["security_id"],
        proposal.quantity,
    )
    outcome = _assess(state, policy, altered, data)
    assert outcome.status is RiskStatus.ERROR
    assert outcome.not_evaluable[0].reason is RiskReason.SCOPE_MISMATCH


def test_wrong_currency_and_unit_are_errors() -> None:
    state, policy, proposal, data = _fixture()
    assert data.market is not None
    market = replace(data.market, currency="EUR")
    assert (
        _assess(state, policy, proposal, replace(data, market=market)).status
        is RiskStatus.ERROR
    )
    rule = replace(policy.constraints[0], unit=RiskUnit.SECONDS)
    assert (
        _assess(
            state, replace(policy, constraints=(rule,)), proposal, data
        ).status
        is RiskStatus.ERROR
    )


def test_changed_inputs_require_exact_certification() -> None:
    state, policy, proposal, data = _fixture()
    cert = _cert(state, policy, data)
    outcome = evaluate_risk(
        state, policy, proposal, replace(data, market=None), certification=cert
    )
    assert outcome.status is RiskStatus.ERROR
    assert outcome.not_evaluable[0].reason is RiskReason.SCOPE_MISMATCH


def test_no_rounded_comparison_can_turn_a_breach_into_pass() -> None:
    state, policy, proposal, data = _fixture()
    specific = Decimal(
        ".299999999999999999999999999999999999999999999999999999"
    )
    rule = replace(policy.constraints[0], limit=specific)
    with localcontext() as ambient:
        ambient.prec = 4
        outcome = _assess(
            state, replace(policy, constraints=(rule,)), proposal, data
        )
    assert outcome.status is RiskStatus.VETO
    assert outcome.violations[0].observed == Decimal(".3")


def test_single_position_limit_covers_another_held_security() -> None:
    state, policy, proposal, data = _fixture()
    constraint = replace(CONSTRAINTS[0], limit=Decimal(".05"))
    policy = replace(policy, constraints=(constraint,))
    proposed = replace(proposal, quantity=Decimal(-19))
    outcome = _assess(state, policy, proposed, data)
    assert outcome.status is RiskStatus.VETO
    assert outcome.violations[0].observed == Decimal(".1")


def test_unregistered_market_revision_cannot_be_evaluated() -> None:
    state, policy, proposal, data = _fixture()
    assert data.market is not None
    stamp = data.market.stamp
    competing = replace(stamp.reference, revision_id="absent")
    market = replace(data.market, stamp=replace(stamp, reference=competing))
    result = _assess(state, policy, proposal, replace(data, market=market))
    assert result.status is RiskStatus.ERROR
    assert result.not_evaluable[0].reason is RiskReason.UNREGISTERED_EVIDENCE


@pytest.mark.parametrize(
    "kind", ["negative_nav", "invalid_price", "invalid_coverage"]
)
def test_invalid_snapshot_bounds_cannot_pass(kind: str) -> None:
    state, policy, proposal, data = _fixture()
    market, portfolio = data.market, data.portfolio
    assert market is not None and portfolio is not None
    if kind == "negative_nav":
        data = replace(data, portfolio=replace(portfolio, cash=Decimal(-1000)))
    elif kind == "invalid_price":
        data = replace(data, market=replace(market, price=Decimal(0)))
    else:
        data = replace(data, market=replace(market, observed_sessions=21))
    result = _assess(state, policy, proposal, data)
    assert result.status is RiskStatus.ERROR
    reason = (
        RiskReason.INVALID_NAV
        if kind == "negative_nav"
        else RiskReason.INVALID_INPUT
    )
    assert result.not_evaluable[0].reason is reason


def test_absent_production_inputs_remain_not_evaluable() -> None:
    state, policy, proposal, data = _fixture()
    empty = RiskInputs(data.run_id, data.portfolio_id, data.security_id)
    result = evaluate_risk(
        state, replace(policy, constraints=()), proposal, empty
    )
    assert result.status is RiskStatus.ABSTAIN
    assert len(result.not_evaluable) == 8 and not result.violations
