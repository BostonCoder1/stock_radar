"""Explicit non-certified LangGraph execution over actual historical evidence."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import Decimal
import json
from typing import Any, TypedDict, cast

from langgraph.graph import StateGraph, START, END
from langchain_core.runnables import RunnableConfig
from langsmith import tracing_context

from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.harness.model import (
    Model,
    ModelConfig,
    ModelRequest,
    OllamaModel,
    strict_json,
    InferenceError,
)
from stock_radar.agents.risk.contracts import (
    RiskConstraint,
    RiskRule,
    RiskUnit,
)
from stock_radar.agents.risk.evaluation import _apply, _Measure
from stock_radar.agents.tools.contracts import canonical_json
from stock_radar.agents.tools.historical import HistoricalResearchGateway
from stock_radar.ingestion.policy.research_eligibility import (
    ResearchEvidenceError,
    utc_timestamp,
)
from stock_radar.ingestion.policy.research_timing import HOLIDAYS
from .historical_contracts import (
    HistoricalRequest,
    FrozenHistoricalDecision,
    ResearchFinding,
    Record,
    VERSION,
    digest,
)


class HistoricalState(TypedDict, total=False):
    request: HistoricalRequest
    gateway: HistoricalResearchGateway
    model: Model
    claims: Record
    inputs: Record
    findings: tuple[ResearchFinding, ...]
    risk: Record
    action: str
    reason: str
    selected: tuple[str, ...]
    critic: Record
    error: str
    trace: list[Record]
    calls: list[Record]
    frozen: FrozenHistoricalDecision


class ScriptedHistoricalInterpreter:
    """Declared rules select responses from actual metrics; no fixed market inputs."""

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        data = json.loads(request.prompt.split("\n", 1)[1])
        role = data["role"]
        claims = data["claim_options"]
        ids = [row["id"] for row in claims]
        metrics = {row["metric"]: Decimal(row["value"]) for row in claims}
        if role == "fundamental":
            value = metrics.get(
                "eps_yoy_pct", metrics.get("eps_level", Decimal(0))
            )
            choice = (
                "SUPPORT"
                if value > 0
                else "DISSENT" if value < 0 else "NEUTRAL"
            )
            reason = (
                "fundamental_positive"
                if choice == "SUPPORT"
                else "fundamental_nonpositive"
            )
        elif role == "technical":
            value = metrics["return5"]
            choice = (
                "SUPPORT"
                if value > 0
                else "DISSENT" if value < 0 else "NEUTRAL"
            )
            reason = (
                "momentum_positive"
                if choice == "SUPPORT"
                else "momentum_nonpositive"
            )
        elif role == "critic":
            challenge = data["proposal"] == "BUY" and (
                data["filing_age_days"] > 365 or data["signals_disagree"]
            )
            choice = "CHALLENGE" if challenge else "ACCEPT"
            reason = (
                "stale_or_conflicting_support"
                if challenge
                else "supported_under_research_policy"
            )
        else:
            if data.get("revision_feedback"):
                choice = "HOLD"
                reason = "bounded_critic_revision"
            else:
                fundamental = metrics.get(
                    "eps_yoy_pct", metrics.get("eps_level", Decimal(0))
                )
                momentum = metrics["return5"]
                choice = (
                    "BUY"
                    if fundamental > 0 and momentum > 0
                    else (
                        "AVOID"
                        if fundamental <= 0 and momentum <= 0
                        else "HOLD"
                    )
                )
                reason = (
                    "aligned_positive"
                    if choice == "BUY"
                    else (
                        "aligned_nonpositive"
                        if choice == "AVOID"
                        else "signals_disagree"
                    )
                )
        return json.dumps(
            {
                "role": role,
                "choice": choice,
                "claim_ids": ids,
                "reason": reason,
            }
        )


_REASONS = frozenset(
    {
        "fundamental_positive",
        "fundamental_nonpositive",
        "momentum_positive",
        "momentum_nonpositive",
        "aligned_positive",
        "aligned_nonpositive",
        "signals_disagree",
        "stale_or_conflicting_support",
        "supported_under_research_policy",
        "bounded_critic_revision",
        "uncertain",
    }
)


def _call(
    state: HistoricalState, role: str, claims: list[Record], **extra: Any
) -> ResearchFinding:
    request = state["request"]
    choices = {
        "fundamental": ["SUPPORT", "DISSENT", "NEUTRAL"],
        "technical": ["SUPPORT", "DISSENT", "NEUTRAL"],
        "critic": ["ACCEPT", "CHALLENGE"],
    }.get(role, ["BUY", "HOLD", "AVOID", "ABSTAIN"])
    payload = {
        "label": request.label,
        "role": role,
        "ticker": request.ticker,
        "cutoff": request.cutoff.isoformat(),
        "claim_options": claims,
        **extra,
    }
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "role": {"type": "string", "enum": [role]},
            "choice": {"type": "string", "enum": choices},
            "claim_ids": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 8,
            },
            "reason": {"type": "string", "enum": sorted(_REASONS)},
        },
        "required": ["role", "choice", "claim_ids", "reason"],
    }
    config = ModelConfig(
        request.model or "scripted:historical-v1",
        f"{VERSION}-{role}",
        0,
        request.timeout_ms,
        512,
    )
    prompt = ModelRequest(
        config,
        "Interpret only supplied claims under the explicit research policy. Select citations; do not invent values.\n"
        + canonical_json(payload),
        canonical_json(schema),
    )
    raw = state["model"].generate(prompt, request.timeout_ms)
    reply = strict_json(raw)
    if not isinstance(reply, dict) or set(reply) != {
        "role",
        "choice",
        "claim_ids",
        "reason",
    }:
        raise ResearchEvidenceError("invalid_model_schema")
    ids = reply["claim_ids"]
    if (
        reply["role"] != role
        or reply["choice"] not in choices
        or not isinstance(ids, list)
        or not all(isinstance(value, str) for value in ids)
        or len(ids) != len(set(ids))
        or not set(ids) <= {row["id"] for row in claims}
        or not isinstance(reply["reason"], str)
        or reply["reason"] not in _REASONS
    ):
        raise ResearchEvidenceError("invalid_model_citations_or_action")
    if not ids and reply["choice"] not in ("ABSTAIN",):
        raise ResearchEvidenceError("missing_model_citations")
    state["calls"].append(
        {
            "role": role,
            "mode": request.mode,
            "model": config.model,
            "prompt_id": config.prompt_id,
            "input_digest": digest(payload),
            "reply_digest": digest(reply),
            "input_bytes": prompt.prompt_bytes,
            "token_reservation": prompt.reservation,
            "provider_token_consumption": None,
        }
    )
    return ResearchFinding(
        role, reply["choice"], tuple(ids), reply["reason"], request.label
    )


def _claim(
    metric: str, value: object, unit: str, sources: list[str], known_at: str
) -> Record:
    fields = {
        "metric": metric,
        "value": str(value),
        "unit": unit,
        "source_ids": sources,
        "available_at": known_at,
    }
    return {"id": digest(fields), **fields}


def _retrieve(state: HistoricalState) -> Record:
    state["trace"].append(
        {"stage": "retrieval", "label": state["request"].label}
    )
    try:
        gateway = state["gateway"]
        bundle = gateway.load()
        inputs = bundle.inputs
        technical = gateway.read("technical")
        fundamental = gateway.read("fundamental")
        sector = gateway.read("sector_macro")
        prices = technical["prices"]
        facts = fundamental["financial_facts"]
        claims: Record = {}
        if (
            prices
            and inputs["technical"]["five_observation_return"] is not None
        ):
            rows = prices[-6:]
            claim = _claim(
                "return5",
                inputs["technical"]["five_observation_return"],
                "fraction",
                [row["storage_id"] for row in rows],
                max(row["research_available_at"] for row in rows),
            )
            claims[claim["id"]] = claim
        eps = [
            row
            for row in facts
            if row["concept"] == "EarningsPerShareDiluted"
            and row.get("research_period_type") in ("quarter", "annual")
        ]
        chosen = sorted(
            eps,
            key=lambda row: (
                row["period_end"],
                row.get("research_period_type") == "quarter",
                row["research_valid_from"],
            ),
            reverse=True,
        )
        if chosen:
            current = chosen[0]
            claim = _claim(
                "eps_level",
                current["value"],
                current["unit"],
                [current["observation_id"]],
                current["research_available_at"],
            )
            claims[claim["id"]] = claim
            previous = [
                row
                for row in chosen[1:]
                if row["research_period_type"]
                == current["research_period_type"]
                and row["unit"] == current["unit"]
                and 330
                <= (
                    date.fromisoformat(current["period_end"])
                    - date.fromisoformat(row["period_end"])
                ).days
                <= 400
            ]
            if previous and Decimal(previous[0]["value"]) > 0:
                prior = previous[0]
                growth = (
                    Decimal(current["value"]) / Decimal(prior["value"]) - 1
                ) * 100
                claim = _claim(
                    "eps_yoy_pct",
                    growth,
                    "percent",
                    [current["observation_id"], prior["observation_id"]],
                    max(
                        current["research_available_at"],
                        prior["research_available_at"],
                    ),
                )
                claims[claim["id"]] = claim
            inputs["filing_age_days"] = (
                state["request"].cutoff.date()
                - date.fromisoformat(current["filing_date"])
            ).days
        inputs["sector_macro"] = sector
        return {"claims": claims, "inputs": inputs}
    except (ResearchEvidenceError, ValueError) as error:
        return {"error": str(error), "claims": {}, "inputs": {}}


def _specialists(state: HistoricalState) -> Record:
    request = state["request"]
    findings = []
    if state.get("error"):
        return {"findings": ()}
    if request.architecture in (Experiment.E3, Experiment.E4):
        try:
            for role, metrics in [
                ("fundamental", {"eps_level", "eps_yoy_pct"}),
                ("technical", {"return5"}),
            ]:
                options = [
                    row
                    for row in state["claims"].values()
                    if row["metric"] in metrics
                ]
                if options:
                    findings.append(_call(state, role, options))
        except (ValueError, InferenceError):
            return {
                "error": "model_failure_or_invalid_response",
                "findings": tuple(findings),
            }
    state["trace"].append(
        {
            "stage": "specialist_handoffs",
            "roles": [row.role for row in findings],
        }
    )
    return {"findings": tuple(findings)}


def assess_historical_risk(state: HistoricalState, quantity: int) -> Record:
    """Reuse the certified risk engine's eight deterministic numeric comparisons."""
    request = state["request"]
    market = state["gateway"].read("risk")
    prices = market["prices"]
    if not prices:
        return {
            "status": "abstain",
            "reason": "missing_market_evidence",
            "label": request.label,
        }
    latest = prices[-1]
    price = Decimal(latest["close"])
    notional = price * quantity
    rows = prices[-21:]
    first = date.fromisoformat(rows[0]["session_date"])
    last = date.fromisoformat(rows[-1]["session_date"])
    expected = sum(
        (first + timedelta(days=i)).weekday() < 5
        and (first + timedelta(days=i)).isoformat() not in HOLIDAYS
        for i in range((last - first).days + 1)
    )
    expected = max(21, expected)
    observed = utc_timestamp(latest["research_session_at"])
    if observed is None:
        return {
            "status": "abstain",
            "reason": "missing_market_time",
            "label": request.label,
        }
    age = Decimal(str((request.cutoff - observed).total_seconds()))
    exposure = abs(notional) / request.capital
    values = {
        RiskRule.SINGLE_POSITION: (
            exposure,
            request.max_position,
            RiskUnit.NAV_FRACTION,
        ),
        RiskRule.SECTOR_CONCENTRATION: (
            exposure,
            request.max_sector,
            RiskUnit.NAV_FRACTION,
        ),
        RiskRule.GROSS_EXPOSURE: (exposure, Decimal(1), RiskUnit.NAV_FRACTION),
        RiskRule.NET_EXPOSURE: (exposure, Decimal(1), RiskUnit.NAV_FRACTION),
        RiskRule.MIN_PRICE: (price, Decimal(1), RiskUnit.CURRENCY_PER_SHARE),
        RiskRule.MIN_LIQUIDITY: (
            price * Decimal(str(latest["volume"])),
            request.minimum_liquidity,
            RiskUnit.CURRENCY_PER_SESSION,
        ),
        RiskRule.MIN_COVERAGE: (
            Decimal(len(rows)) / expected,
            Decimal(1),
            RiskUnit.SESSION_FRACTION,
        ),
        RiskRule.MAX_AGE: (
            age,
            Decimal(request.max_market_age_seconds),
            RiskUnit.SECONDS,
        ),
    }
    constraints = {
        key: RiskConstraint(key, limit, unit)
        for key, (_, limit, unit) in values.items()
    }
    measures = {
        key: _Measure(value, Decimal(1), ())
        for key, (value, _, _) in values.items()
    }
    checked = _apply(constraints, measures)
    return {
        "label": request.label,
        "status": checked.status.value,
        "checks": [
            {
                "rule": key.value,
                "value": str(value),
                "limit": str(limit),
                "unit": unit.value,
            }
            for key, (value, limit, unit) in values.items()
        ],
        "violations": [
            row.constraint.rule.value for row in checked.violations
        ],
        "issues": [row.reason.value for row in checked.issues],
        "quantity": quantity,
        "price_storage_id": latest["storage_id"],
        "assumptions": [
            "Explicit simulated all-cash starting portfolio; no actual holdings are asserted.",
            "Sector concentration uses the conservative upper bound that all risky exposure shares one sector.",
            "Coverage uses the declared research calendar and is not exchange-certified.",
        ],
        "certification": None,
    }


