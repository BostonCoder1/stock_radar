"""Local paper controls and a bounded, credential-free end-to-end demo."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile

from stock_radar.trading.analysis import ResearchAnalyzer
from stock_radar.trading.contracts import Config, Record
from stock_radar.trading.controller import Controller
from stock_radar.trading.store import Store, control_token


def demo_config(now: datetime, architecture: str = "E4") -> Config:
    """Explicit demonstration settings, never automatic production authorization."""
    return Config.model_validate(
        dict(
            tickers=["DEMO"],
            portfolio="Public controlled demonstration",
            capital="10000",
            max_position="0.20",
            max_exposure="0.50",
            max_daily_loss="0.05",
            max_order="500",
            max_daily_trades=3,
            max_positions=1,
            quantity=1,
            interval_seconds=5,
            max_cycles=2,
            architecture=architecture,
            decision_policy="historical-research-v1",
            model_mode="scripted",
            max_model_calls=20,
            mode="controlled",
            expires_at=now + timedelta(minutes=10),
            max_data_age_seconds=604800,
            session_start_utc="00:00:00",
            session_end_utc="23:59:59.999999",
            weekdays=list(range(7)),
            fee="1",
            slippage="0.001",
        )
    )


def run_demo(directory: Path) -> Record:
    now = datetime.now(timezone.utc)
    controller = Controller(
        Store(directory / "paper.sqlite"),
        ResearchAnalyzer(Path("/no-private-database")),
    )
    review = controller.configure(demo_config(now))
    controller.start(review["review_nonce"], True)
    completed = controller.cycle()
    orders_before = controller.store.rows("orders")
    decision = next(
        event["proposal"]
        for event in controller.store.rows("activity")
        if event["event"] == "decision"
    )
    killed = controller.control(
        "kill", "Controlled demonstration emergency shutdown"
    )
    for _ in range(3):
        assert controller.cycle() is False
    restarted = Controller(
        Store(directory / "paper.sqlite"),
        ResearchAnalyzer(Path("/no-private-database")),
    )
    restarted.recover()
    assert restarted.store.status()["state"] == "KILLED"
    orders_after = restarted.store.rows("orders")
    assert len(orders_before) == len(orders_after) == 1
    return {
        "label": "CONTROLLED SYNTHETIC PAPER TRADING",
        "completed_cycle": completed,
        "risk": decision["audit"]["risk"]["status"],
        "critic": decision["audit"]["critic"],
        "findings": decision["audit"]["findings"],
        "model_calls": killed["model_calls"],
        "decision_reference": decision["decision_reference"],
        "final_gateway": "PASSED; atomic simulated fill recorded",
        "independent_financial_outcome": None,
        "action": orders_before[0]["action"],
        "quantity": orders_before[0]["quantity"],
        "fill_price": orders_before[0]["price"],
        "fee": orders_before[0]["fee"],
        "cash": killed["portfolio"]["cash"],
        "state": restarted.store.status()["state"],
        "post_kill_orders": len(orders_after) - len(orders_before),
        "restart_kill_preserved": True,
        "audit_directory": str(directory),
        "no_real_money": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["demo", "status", "kill", "init"])
    parser.add_argument(
        "--directory",
        type=Path,
        default=Path(
            os.environ.get("STOCK_RADAR_TRADING_DIR", ".local-only/trading")
        ),
    )
    args = parser.parse_args()
    if args.command == "demo":
        directory = Path(tempfile.mkdtemp(prefix="stock-radar-paper-demo-"))
        print(json.dumps(run_demo(directory), indent=2))
        return
    control_token(args.directory)
    controller = Controller(
        Store(args.directory / "paper.sqlite"),
        ResearchAnalyzer(Path("data/stock_radar.sqlite")),
    )
    result = (
        controller.control("kill", "Local emergency CLI shutdown")
        if args.command == "kill"
        else controller.store.status()
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
