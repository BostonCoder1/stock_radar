"""Policy opt-in is explicit and does not replace benchmark execution."""

import pytest
from fastapi.testclient import TestClient
from stock_radar.api import main


@pytest.mark.parametrize(
    "arm,scenario",
    [("E3", "accept"), ("E4", "accept"), ("E4", "critic_challenge")],
)
def test_updated_policy_runs_through_api(arm, scenario):
    client = TestClient(main.app)
    reply = client.post(
        "/v1/research/runs",
        json=dict(
            ticker="AAPL",
            experiment=arm,
            scenario=scenario,
            mode="fixture",
            decision_policy="research-v1",
        ),
    )
    assert reply.status_code == 202, reply.text
    record = client.get("/v1/research/runs/" + reply.json()["run_id"]).json()
    assert record["status"] == "complete", record
    assert record["decision_policy"] == "research-v1"
    assert record["result"]["policy_id"] == "evidence-balanced-research-v1"
    assert (
        record["result"]["executions"][0]["decision"]["gate"]["status"]
        == "pass"
    )


def test_updated_policy_rejects_unsupported_arm():
    response = TestClient(main.app).post(
        "/v1/research/runs",
        json=dict(
            ticker="AAPL", experiment="E2", decision_policy="research-v1"
        ),
    )
    assert response.status_code == 422