def _risk(state: HistoricalState) -> Record:
    if state.get("error"):
        return {"risk": {"status": "abstain", "reason": "invalid_evidence"}}
    result = assess_historical_risk(state, state["request"].quantity)
    state["trace"].append(
        {"stage": "deterministic_risk", "status": result["status"]}
    )
    return {"risk": result}


def _decide(state: HistoricalState) -> Record:
    inputs = state["inputs"]
    request = state["request"]
    claims = list(state["claims"].values())
    if state.get("error"):
        return {"action": "ABSTAIN", "reason": state["error"], "selected": ()}
    if not inputs.get("identity"):
        return {
            "action": "ABSTAIN",
            "reason": "no_eligible_historical_prices",
            "selected": (),
        }
    if inputs["identity"].get("research_instrument_type") == "ETF":
        return {
            "action": "ABSTAIN",
            "reason": "benchmark_not_corporate_decision",
            "selected": (),
        }
    metrics = {row["metric"]: row for row in claims}
    if "return5" not in metrics:
        return {
            "action": "ABSTAIN",
            "reason": "insufficient_technical_history",
            "selected": (),
        }
    if "eps_level" not in metrics:
        return {
            "action": "ABSTAIN",
            "reason": "missing_eligible_fundamentals",
            "selected": (),
        }
    if state["risk"]["status"] != "pass":
        return {
            "action": "ABSTAIN",
            "reason": "risk_" + state["risk"]["status"],
            "selected": (),
        }
    try:
        if request.architecture is Experiment.E1:
            action = (
                "BUY"
                if Decimal(metrics["return5"]["value"]) > 0
                and Decimal(metrics["eps_level"]["value"]) > 0
                else "AVOID"
            )
            finding = ResearchFinding(
                "baseline",
                action,
                tuple(row["id"] for row in claims),
                "declared_historical_baseline",
                request.label,
            )
        else:
            role = (
                "generalist"
                if request.architecture is Experiment.E2
                else "decision"
            )
            state["gateway"].read(role)
            finding = _call(
                state,
                role,
                claims,
                handoffs=[asdict(row) for row in state["findings"]],
            )
        state["trace"].append(
            {"stage": "decision_proposal", "action": finding.choice}
        )
        return {
            "action": finding.choice,
            "reason": finding.reason,
            "selected": finding.claim_ids,
            "findings": (*state["findings"], finding),
        }
    except (ValueError, InferenceError):
        return {
            "action": "ABSTAIN",
            "reason": "model_failure_or_invalid_response",
            "selected": (),
            "error": "model_failure_or_invalid_response",
        }


