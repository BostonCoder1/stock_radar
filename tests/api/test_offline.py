"""Missing private data must not disable controlled application workflows."""

from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from stock_radar.api import dependencies, main


def test_missing_database_preserves_fixture_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    absent = tmp_path / "absent.sqlite"
    monkeypatch.setattr(dependencies, "DATABASE", absent)
    monkeypatch.setattr(main, "DATABASE", absent)
    client = TestClient(main.app)
    assert client.get("/v1/health").json()["status"] == "degraded"
    assert client.get("/v1/stocks").status_code == 503
    response = client.post(
        "/v1/research/runs",
        json={
            "ticker": "AAPL",
            "experiment": "E4",
            "mode": "fixture",
            "scenario": "critic_challenge",
        },
    )
    assert response.status_code == 202
    result = client.get("/v1/research/runs/" + response.json()["run_id"])
    assert result.json()["status"] == "complete"
    assert not absent.exists()
