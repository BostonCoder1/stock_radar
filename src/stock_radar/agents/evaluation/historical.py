"""Post-freeze historical evaluation and a reproducible research execution CLI."""

from __future__ import annotations

from argparse import ArgumentParser
from dataclasses import asdict
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
import json
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.harness.model import Model
from stock_radar.agents.tools.contracts import canonical_json
from stock_radar.agents.tools.historical import HistoricalResearchGateway
from stock_radar.ingestion.policy.research_eligibility import (
    HistoricalPolicy,
    select_rows,
    utc_timestamp,
    ResearchEvidenceError,
)
from .contracts import FillPolicy
from .scoring import execution_price
from .historical_contracts import (
    HistoricalRequest,
    FrozenHistoricalDecision,
    VERSION,
    digest,
    Record,
)
from .historical_workflow import run_historical_decision

EASTERN = ZoneInfo("America/New_York")


class HistoricalOutcomeReader:
    """Evaluator-only reader. It never enters graph state or model context."""

    def __init__(self, database: Path) -> None:
        self._database = database

    def evaluate(self, frozen: FrozenHistoricalDecision) -> Record:
        if type(frozen) is not FrozenHistoricalDecision:
            raise TypeError(
                "only frozen historical decisions may be evaluated"
            )
        frozen.verify()
        if frozen.action not in {
            "BUY",
            "HOLD",
            "AVOID",
            "ABSTAIN",
        } or frozen.quantity != (
            frozen.request.quantity if frozen.action == "BUY" else 0
        ):
            raise ValueError("invalid_frozen_historical_action")
        if frozen.action != "ABSTAIN" and (
            json.loads(frozen.risk_json).get("status") != "pass"
            or not frozen.claim_ids
        ):
            raise ValueError("unvalidated_frozen_historical_decision")
        request = frozen.request
        common = {
            "label": request.label,
            "decision_digest": frozen.digest,
            "outcomes_accessed_after_freeze": True,
            "horizon": "subsequent_stored_trading_sessions",
            "historical_price_inputs": True,
            "portfolio_assumptions": {
                "capital": str(request.capital),
                "fee_per_side": str(request.fee),
                "slippage": str(request.slippage),
            },
            "return_is_simulated": True,
        }
        if frozen.action == "ABSTAIN":
            return {
                **common,
                "status": "ABSTAINED",
                "covered": False,
                "trade_count": 0,
                "net_return": None,
                "reason": frozen.reason,
            }
        with sqlite3.connect(
            self._database.resolve().as_uri() + "?mode=ro", uri=True
        ) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            records = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM stock_prices WHERE ticker=? AND research_security_id=? AND session_date>=? ORDER BY session_date,storage_id",
                    (
                        request.ticker,
                        frozen.security_id,
                        request.cutoff.date().isoformat(),
                    ),
                )
            ]
            records = select_rows(
                records, datetime.now(timezone.utc), request.policy
            )
            future = []
            for row in records:
                opening = datetime.combine(
                    date.fromisoformat(row["session_date"]),
                    time(9, 30),
                    EASTERN,
                ).astimezone(timezone.utc)
                closing = utc_timestamp(row["research_session_at"])
                if (
                    opening > request.cutoff
                    and closing is not None
                    and closing > opening
                ):
                    future.append((opening, closing, row))
            window = future[: request.horizon]
            if len(window) < request.horizon:
                return {
                    **common,
                    "status": "MISSING_FORWARD_WINDOW",
                    "covered": False,
                    "trade_count": 0,
                    "net_return": None,
                    "available_forward_sessions": len(window),
                    "required_forward_sessions": request.horizon,
                }
            entry_time, _, entry = window[0]
            _, exit_time, exit_ = window[-1]
            for row in (entry, exit_):
                expected, body = connection.execute(
                    "SELECT sha256,body FROM raw_payloads WHERE raw_payload_id=?",
                    (row["raw_payload_id"],),
                ).fetchone()
                from hashlib import sha256

                if sha256(body).hexdigest() != expected:
                    raise ResearchEvidenceError("corrupt_outcome_source")
                try:
                    captured = json.loads(body)
                    bar = captured["results"][row["record_index"]]
                    if (
                        captured.get("ticker") != request.ticker
                        or Decimal(str(bar["o"])) != Decimal(row["open"])
                        or Decimal(str(bar["c"])) != Decimal(row["close"])
                    ):
                        raise ResearchEvidenceError(
                            "outcome_source_value_mismatch"
                        )
                except (KeyError, IndexError, TypeError) as error:
                    raise ResearchEvidenceError(
                        "outcome_source_value_mismatch"
                    ) from error
        entry_open = Decimal(entry["open"])
        exit_close = Decimal(exit_["close"])
        if (
            not entry_open.is_finite()
            or not exit_close.is_finite()
            or min(entry_open, exit_close) <= 0
        ):
            raise ResearchEvidenceError("invalid_outcome_prices")
        fills = request.fills
        buy = execution_price(fills, entry_open, buying=True)
        sell = execution_price(fills, exit_close, buying=False)
        underlying = exit_close / entry_open - 1
        trade = frozen.action == "BUY"
        if trade and buy * frozen.quantity + request.fee > request.capital:
            return {
                **common,
                "status": "CAPITAL_LIMIT_AT_FILL",
                "covered": False,
                "trade_count": 0,
                "net_return": None,
            }
        pnl = (
            (sell - buy) * frozen.quantity - 2 * request.fee
            if trade
            else Decimal(0)
        )
        return {
            **common,
            "status": "SCORED",
            "covered": True,
            "trade_count": int(trade),
            "entry": {
                "session": entry["session_date"],
                "timestamp": entry_time.isoformat(),
                "raw_open": str(entry_open),
                "adjusted_fill": str(buy) if trade else None,
                "storage_id": entry["storage_id"],
                "raw_payload_id": entry["raw_payload_id"],
                "pit_status": entry["research_pit_status"],
            },
            "exit": {
                "session": exit_["session_date"],
                "timestamp": exit_time.isoformat(),
                "raw_close": str(exit_close),
                "adjusted_fill": str(sell) if trade else None,
                "storage_id": exit_["storage_id"],
                "raw_payload_id": exit_["raw_payload_id"],
                "pit_status": exit_["research_pit_status"],
            },
            "market_return": str(underlying),
            "pnl": str(pnl),
            "net_return": str(pnl / request.capital),
            "directional_hit": (
                bool(underlying > 0)
                if frozen.action == "BUY"
                else (
                    bool(underlying <= 0) if frozen.action == "AVOID" else None
                )
            ),
            "outcome_available_at": max(
                entry["research_available_at"], exit_["research_available_at"]
            ),
        }


