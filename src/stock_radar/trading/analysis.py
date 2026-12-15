"""Adapters reuse the existing LangGraph research path, without outcome access."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Callable

from stock_radar.agents.evaluation.historical_contracts import (
    HistoricalRequest,
)
from stock_radar.agents.evaluation.historical_workflow import (
    ScriptedHistoricalInterpreter,
    run_historical_decision,
)
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.harness.model import Model, ModelRequest, OllamaModel
from stock_radar.agents.tools.historical import (
    HistoricalBundle,
    HistoricalResearchGateway,
)
from stock_radar.ingestion.persistence.research_calculations import (
    research_inputs,
)
from stock_radar.ingestion.policy.research_eligibility import HistoricalPolicy

from .contracts import Config, Proposal, Record
from .store import TradingError, encode


class ControlledRequest(HistoricalRequest):
    @property
    def label(self) -> str:
        return "CONTROLLED_SYNTHETIC_PAPER_DEMO"


class ControlledGateway(HistoricalResearchGateway):
    """Explicit public synthetic inputs for the NEW bot demo, not archived benchmarks."""

    def load(self) -> HistoricalBundle:
        if self._bundle:
            return self._bundle
        # Weekday-only fixed synthetic observations, ending before the cutoff.
        day = self.cutoff.date() - timedelta(days=1)
        days: list[date] = []
        while len(days) < 26:
            if day.weekday() < 5:
                days.append(day)
            day -= timedelta(days=1)
        prices = []
        for index, day in enumerate(reversed(days)):
            timestamp = datetime.combine(
                day, datetime.min.time(), timezone.utc
            ).isoformat()
            prices.append(
                {
                    "storage_id": f"synthetic-price-{index}",
                    "raw_payload_id": "public-bot-fixture-v1",
                    "session_date": day.isoformat(),
                    "close": str(Decimal(100) + index),
                    "volume": 1000000,
                    "research_session_at": timestamp,
                    "research_available_at": timestamp,
                    "research_security_id": "SYNTHETIC-DEMO",
                    "research_pit_status": "SYNTHETIC",
                    "research_instrument_type": "COMMON_STOCK",
                    "research_identity_status": "SYNTHETIC",
                }
            )
        available = prices[0]["research_available_at"]
        facts = [
            {
                "observation_id": "synthetic-eps",
                "taxonomy": "us-gaap",
                "concept": "EarningsPerShareDiluted",
                "unit": "USD/shares",
                "period_kind": "duration",
                "research_period_type": "annual",
                "period_start": f"{self.cutoff.year - 2}-01-01",
                "period_end": f"{self.cutoff.year - 2}-12-31",
                "research_valid_from": available,
                "research_available_at": available,
                "filing_date": (
                    self.cutoff.date() - timedelta(days=50)
                ).isoformat(),
                "value": "5",
            }
        ]
        snapshot = {
            "cutoff": self.cutoff.isoformat(),
            "mode": "CONTROLLED_SYNTHETIC_PAPER_DEMO",
            "prices": prices,
            "financial_facts": facts,
            "limitations": [
                "Public synthetic DEMO inputs; not market data or investment advice"
            ],
        }
        inputs = research_inputs(
            self._database, self.ticker, self.cutoff, _snapshot=snapshot
        )
        body = encode(snapshot)
        self._bundle = HistoricalBundle(
            self.ticker,
            self.cutoff,
            self.policy,
            body,
            encode(inputs),
            hashlib.sha256(body.encode()).hexdigest(),
        )
        return self._bundle

    def read(self, role: str) -> Record:
        result = super().read(role)
        result["label"] = "CONTROLLED_SYNTHETIC_PAPER_DEMO"
        return result


class BudgetedModel:
    def __init__(self, model: Model, reserve: Callable[[], None]) -> None:
        self.model, self.reserve = model, reserve
        self.failure: str | None = None

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        try:
            self.reserve()  # Persistent budget/authorization check before every call.
        except TradingError as error:
            self.failure = str(error)
            raise
        return self.model.generate(request, timeout_ms)


class ResearchAnalyzer:
    def __init__(self, database: Path) -> None:
        self.database = database

    def __call__(
        self,
        config: Config,
        ticker: str,
        cutoff: datetime,
        portfolio: Record,
        reserve: Callable[[], None],
    ) -> Proposal:
        if config.mode != "controlled" and not self.database.is_file():
            raise TradingError(
                "Historical database unavailable; no synthetic substitution"
            )
        gateway_type = (
            ControlledGateway
            if config.mode == "controlled"
            else HistoricalResearchGateway
        )
        eligibility = (
            HistoricalPolicy.STRICT
            if config.mode == "paper"
            else HistoricalPolicy.RESEARCH
        )
        gateway = gateway_type(self.database, ticker, cutoff, eligibility)
        bundle = gateway.load()
        prices = bundle.snapshot["prices"]
        if not prices:
            raise TradingError("No eligible stored market observations")
        latest = prices[-1]
        observed = datetime.fromisoformat(
            latest["research_session_at"].replace("Z", "+00:00")
        )
        available = datetime.fromisoformat(
            latest["research_available_at"].replace("Z", "+00:00")
        )
        if (
            config.mode == "paper"
            and latest.get("research_pit_status") != "PIT_ELIGIBLE"
        ):
            raise TradingError(
                "Paper execution requires verified availability; assumed historical PIT is replay-only"
            )
        if (cutoff - observed).total_seconds() > config.max_data_age_seconds:
            raise TradingError(
                "Stored observation is stale; no fresh-market substitution"
            )
        capital = Decimal(portfolio["cash"]) + sum(
            (
                Decimal(p["mark"]) * p["quantity"]
                for p in portfolio["positions"].values()
            ),
            Decimal(0),
        )
        request_type = (
            ControlledRequest
            if config.mode == "controlled"
            else HistoricalRequest
        )
        request = request_type(
            ticker=ticker,
            cutoff=cutoff,
            architecture=Experiment(config.architecture),
            policy=eligibility,
            quantity=config.quantity,
            capital=capital,
            max_position=config.max_position,
            max_sector=config.max_exposure,
            max_market_age_seconds=config.max_data_age_seconds,
            slippage=config.slippage,
            fee=config.fee,
            mode=config.model_mode,
            model=config.model,
        )
        model: Model
        if config.model_mode == "ollama":
            model = OllamaModel()
        else:
            model = ScriptedHistoricalInterpreter()
        bounded_model = BudgetedModel(model, reserve)
        frozen = run_historical_decision(gateway, request, bounded_model)
        if bounded_model.failure:
            raise TradingError(bounded_model.failure)
        frozen.verify()
        audit = json.loads(frozen.audit_json)
        risk = json.loads(frozen.risk_json)
        # No change to the frozen research proposal. The execution gateway separately
        # checks actual bot holdings rather than treating the workflow's all-cash assumption as fact.
        return Proposal.model_validate(
            dict(
                ticker=ticker,
                action=frozen.action,
                quantity=frozen.quantity,
                price=Decimal(latest["close"]),
                observed_at=observed,
                available_at=available,
                cutoff=cutoff,
                evidence_valid=bool(bundle.snapshot["financial_facts"])
                and bool(frozen.claim_ids),
                risk_passed=risk["status"] == "pass",
                decision_valid=not audit.get("error"),
                decision_reference=frozen.digest,
                reason=frozen.reason,
                audit={
                    "label": (
                        "CONTROLLED_SYNTHETIC_PAPER_DEMO"
                        if config.mode == "controlled"
                        else request.label
                    ),
                    "decision_policy": config.decision_policy,
                    "architecture": config.architecture,
                    "sector_macro": {
                        "available": False,
                        "reason": "The existing research gateway supplies no verified Sector/Macro observations.",
                    },
                    "model_mode": config.model_mode,
                    "findings": [asdict(f) for f in frozen.findings],
                    "risk": risk,
                    "critic": json.loads(frozen.critic_json),
                    "execution": audit,
                    "outcome_access": False,
                    "limitation": "Research workflow uses an all-cash risk assumption; actual holdings are checked again by the paper gateway.",
                },
            )
        )
