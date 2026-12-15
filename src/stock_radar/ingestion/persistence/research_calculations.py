"""Deterministic technical and fundamental features over eligible research rows."""

from __future__ import annotations
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from stock_radar.ingestion.policy.research_eligibility import Record
from stock_radar.ingestion.policy.research_timing import POLICY
from stock_radar.ingestion.persistence.research_readback import (
    research_snapshot,
)


def research_inputs(
    database: Path,
    ticker: str,
    cutoff: datetime,
    *,
    allow_assumed: bool = False,
    _snapshot: Record | None = None,
) -> Record:
    """Prepare deterministic, source-linked historical inputs for interpretation."""
    import math
    import statistics

    snapshot = (
        _snapshot
        if _snapshot is not None
        else research_snapshot(
            database, ticker, cutoff, allow_assumed=allow_assumed
        )
    )
    # Select one source revision per observed session before any calculation.
    dates = {row["session_date"]: row for row in snapshot["prices"]}
    ordered = [dates[key] for key in sorted(dates)]
    closes = [Decimal(row["close"]) for row in ordered]
    returns = [float(b / a - 1) for a, b in zip(closes, closes[1:]) if a > 0]
    features = {
        "observations": len(closes),
        "daily_return": (
            str(closes[-1] / closes[-2] - 1)
            if len(closes) > 1 and closes[-2] > 0
            else None
        ),
        "five_observation_return": (
            str(closes[-1] / closes[-6] - 1)
            if len(closes) > 5 and closes[-6] > 0
            else None
        ),
        "twenty_observation_return": (
            str(closes[-1] / closes[-21] - 1)
            if len(closes) > 20 and closes[-21] > 0
            else None
        ),
        "annualized_volatility": (
            statistics.stdev(returns) * math.sqrt(252)
            if len(returns) > 1
            else None
        ),
    }
    peak = Decimal(0)
    drawdown = Decimal(0)
    for close in closes:
        peak = max(peak, close)
        if peak > 0:
            drawdown = min(drawdown, close / peak - 1)
    features["maximum_drawdown"] = str(drawdown) if closes else None
    latest: dict[tuple[Any, ...], tuple[Any, Record]] = {}
    for fact in snapshot["financial_facts"]:
        key = tuple(
            fact.get(name)
            for name in (
                "taxonomy",
                "concept",
                "unit",
                "period_kind",
                "research_period_type",
            )
        )
        rank = (
            fact["period_end"],
            fact["period_start"] or "",
            fact["research_valid_from"],
            fact["observation_id"],
        )
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, fact)
    selected = [fact for _, fact in latest.values()]
    ratios = []
    for eps in [
        fact
        for fact in selected
        if fact["concept"] == "EarningsPerShareDiluted"
    ]:
        ratios.append(
            {
                "metric": "diluted_eps",
                "value": eps["value"],
                "unit": eps["unit"],
                "period_start": eps["period_start"],
                "period_end": eps["period_end"],
                "basis": eps.get("research_period_type")
                or eps.get("period_type"),
                "source_observation_id": eps["observation_id"],
            }
        )
    for income in [
        fact for fact in selected if fact["concept"] == "NetIncomeLoss"
    ]:
        revenue = [
            fact
            for fact in selected
            if fact["concept"]
            in (
                "Revenues",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
            )
            and (
                fact["period_start"],
                fact["period_end"],
                fact["unit"],
                fact.get("research_period_type") or fact.get("period_type"),
            )
            == (
                income["period_start"],
                income["period_end"],
                income["unit"],
                income.get("research_period_type")
                or income.get("period_type"),
            )
        ]
        if len(revenue) == 1 and Decimal(revenue[0]["value"]) != 0:
            ratios.append(
                {
                    "metric": "net_margin",
                    "value": str(
                        Decimal(income["value"]) / Decimal(revenue[0]["value"])
                    ),
                    "basis": income.get("research_period_type")
                    or income.get("period_type"),
                    "period_end": income["period_end"],
                    "source_observation_ids": [
                        income["observation_id"],
                        revenue[0]["observation_id"],
                    ],
                }
            )
    return {
        "ticker": ticker,
        "cutoff": snapshot["cutoff"],
        "mode": snapshot["mode"],
        "policy": POLICY,
        "identity": (
            {
                name: ordered[-1].get(name)
                for name in (
                    "research_security_id",
                    "research_issuer_cik",
                    "research_identity_status",
                    "research_pit_status",
                    "research_company_name",
                    "research_exchange_mic",
                    "research_instrument_type",
                )
            }
            if ordered
            else None
        ),
        "technical": features,
        "fundamental_metrics": ratios,
        "financial_facts": selected,
        "price_sources": [
            {
                "storage_id": row["storage_id"],
                "raw_payload_id": row["raw_payload_id"],
                "available_at": row["research_available_at"],
                "pit_status": row["research_pit_status"],
            }
            for row in ordered
        ],
        "limitations": snapshot["limitations"],
        "research_evidence_status": (
            "benchmark_technical_only"
            if ordered and ordered[-1].get("research_instrument_type") == "ETF"
            else (
                "technical_and_fundamental"
                if selected
                else "technical_only_missing_fundamentals"
            )
        ),
        "certified_decision_authorized": False,
    }