def execute_historical(
    database: Path,
    request: HistoricalRequest,
    *,
    model: Model | None = None,
    outcome_reader: HistoricalOutcomeReader | None = None,
) -> Record:
    if not database.is_file():
        raise FileNotFoundError("Original historical database is unavailable")
    gateway = HistoricalResearchGateway(
        database, request.ticker, request.cutoff, request.policy
    )
    # Critical boundary: no evaluator object exists in graph state or agent tools.
    frozen = run_historical_decision(gateway, request, model)
    frozen.verify()
    audit = json.loads(frozen.audit_json)
    status = "failed" if audit.get("error") else "complete"
    reader = outcome_reader or HistoricalOutcomeReader(database)
    try:
        evaluation = reader.evaluate(frozen)
    except (ValueError, ResearchEvidenceError) as error:
        evaluation = {
            "label": request.label,
            "status": "INVALID_OUTCOME",
            "covered": False,
            "net_return": None,
            "trade_count": 0,
            "reason": str(error),
            "decision_digest": frozen.digest,
        }
    audit["events"].append(
        {
            "stage": "independent_outcome_evaluation",
            "decision_digest": frozen.digest,
            "status": evaluation["status"],
        }
    )
    result = {
        "protocol": VERSION,
        "label": request.label,
        "status": status,
        "mode": request.mode,
        "model_behavior": (
            "SCRIPTED_RULE_INTERPRETATION_OF_HISTORICAL_EVIDENCE"
            if request.mode == "scripted"
            else "LOCAL_OLLAMA_INFERENCE"
        ),
        "certified": False,
        "request": asdict(request),
        "decision": asdict(frozen),
        "risk": json.loads(frozen.risk_json),
        "critic": json.loads(frozen.critic_json),
        "audit": audit,
        "evaluation": evaluation,
        "controlled_E1_E4_unchanged": True,
    }
    result["digest"] = digest(result)
    return json.loads(canonical_json(result))  # type: ignore[no-any-return]


