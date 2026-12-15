"""Offline safety tests exercise the real transaction boundary, not model investment skill."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Event, Thread

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from stock_radar.pipelines.autonomous_trading import demo_config, run_demo
from stock_radar.trading.api import authenticated, create_router
from stock_radar.trading.contracts import Config, Proposal
from stock_radar.trading.controller import Controller
from stock_radar.trading.store import Store, TradingError, control_token

NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


def proposal(**changes):
    return Proposal(
        ticker="DEMO",
        action="BUY",
        quantity=1,
        price="100",
        observed_at=NOW,
        available_at=NOW,
        cutoff=NOW,
        evidence_valid=True,
        risk_passed=True,
        decision_valid=True,
        decision_reference="controlled-test-evidence",
        reason="Explicit test proposal",
        **changes
    )


@pytest.fixture
def bot(tmp_path):
    now = [NOW]
    emitted = [proposal()]
    controller = Controller(
        Store(tmp_path / "paper.sqlite"),
        lambda *args: emitted[0],
        clock=lambda: now[0],
    )
    return controller, now, emitted


def configure_start(bot, **changes):
    controller, _, _ = bot
    values = demo_config(NOW).model_dump()
    values.update(changes)
    review = controller.configure(Config.model_validate(values))
    controller.start(review["review_nonce"], True)
    return controller


def boundary(controller):
    with controller.store.transaction() as connection:
        state = controller.store.read(connection)
        state["inflight"] = "test-cycle"
        controller.store.save(connection, state)
        return state["epoch"], "test-cycle"


def test_disabled_by_default(bot):
    controller, _, _ = bot
    assert controller.store.status()["state"] == "DISABLED"
    assert controller.cycle() is False
    assert controller.store.rows("orders") == []


def test_explicit_authorization_and_review_required(bot):
    controller, _, _ = bot
    review = controller.configure(demo_config(NOW))
    assert controller.cycle() is False
    with pytest.raises(TradingError):
        controller.start(review["review_nonce"], False)
    with pytest.raises(TradingError):
        controller.start("not-the-reviewed-config", True)
    assert not controller.store.status()["authorized"]


def test_valid_start_pause_resume_stop(bot):
    controller = configure_start(bot)
    assert controller.store.status()["state"] == "RUNNING"
    assert controller.control("pause")["state"] == "PAUSED"
    assert not controller.cycle()
    assert controller.control("resume")["state"] == "RUNNING"
    assert controller.control("stop")["state"] == "STOPPED"
    assert not controller.store.status()["authorized"]


def test_review_expires_and_is_single_use(bot):
    controller, now, _ = bot
    review = controller.configure(demo_config(NOW))
    now[0] += timedelta(minutes=6)
    with pytest.raises(TradingError):
        controller.start(review["review_nonce"], True)


def test_kill_persists_restart_and_requires_reset(bot):
    controller = configure_start(bot)
    controller.control("kill", "test emergency")
    replacement = Controller(
        Store(controller.store.path),
        lambda *args: proposal(),
        clock=lambda: NOW,
    )
    replacement.recover()
    assert replacement.store.status()["state"] == "KILLED"
    assert replacement.store.status()["kill"]["reason"] == "test emergency"
    assert not replacement.cycle()
    with pytest.raises(TradingError):
        replacement.control("resume")
    with pytest.raises(TradingError):
        replacement.configure(demo_config(NOW))
    assert replacement.control("reset")["state"] == "DISABLED"
    assert replacement.store.rows("orders") == []


def test_worker_restart_revokes_running_authorization(bot):
    controller = configure_start(bot)
    controller.recover()
    assert controller.store.status()["state"] == "STOPPED"
    assert not controller.cycle()


def test_kill_during_analysis_fences_late_result(bot):
    controller = configure_start(bot)
    entered, release = Event(), Event()

    def slow(*args):
        entered.set()
        assert release.wait(3)
        return proposal()

    controller.analyzer = slow
    worker = Thread(target=controller.cycle)
    worker.start()
    assert entered.wait(3)
    assert controller.control("kill")["state"] == "KILLED"
    release.set()
    worker.join(3)
    assert not worker.is_alive()
    assert controller.store.rows("orders") == []
    assert controller.store.status()["state"] == "KILLED"


def test_kill_immediately_before_submission(bot):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    controller.control("kill")
    with pytest.raises(TradingError):
        controller.submit(proposal(), epoch, cycle)
    assert not controller.store.rows("orders")


def test_duplicate_fill_is_atomic_and_idempotent(bot):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    first = controller.submit(proposal(), epoch, cycle)
    cash = controller.store.status()["portfolio"]["cash"]
    second = controller.submit(proposal(), epoch, cycle)
    assert first["status"] == "FILLED"
    assert second["status"] == "duplicate"
    assert len(controller.store.rows("orders")) == 1
    assert controller.store.status()["portfolio"]["cash"] == cash


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("risk_passed", False, "risk veto"),
        ("evidence_valid", False, "mandatory evidence"),
        ("decision_valid", False, "mandatory evidence"),
        ("observed_at", NOW - timedelta(days=8), "Stale"),
        ("available_at", NOW + timedelta(seconds=1), "Future"),
        ("cutoff", NOW + timedelta(seconds=1), "Future"),
        ("ticker", "OTHER", "not authorized"),
        ("quantity", 2, "Quantity"),
    ],
)
def test_invalid_orders_are_blocked(bot, field, value, reason):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    changed = proposal().model_copy(update={field: value})
    with pytest.raises(TradingError, match=reason):
        controller.submit(changed, epoch, cycle)
    assert controller.store.rows("orders") == []


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"capital": "50"}, "cash"),
        ({"max_order": "50"}, "transaction amount"),
        ({"max_position": ".001"}, "exposure"),
        ({"max_exposure": ".001"}, "exposure"),
    ],
)
def test_cash_and_exposure_controls(bot, changes, reason):
    controller = configure_start(bot, **changes)
    epoch, cycle = boundary(controller)
    with pytest.raises(TradingError, match=reason):
        controller.submit(proposal(), epoch, cycle)
    assert controller.store.status()["portfolio"]["positions"] == {}


def test_daily_trade_limit(bot):
    controller = configure_start(bot, max_daily_trades=1)
    epoch, cycle = boundary(controller)
    controller.submit(proposal(), epoch, cycle)
    later = proposal().model_copy(
        update={"observed_at": NOW - timedelta(seconds=1)}
    )
    with pytest.raises(TradingError, match="Daily transaction"):
        controller.submit(later, epoch, cycle)
    assert len(controller.store.rows("orders")) == 1


def test_daily_loss_limit(bot):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    with controller.store.transaction() as connection:
        state = controller.store.read(connection)
        state["portfolio"]["cash"] = "9000"
        controller.store.save(connection, state)
    with pytest.raises(TradingError, match="Daily simulated loss"):
        controller.submit(proposal(), epoch, cycle)


def test_expired_authorization(bot):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    bot[1][0] += timedelta(hours=1)
    with pytest.raises(TradingError, match="expired"):
        controller.submit(proposal(), epoch, cycle)


@pytest.mark.parametrize("action", ["HOLD", "AVOID", "ABSTAIN"])
def test_non_order_actions(bot, action):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    if action == "HOLD":
        controller.submit(proposal(), epoch, cycle)
    count = len(controller.store.rows("orders"))
    result = controller.submit(
        proposal().model_copy(update={"action": action, "quantity": 0}),
        epoch,
        cycle,
    )
    assert result["status"] == "no_order"
    assert len(controller.store.rows("orders")) == count


def test_hold_without_ownership_is_blocked(bot):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    with pytest.raises(TradingError, match="owned position"):
        controller.submit(
            proposal().model_copy(update={"action": "HOLD", "quantity": 0}),
            epoch,
            cycle,
        )


@pytest.mark.parametrize(
    "action,quantity,remaining", [("TRIM", 1, 2), ("SELL", 3, 0)]
)
def test_explicit_reduction_quantity_and_accounting(
    bot, action, quantity, remaining
):
    controller = configure_start(bot, quantity=3)
    epoch, cycle = boundary(controller)
    controller.submit(
        proposal().model_copy(update={"quantity": 3}), epoch, cycle
    )
    with controller.store.transaction() as connection:
        state = controller.store.read(connection)
        state["inflight"] = None
        controller.store.save(connection, state)
    controller.control("pause")
    controller.authorize_reduction("DEMO", action, quantity)
    controller.control("resume")
    epoch, cycle = boundary(controller)
    result = controller.submit(
        proposal().model_copy(update={"action": action, "quantity": quantity}),
        epoch,
        cycle,
    )
    assert result["status"] == "FILLED"
    positions = controller.store.status()["portfolio"]["positions"]
    assert positions.get("DEMO", {}).get("quantity", 0) == remaining
    assert len(controller.store.rows("orders")) == 2


def test_model_failure_pauses_without_orders(bot):
    controller = configure_start(bot)

    def broken(*args):
        raise RuntimeError("Do not leak provider body")

    controller.analyzer = broken
    assert controller.cycle() is False
    assert controller.store.status()["state"] == "ERROR"
    assert controller.store.status()["reason"] == "RuntimeError"
    assert not controller.store.rows("orders")


def test_model_budget_is_persistent_and_kill_checked(bot):
    controller = configure_start(bot, max_model_calls=1)
    epoch, cycle = boundary(controller)
    controller.reserve_call(epoch, cycle)
    with pytest.raises(TradingError, match="budget"):
        controller.reserve_call(epoch, cycle)
    controller.control("kill")
    with pytest.raises(TradingError):
        controller.reserve_call(epoch, cycle)
    assert controller.store.status()["model_calls"] == 1


def test_cycles_cannot_overlap(bot):
    controller = configure_start(bot)
    entered, release = Event(), Event()

    def slow(*args):
        entered.set()
        assert release.wait(3)
        return proposal()

    controller.analyzer = slow
    worker = Thread(target=controller.cycle)
    worker.start()
    assert entered.wait(3)
    assert not controller.cycle()
    release.set()
    worker.join(3)
    assert len(controller.store.rows("orders")) == 1


def test_api_controls_and_status_use_same_backend_state(bot):
    controller, _, _ = bot
    app = FastAPI()
    app.include_router(create_router())
    app.dependency_overrides[authenticated] = lambda: controller
    with TestClient(app) as client:
        assert client.get("/v1/trading/status").json()["state"] == "DISABLED"
        config = demo_config(NOW).model_dump(mode="json")
        review = client.put("/v1/trading/config", json=config)
        assert review.status_code == 200
        started = client.post(
            "/v1/trading/start",
            json={
                "review_nonce": review.json()["review_nonce"],
                "confirmed": True,
            },
        )
        assert started.json()["state"] == "RUNNING"
        killed = client.post("/v1/trading/kill", json={"reason": "API test"})
        assert killed.json()["state"] == "KILLED"
        assert client.get("/v1/trading/status").json()["state"] == "KILLED"
        assert client.post("/v1/trading/resume").status_code == 409


def test_unauthenticated_api_is_rejected_without_creating_state():
    app = FastAPI()
    app.include_router(create_router())
    with TestClient(app) as client:
        assert client.get("/v1/trading/status").status_code == 401
        assert client.post("/v1/trading/kill", json={}).status_code == 401


def test_private_local_token_permissions(tmp_path):
    token = control_token(tmp_path)
    assert len(token) >= 32
    assert control_token(tmp_path) == token
    assert (tmp_path / "control.token").stat().st_mode & 0o077 == 0


def test_complete_real_workflow_demo_and_durable_kill(tmp_path):
    result = run_demo(tmp_path)
    assert result["completed_cycle"] is True
    assert result["action"] == "BUY"
    assert result["fill_price"] == "125.125"
    assert result["cash"] == "9873.875"
    assert result["state"] == "KILLED"
    assert result["post_kill_orders"] == 0


def test_actual_authentication_rejects_foreign_owner_and_origin(
    bot, monkeypatch
):
    from stock_radar.trading import api

    controller, _, _ = bot
    monkeypatch.setattr(
        api, "service", lambda: (controller, "owner-capability")
    )
    app = FastAPI()
    app.include_router(create_router())
    client = TestClient(app)
    assert (
        client.get(
            "/v1/trading/status",
            headers={"Authorization": "Bearer other-user"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/trading/kill",
            json={},
            headers={
                "Authorization": "Bearer owner-capability",
                "Origin": "https://untrusted.example",
            },
        ).status_code
        == 403
    )
    assert controller.store.status()["state"] == "DISABLED"
    response = client.get(
        "/v1/trading/status",
        headers={
            "Authorization": "Bearer owner-capability",
            "Origin": "http://localhost:3000",
        },
    )
    assert response.status_code == 200
    assert response.json()["state"] == "DISABLED"


def test_stale_owned_mark_blocks_other_security_order(bot):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    with controller.store.transaction() as connection:
        state = controller.store.read(connection)
        state["portfolio"]["positions"]["OLD"] = {
            "quantity": 1,
            "average_cost": "10",
            "mark": "10",
            "mark_at": (NOW - timedelta(days=8)).isoformat(),
        }
        controller.store.save(connection, state)
    with pytest.raises(TradingError, match="Stale portfolio"):
        controller.submit(proposal(), epoch, cycle)
    assert not controller.store.rows("orders")


def test_projected_fee_loss_blocks_order(bot):
    controller = configure_start(bot, max_daily_loss="0.00001")
    epoch, cycle = boundary(controller)
    with pytest.raises(TradingError, match="Projected daily"):
        controller.submit(proposal(), epoch, cycle)
    assert not controller.store.rows("orders")


def test_reconfiguration_cannot_reset_capital_or_mix_modes(bot):
    controller = configure_start(bot)
    controller.control("stop")
    settings = demo_config(NOW).model_dump()
    settings["capital"] = "20000"
    with pytest.raises(TradingError, match="overwritten"):
        controller.configure(Config.model_validate(settings))
    settings = demo_config(NOW).model_dump()
    settings.update(mode="paper", tickers=["AAPL"])
    with pytest.raises(TradingError, match="mix"):
        controller.configure(Config.model_validate(settings))


def test_expired_or_invalid_configuration_is_rejected(bot):
    from pydantic import ValidationError

    controller, _, _ = bot
    data = demo_config(NOW).model_dump()
    data["capital"] = "NaN"
    with pytest.raises(ValidationError):
        Config.model_validate(data)
    data = demo_config(NOW).model_dump()
    data["expires_at"] = NOW - timedelta(seconds=1)
    with pytest.raises(TradingError, match="expiry"):
        controller.configure(Config.model_validate(data))


def test_unauthorized_reduction_cannot_execute(bot):
    controller = configure_start(bot, quantity=3)
    epoch, cycle = boundary(controller)
    controller.submit(
        proposal().model_copy(update={"quantity": 3}), epoch, cycle
    )
    with pytest.raises(TradingError, match="reduction order"):
        controller.submit(
            proposal().model_copy(update={"action": "TRIM", "quantity": 1}),
            epoch,
            cycle,
        )
    assert len(controller.store.rows("orders")) == 1


@pytest.mark.parametrize("architecture", ["E1", "E2", "E3", "E4"])
def test_existing_architectures_run_on_labeled_public_fixture(
    tmp_path, architecture
):
    from stock_radar.trading.analysis import ResearchAnalyzer

    controller = Controller(
        Store(tmp_path / "paper.sqlite"),
        ResearchAnalyzer(Path("/no-private-data")),
        clock=lambda: NOW,
    )
    review = controller.configure(demo_config(NOW, architecture))
    controller.start(review["review_nonce"], True)
    assert controller.cycle()
    assert controller.store.rows("orders")[0]["action"] == "BUY"
    activity = controller.store.rows("activity")[0]["proposal"]["audit"]
    assert activity["label"] == "CONTROLLED_SYNTHETIC_PAPER_DEMO"
    assert activity["outcome_access"] is False
    assert activity["risk"]["status"] == "pass"
    if architecture == "E4":
        assert activity["critic"]["verdict"] == "ACCEPT"
        assert activity["critic"]["eligible"] is True


def test_killed_inflight_worker_can_recover_without_auto_resume(bot):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    controller.control("kill")
    replacement = Controller(
        Store(controller.store.path),
        lambda *args: proposal(),
        clock=lambda: NOW,
    )
    replacement.recover()
    assert replacement.store.status()["state"] == "KILLED"
    assert replacement.store.status()["inflight"] is None
    replacement.control("reset")
    review = replacement.configure(demo_config(NOW))
    replacement.start(review["review_nonce"], True)
    with pytest.raises(TradingError):
        replacement.submit(proposal(), epoch, cycle)
    assert not replacement.store.rows("orders")


def test_overnight_loss_is_not_erased_by_new_day_baseline(bot):
    controller = configure_start(bot, max_daily_loss=".005")
    epoch, cycle = boundary(controller)
    controller.submit(proposal(), epoch, cycle)
    bot[1][0] = NOW + timedelta(days=1)
    # Session expiration is separately extended here solely to isolate daily accounting.
    with controller.store.transaction() as connection:
        state = controller.store.read(connection)
        state["config"]["expires_at"] = (NOW + timedelta(days=2)).isoformat()
        controller.store.save(connection, state)
    crash = proposal().model_copy(
        update={
            "price": Decimal("1"),
            "observed_at": bot[1][0],
            "available_at": bot[1][0],
            "cutoff": bot[1][0],
        }
    )
    with pytest.raises(TradingError, match="Daily simulated loss"):
        controller.submit(crash, epoch, cycle)
    assert len(controller.store.rows("orders")) == 1


def test_late_cancelled_worker_cannot_pause_a_new_authorization(bot):
    controller = configure_start(bot)
    entered, release = Event(), Event()

    def slow(*args):
        entered.set()
        assert release.wait(3)
        return proposal()

    controller.analyzer = slow
    worker = Thread(target=controller.cycle)
    worker.start()
    assert entered.wait(3)
    controller.control("kill")
    replacement = Controller(
        Store(controller.store.path),
        lambda *args: proposal(),
        clock=lambda: NOW,
    )
    replacement.recover()
    replacement.control("reset")
    review = replacement.configure(demo_config(NOW))
    replacement.start(review["review_nonce"], True)
    release.set()
    worker.join(3)
    assert not worker.is_alive()
    assert replacement.store.status()["state"] == "RUNNING"
    assert replacement.store.status()["authorized"] is True
    assert not replacement.store.rows("orders")


def test_kill_retains_positions_without_liquidation(bot):
    controller = configure_start(bot)
    epoch, cycle = boundary(controller)
    controller.submit(proposal(), epoch, cycle)
    killed = controller.control("kill")
    assert killed["portfolio"]["positions"]["DEMO"]["quantity"] == 1
    assert len(controller.store.rows("orders")) == 1
    assert killed["authorized"] is False


def test_transaction_budget_and_cycle_budget_pause_execution(bot):
    controller = configure_start(bot, max_cycles=1)
    assert controller.cycle()
    assert controller.store.status()["state"] == "PAUSED"
    assert controller.store.status()["reason"] == "Cycle budget exhausted"
    assert not controller.cycle()
    with pytest.raises(TradingError, match="exhausted"):
        controller.control("resume")


def test_authorized_scheduler_runs_and_stops_after_kill(bot):
    controller, _, _ = bot
    filled = Event()
    original_submit = controller.submit

    def observed_submit(*args):
        result = original_submit(*args)
        filled.set()
        return result

    controller.submit = observed_submit
    controller.start_worker()
    try:
        configure_start(bot)
        assert filled.wait(3)
        assert controller.control("kill")["state"] == "KILLED"
        assert (
            controller.store.status()["portfolio"]["positions"]["DEMO"][
                "quantity"
            ]
            == 1
        )
        assert not controller.cycle()
        assert len(controller.store.rows("orders")) == 1
    finally:
        controller.close()
        controller._thread.join(3)
    assert not controller._thread.is_alive()


@pytest.mark.parametrize(
    "path", ["config", "portfolio", "orders", "activity", "risk"]
)
def test_frontend_read_endpoints_match_the_paper_ledger(bot, path):
    controller = configure_start(bot)
    assert controller.cycle()
    app = FastAPI()
    app.include_router(create_router())
    app.dependency_overrides[authenticated] = lambda: controller
    client = TestClient(app)
    response = client.get("/v1/trading/" + path)
    assert response.status_code == 200
    body = response.json()
    if path == "portfolio":
        assert body["portfolio"]["positions"]["DEMO"]["quantity"] == 1
        assert body["portfolio"]["cash"] == "9898.900"
        assert body["value"] == "9998.900"
    elif path == "orders":
        assert body["orders"][0]["action"] == "BUY"
        assert body["pending_orders"] == []
    elif path == "risk":
        assert body["daily_trades"] == 1
        assert body["authorized"] is True


def test_paper_mode_uses_strict_availability_without_synthetic_fallback(
    tmp_path, monkeypatch
):
    from stock_radar.trading import analysis
    from stock_radar.agents.tools.historical import HistoricalBundle
    from stock_radar.ingestion.policy.research_eligibility import (
        HistoricalPolicy,
    )

    database = tmp_path / "existing.sqlite"
    database.touch()
    checked = []

    class EmptyStrictGateway:
        def __init__(self, database, ticker, cutoff, policy):
            assert policy is HistoricalPolicy.STRICT
            checked.append(policy)

        def load(self):
            return HistoricalBundle(
                "AAPL",
                NOW,
                HistoricalPolicy.STRICT,
                '{"prices": []}',
                "{}",
                "empty-test",
            )

    monkeypatch.setattr(
        analysis, "HistoricalResearchGateway", EmptyStrictGateway
    )
    data = demo_config(NOW).model_dump()
    data.update(mode="paper", tickers=["AAPL"])
    with pytest.raises(TradingError, match="No eligible"):
        analysis.ResearchAnalyzer(database)(
            Config.model_validate(data),
            "AAPL",
            NOW,
            {"cash": "10000", "positions": {}},
            lambda: None,
        )
    assert checked == [HistoricalPolicy.STRICT]


def test_offline_mode_cannot_mislabel_a_hosted_model():
    from pydantic import ValidationError

    data = demo_config(NOW).model_dump()
    data["model"] = "gpt-4.1"
    with pytest.raises(ValidationError, match="model=null"):
        Config.model_validate(data)


def test_kill_during_actual_graph_model_call_blocks_next_call_and_fill(
    tmp_path, monkeypatch
):
    from stock_radar.trading import analysis

    entered, release = Event(), Event()
    original_model = analysis.ScriptedHistoricalInterpreter

    class DelayedModel:
        def __init__(self):
            self.delegate = original_model()

        def generate(self, request, timeout_ms):
            entered.set()
            assert release.wait(3)
            return self.delegate.generate(request, timeout_ms)

    monkeypatch.setattr(
        analysis, "ScriptedHistoricalInterpreter", DelayedModel
    )
    controller = Controller(
        Store(tmp_path / "paper.sqlite"),
        analysis.ResearchAnalyzer(Path("/no-private-data")),
        clock=lambda: NOW,
    )
    review = controller.configure(demo_config(NOW))
    controller.start(review["review_nonce"], True)
    worker = Thread(target=controller.cycle)
    worker.start()
    assert entered.wait(3)
    assert controller.store.status()["model_calls"] == 1
    controller.control("kill")
    release.set()
    worker.join(3)
    assert not worker.is_alive()
    assert controller.store.status()["state"] == "KILLED"
    assert controller.store.status()["model_calls"] == 1
    assert controller.store.rows("orders") == []


@pytest.mark.parametrize(
    "address,forwarded,origin,expected",
    [
        ("127.0.0.1", None, "http://localhost:3000", 200),
        ("::1", None, "http://127.0.0.1:3000", 200),
        ("::ffff:127.0.0.1", None, "http://localhost:3000", 200),
        ("127.0.0.1", "::ffff:127.0.0.1", "http://localhost:3000", 200),
        ("127.0.0.1", "::1, 127.0.0.1", "http://localhost:3000", 200),
        ("203.0.113.20", None, "http://localhost:3000", 403),
        ("127.0.0.1", "203.0.113.20", "http://localhost:3000", 403),
        ("127.0.0.1", "127.0.0.1, 203.0.113.20", "http://localhost:3000", 403),
        ("127.0.0.1", "invalid", "http://localhost:3000", 403),
        ("127.0.0.1", None, "https://remote.example", 403),
    ],
)
def test_development_token_is_limited_to_local_clients(
    bot, monkeypatch, address, forwarded, origin, expected
):
    from stock_radar.trading import api

    controller, _, _ = bot
    monkeypatch.setattr(
        api, "service", lambda: (controller, "generated-private-capability")
    )
    app = FastAPI()
    app.include_router(create_router())
    client = TestClient(app, client=(address, 50000))
    headers = {"Authorization": "Bearer agentictrade", "Origin": origin}
    if forwarded:
        headers["X-Forwarded-For"] = forwarded
    assert (
        client.get("/v1/trading/status", headers=headers).status_code
        == expected
    )
    assert controller.store.status()["state"] == "DISABLED"


def test_generated_token_remains_supported_with_development_alias(
    bot, monkeypatch
):
    from stock_radar.trading import api

    controller, _, _ = bot
    monkeypatch.setattr(
        api, "service", lambda: (controller, "generated-private-capability")
    )
    app = FastAPI()
    app.include_router(create_router())
    client = TestClient(app, client=("127.0.0.1", 50000))
    assert (
        client.get(
            "/v1/trading/status",
            headers={"Authorization": "Bearer generated-private-capability"},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/v1/trading/status",
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code
        == 403
    )
