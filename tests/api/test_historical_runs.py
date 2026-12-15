"""API integration for opt-in historical research execution."""

import pytest
from pathlib import Path
from test_historical_execution import historical_db, CUTOFF


def test_backend_executes_real_reader_path_with_explicit_policy(
    historical_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient
    from stock_radar.api import main

    monkeypatch.setattr(main, "DATABASE", historical_db)
    client = TestClient(main.app)
    body = {
        "ticker": "AAPL",
        "decision_timestamp": CUTOFF.isoformat(),
        "architecture": "E4",
    }
    research = client.post("/v1/research/historical-runs", json=body)
    assert research.status_code == 200
    assert research.json()["label"] == "HISTORICAL_RESEARCH_ASSUMED_PIT"
    assert research.json()["decision"]["action"] == "HOLD"
    assert research.json()["evaluation"]["covered"] is True
    strict = client.post(
        "/v1/research/historical-runs",
        json={**body, "eligibility_policy": "strict"},
    )
    assert (
        strict.status_code == 200
        and strict.json()["decision"]["action"] == "ABSTAIN"
    )
    assert (
        client.post(
            "/v1/research/historical-runs", json={**body, "mode": "openai"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/research/historical-runs",
            json={**body, "decision_timestamp": "2026-12-07"},
        ).status_code
        == 422
    )