def _critic(state: HistoricalState) -> Record:
    result = {"eligible": False, "revision_count": 0, "verdict": "not_run"}
    if (
        state["request"].architecture is not Experiment.E4
        or state["action"] == "ABSTAIN"
        or state.get("error")
    ):
        return {"critic": result}
    try:
        state["gateway"].read("critic")
        stances = {
            row.choice
            for row in state["findings"]
            if row.role in ("fundamental", "technical")
        }
        finding = _call(
            state,
            "critic",
            list(state["claims"].values()),
            proposal=state["action"],
            filing_age_days=state["inputs"].get("filing_age_days", 0),
            signals_disagree="SUPPORT" in stances and "DISSENT" in stances,
        )
        result.update(
            eligible=True,
            verdict=finding.choice,
            reason=finding.reason,
            claim_ids=list(finding.claim_ids),
        )
        findings = (*state["findings"], finding)
        if finding.choice == "CHALLENGE":
            state["gateway"].read("decision")
            revision = _call(
                state,
                "decision",
                list(state["claims"].values()),
                revision_feedback=asdict(finding),
                handoffs=[asdict(row) for row in findings],
            )
            findings = (*findings, revision)
            result.update(
                revision_count=1,
                original_action=state["action"],
                revised_action=revision.choice,
            )
            state["trace"].append(
                {
                    "stage": "bounded_critic_revision",
                    "before": state["action"],
                    "after": revision.choice,
                }
            )
            return {
                "critic": result,
                "action": revision.choice,
                "reason": revision.reason,
                "selected": revision.claim_ids,
                "findings": findings,
            }
        state["trace"].append(
            {"stage": "critic_review", "verdict": finding.choice}
        )
        return {"critic": result, "findings": findings}
    except (ValueError, InferenceError):
        return {
            "critic": result,
            "action": "ABSTAIN",
            "reason": "critic_model_failure",
            "selected": (),
            "error": "critic_model_failure",
        }


