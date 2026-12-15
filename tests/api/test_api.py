"""Read-only API contract tests and controlled run validation."""

from fastapi.testclient import TestClient

from stock_radar.api.main import app


def test_health_and_data_quality_use_read_only_database() -> None:
    client = TestClient(app)
    health = client.get("/v1/health")
    quality = client.get("/v1/data-quality")
    assert health.status_code == 200
    assert health.json()["database"] == "read_only"
    assert (
        quality.json()["stored_price_count"]
        >= quality.json()["canonical_price_count"]
    )
    assert quality.json()["stored_price_count"] == (
        quality.json()["canonical_price_count"]
        + quality.json()["unresolved_price_count"]
    )
    assert (
        quality.json()["pit_eligible_price_count"]
        + quality.json()["pit_unknown_price_count"]
        == quality.json()["stored_price_count"]
    )
    assert quality.json()["pit_eligible_price_count"] == 0


def test_stock_listing_and_financial_limitation_are_explicit() -> None:
    client = TestClient(app)
    stocks = client.get("/v1/stocks")
    other = client.get("/v1/stocks/AMZN/fundamentals")
    apple = client.get("/v1/stocks/AAPL/fundamentals")
    assert stocks.status_code == 200
    assert {row["ticker"] for row in stocks.json()} >= {"AAPL", "XOM"}
    assert apple.json()["status"] == "descriptive_only"
    assert other.json()["status"] == "unavailable"


def test_price_readback_normalizes_sqlite_numeric_values() -> None:
    client = TestClient(app)
    records = client.get("/v1/stocks/AAPL/prices").json()["records"]
    assert records
    assert isinstance(records[0]["close"], float)
    assert isinstance(records[0]["volume"], float)
    assert records[0]["identity_status"] in {
        "unresolved",
        "binding_recorded",
        "binding_verified",
    }
    assert records[0]["pit_status"] == "pit_unknown"


def test_technical_readback_uses_stored_observation_dates() -> None:
    response = TestClient(app).get("/v1/stocks/AAPL/technical")
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "descriptive_only"
    assert result["observed_dates"] > 0
    assert result["canonical_sessions"] < result["observed_dates"]
    assert result["five_observation_return"] is not None
    assert result["twenty_observation_return"] is not None


def test_invalid_ticker_and_unavailable_real_data_run_are_rejected() -> None:
    client = TestClient(app)
    invalid = client.get("/v1/stocks/../prices")
    unsupported = client.post(
        "/v1/research/runs",
        json={"ticker": "MSFT", "experiment": "E3", "mode": "openai"},
    )
    assert invalid.status_code in (400, 404)
    assert unsupported.status_code == 422


def test_model_runs_require_explicit_model_and_e1_stays_deterministic(
    monkeypatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "configured-for-validation-only")
    client = TestClient(app)
    missing_model = client.post(
        "/v1/research/runs",
        json={"ticker": "AAPL", "experiment": "E3", "mode": "openai"},
    )
    model_on_baseline = client.post(
        "/v1/research/runs",
        json={
            "ticker": "AAPL",
            "experiment": "E1",
            "mode": "openai",
            "model": "gpt-6-luna",
        },
    )
    assert missing_model.status_code == 422
    assert model_on_baseline.status_code == 422


def test_critic_scenarios_are_restricted_to_e4(monkeypatch) -> None:
    from stock_radar.api import main

    scheduled = []
    monkeypatch.setattr(
        main,
        "_execute_run",
        lambda run_id, request: scheduled.append((run_id, request)),
    )
    client = TestClient(app)
    e3 = client.post(
        "/v1/research/runs",
        json={
            "ticker": "AAPL",
            "experiment": "E3",
            "mode": "fixture",
            "scenario": "critic_inconclusive",
        },
    )
    e4 = client.post(
        "/v1/research/runs",
        json={
            "ticker": "AAPL",
            "experiment": "E4",
            "mode": "fixture",
            "scenario": "critic_challenge",
        },
    )
    assert e3.status_code == 422
    assert e4.status_code == 202
    assert scheduled and scheduled[0][1].scenario.value == "critic_challenge"


def test_scenario_contract_does_not_advertise_false_abstention() -> None:
    from stock_radar.api.schemas import ResearchRunRequest

    request = ResearchRunRequest(
        ticker="AAPL", experiment="E3", mode="fixture", scenario="accept"
    )
    assert request.scenario.value == "accept"
    assert "abstain" not in {item.value for item in type(request.scenario)}
    rejected_alias = TestClient(app).post(
        "/v1/research/runs",
        json={
            "ticker": "AAPL",
            "experiment": "E3",
            "mode": "fixture",
            "scenario": "abstain",
        },
    )
    assert rejected_alias.status_code == 422
