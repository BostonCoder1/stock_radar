"""Structured explanations assembled from validated research artifacts."""

from dataclasses import dataclass
from decimal import Decimal

from stock_radar.agents.harness.contracts import Role
from stock_radar.agents.harness.evidence import (
    Action,
    DecisionProposal,
    PositionOrder,
)
from stock_radar.agents.harness.state import RunResult, StopReason
from stock_radar.agents.risk.contracts import RiskAssessment


_NO_AUTHORIZATION = "The available evidence cannot authorize a change."


@dataclass(frozen=True, slots=True)
class ExplanationEvidence:
    role: Role
    statement: str
    citation_ids: tuple[str, ...]
    stance: str


@dataclass(frozen=True, slots=True)
class DecisionExplanation:
    action: Action
    primary_reason: str
    evidence: tuple[ExplanationEvidence, ...]
    risk: RiskAssessment | None
    proposed_quantity: Decimal | None
    uncertainty: str
    limitations: tuple[str, ...]
    validation_status: str
    gate_status: StopReason | None
    version: str = "decision-explanation-v1"
    position_order: PositionOrder | None = None


def explain(
    run: RunResult | None,
    risk: RiskAssessment | None,
    evidence: tuple[ExplanationEvidence, ...],
    limitations: tuple[str, ...],
    status: str,
) -> DecisionExplanation:
    proposal = run.proposal if run else None
    action = proposal.action if proposal else Action.ABSTAIN
    order = proposal.position_order if proposal else None
    return DecisionExplanation(
        action,
        _decision_reason(action, order, evidence, limitations, risk, run),
        evidence,
        risk,
        proposed_quantity(proposal, risk),
        proposal.uncertainty if proposal else _NO_AUTHORIZATION,
        tuple(dict.fromkeys((*limitations, *_missing_position(risk)))),
        status,
        run.stop_reason if run else None,
        position_order=order,
    )


def _decision_reason(
    action: Action,
    order: PositionOrder | None,
    evidence: tuple[ExplanationEvidence, ...],
    limitations: tuple[str, ...],
    risk: RiskAssessment | None,
    run: RunResult | None,
) -> str:
    if order:
        return _position_reason(order, evidence)
    return _reason(
        action,
        evidence,
        (*limitations, *_risk_blockers(risk)),
        run.stop_reason if run else None,
    )


def proposed_quantity(
    proposal: DecisionProposal | None, risk: RiskAssessment | None
) -> Decimal | None:
    if proposal and proposal.position_order:
        return proposal.position_order.change
    return (
        risk.quantity
        if risk and proposal and proposal.action is Action.BUY
        else None
    )


def _position_reason(
    order: PositionOrder, evidence: tuple[ExplanationEvidence, ...]
) -> str:
    verb = {
        Action.SELL: "Close the verified long position",
        Action.TRIM: "Reduce the verified long position",
        Action.BUY: "Increase the verified long position",
        Action.HOLD: "Maintain the verified position",
    }[order.action]
    facts = " ".join(
        row.statement for row in evidence if row.stance == "support"
    )
    return f"{verb}. Certified change {order.change} shares, resulting position {order.residual} shares. {facts}".rstrip()


def _risk_blockers(risk: RiskAssessment | None) -> tuple[str, ...]:
    if risk is None:
        return ()
    return (
        *(
            f"{row.rule.value if row.rule else 'risk'}={row.reason.value}"
            for row in risk.not_evaluable
        ),
        *(
            f"{row.constraint.rule.value} violated at {row.observed}, policy limit {row.constraint.limit}"
            for row in risk.violations
        ),
    )


def _missing_position(risk: RiskAssessment | None) -> tuple[str, ...]:
    return (
        ("current_position_unverified",)
        if risk is None or risk.current_position is None
        else ()
    )


def _reason(
    action: Action,
    evidence: tuple[ExplanationEvidence, ...],
    limitations: tuple[str, ...],
    gate: StopReason | None,
) -> str:
    if action is Action.ABSTAIN:
        blockers = ", ".join(limitations) or (
            gate.value if gate else "no validated proposal"
        )
        return f"Abstain because the Decision is blocked by {blockers}."
    intent = {
        Action.BUY: "The cited evidence supports adding exposure",
        Action.HOLD: "The cited evidence supports leaving exposure unchanged",
        Action.AVOID: "The cited evidence supports avoiding new exposure",
    }[action]
    support = next(
        (row.statement for row in evidence if row.stance == "support"), None
    )
    if support:
        return f"{intent}. {support}"
    observed = " ".join(row.statement for row in evidence)
    return f"Selected {action.value} after reviewing the certified inputs. {observed}".rstrip()