def _freeze(state: HistoricalState) -> Record:
    request = state["request"]
    action = state["action"]
    selected = state["selected"]
    if action not in {"BUY", "HOLD", "AVOID", "ABSTAIN"} or not set(
        selected
    ) <= set(state["claims"]):
        action = "ABSTAIN"
        state["reason"] = "invalid_final_proposal"
        state["error"] = "invalid_final_proposal"
    quantity = request.quantity if action == "BUY" else 0
    risk = state["risk"]
    if action != "ABSTAIN":
        risk = assess_historical_risk(state, quantity)
        if risk["status"] != "pass":
            action = "ABSTAIN"
            quantity = 0
            state["reason"] = "final_risk_" + risk["status"]
    bundle = state["gateway"].load() if not state.get("error") else None
    state["trace"].append(
        {
            "stage": "final_validation_and_freeze",
            "action": action,
            "outcome_access": False,
        }
    )
    frozen = FrozenHistoricalDecision(
        request,
        action,
        quantity,
        state["reason"],
        (
            state["inputs"].get("identity", {}).get("research_security_id")
            if state["inputs"].get("identity")
            else None
        ),
        bundle.digest if bundle else digest({"error": state.get("error")}),
        selected,
        canonical_json(risk),
        state["findings"],
        canonical_json(state["critic"]),
        canonical_json(
            {
                "events": state["trace"],
                "tools": state["gateway"].calls,
                "model_calls": state["calls"],
                "claims": list(state["claims"].values()),
                "error": state.get("error"),
                "label": request.label,
            }
        ),
    )
    frozen = replace(frozen, digest=digest(frozen.payload))
    frozen.verify()
    return {"frozen": frozen, "risk": risk}