def summarize_historical(results: list[Record]) -> Record:
    count = len(results)
    reasons: dict[str, int] = {}
    for result in results:
        if result["decision"]["action"] == "ABSTAIN":
            reason = result["decision"]["reason"]
            reasons[reason] = reasons.get(reason, 0) + 1
    evaluated = sum(
        bool(result["evaluation"]["covered"]) for result in results
    )
    nonabstain = sum(
        result["decision"]["action"] != "ABSTAIN" for result in results
    )
    directional = [
        result["evaluation"]["directional_hit"]
        for result in results
        if result["evaluation"].get("directional_hit") is not None
    ]
    return {
        "attempted": count,
        "completed": sum(result["status"] == "complete" for result in results),
        "failed": sum(result["status"] != "complete" for result in results),
        "non_abstaining_decisions": nonabstain,
        "abstentions": sum(reasons.values()),
        "abstention_reasons": reasons,
        "evaluation_covered": evaluated,
        "evaluation_coverage": evaluated / count if count else None,
        "evaluation_coverage_among_nonabstentions": (
            evaluated / nonabstain if nonabstain else None
        ),
        "trade_count": sum(
            result["evaluation"]["trade_count"] for result in results
        ),
        "directional_cases": len(directional),
        "directional_accuracy": (
            sum(directional) / len(directional) if directional else None
        ),
        "critic_revisions": sum(
            result["critic"].get("revision_count", 0) for result in results
        ),
        "model_calls": sum(
            len(result["audit"]["model_calls"]) for result in results
        ),
        "returns_not_aggregated": "Cases overlap in calendar time and are independent simulated portfolios, not a cumulative strategy.",
    }


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", type=Path, default=Path("data/stock_radar.sqlite")
    )
    parser.add_argument("--tickers", nargs="+", required=True)
    parser.add_argument("--as-of", nargs="+", required=True)
    parser.add_argument(
        "--arms",
        nargs="+",
        choices=[row.value for row in Experiment],
        default=["E3", "E4"],
    )
    parser.add_argument(
        "--policy",
        choices=[row.value for row in HistoricalPolicy],
        default="research",
    )
    parser.add_argument(
        "--mode", choices=["scripted", "ollama"], default="scripted"
    )
    parser.add_argument("--model")
    parser.add_argument("--quantity", type=int, default=10)
    parser.add_argument("--horizon", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    original = (
        Path(__file__).resolve().parents[4] / "docs/final_project/evidence"
    )
    if args.output.resolve().is_relative_to(original):
        parser.error("Original controlled experimental evidence is protected")
    args.output.mkdir(parents=True, exist_ok=True)
    results = []
    for ticker in args.tickers:
        for stamp in args.as_of:
            for arm in args.arms:
                request = HistoricalRequest(
                    ticker,
                    datetime.fromisoformat(stamp.replace("Z", "+00:00")),
                    Experiment(arm),
                    HistoricalPolicy(args.policy),
                    quantity=args.quantity,
                    horizon=args.horizon,
                    mode=args.mode,
                    model=args.model,
                )
                result = execute_historical(args.database, request)
                path = (
                    args.output
                    / f"{request.ticker}-{request.cutoff.date()}-{arm}.json"
                )
                with path.open("x") as stream:
                    stream.write(canonical_json(result) + "\n")
                results.append(result)
    summary = summarize_historical(results)
    with (args.output / "summary.json").open("x") as stream:
        stream.write(canonical_json(summary) + "\n")
    print(canonical_json(summary))
    return int(bool(summary["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