def run_historical_decision(
    gateway: HistoricalResearchGateway,
    request: HistoricalRequest,
    model: Model | None = None,
) -> FrozenHistoricalDecision:
    """Graph has no OutcomeBook, outcome reader, scoring tool or outcome callback."""
    graph: StateGraph[
        HistoricalState, None, HistoricalState, HistoricalState
    ] = StateGraph(
        HistoricalState,
        input_schema=HistoricalState,
        output_schema=HistoricalState,
    )
    for name, node in [
        ("retrieve", _retrieve),
        ("specialists", _specialists),
        ("risk", _risk),
        ("decision", _decide),
        ("critic", _critic),
        ("freeze", _freeze),
    ]:
        graph.add_node(name, node)
    for left, right in [
        (START, "retrieve"),
        ("retrieve", "specialists"),
        ("specialists", "risk"),
        ("risk", "decision"),
        ("decision", "critic"),
        ("critic", "freeze"),
        ("freeze", END),
    ]:
        graph.add_edge(left, right)
    backend = model or (
        OllamaModel()
        if request.mode == "ollama"
        else ScriptedHistoricalInterpreter()
    )
    initial: HistoricalState = {
        "request": request,
        "gateway": gateway,
        "model": backend,
        "findings": (),
        "trace": [],
        "calls": [],
    }
    config: RunnableConfig = {"recursion_limit": 16}
    with tracing_context(enabled=False, parent=False):
        result = cast(HistoricalState, graph.compile().invoke(initial, config))
    return result["frozen"]
