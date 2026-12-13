"""Verify deterministic reporting over the certified execution scenarios."""

from decimal import Decimal
import json
from pathlib import Path

import pytest

from stock_radar.__main__ import main
from stock_radar.agents.evaluation.reporting import (
    build_artifact,
    write_artifact,
)
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.harness.evidence import Action
from stock_radar.agents.tools.contracts import fingerprint
from stock_radar.application import ExecutionMode, ExecutionRequest, execute
from stock_radar_scenario import challenge
from test_portfolio_actions import PortfolioModel, _execute, _portfolio_pair


def test_four_arm_report_preserves_approved_scores_and_audit() -> None:
    request = ExecutionRequest(None, ExecutionMode.FIXTURE)
    with challenge(request) as (scenario, outcomes):
        result = execute(request, scenario, outcomes)
    artifact = build_artifact(result)
    assert artifact.to_json() == build_artifact(result).to_json()
    entries = {row.arm: row for row in artifact.arms}
    assert entries[Experiment.E3].execution_cost == Decimal(24)
    assert entries[Experiment.E3].turnover == Decimal("1.099")
    assert entries[Experiment.E4].trade_count == 0
    assert artifact.execution.comparison == result.comparison
    assert "certified_benchmark_unavailable" in artifact.unavailable
    encoded = json.loads(artifact.to_json())
    assert encoded.pop("digest") == fingerprint(encoded)


def test_portfolio_report_uses_actual_reduction_friction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _portfolio_pair(monkeypatch, Action.TRIM, "-7", "20")
    result = _execute(monkeypatch, request, PortfolioModel(Action.TRIM))
    (row,) = build_artifact(result).arms
    assert row.exchanged_notional == Decimal(693)
    assert row.execution_cost == Decimal(8)
    assert row.turnover_denominator == Decimal(2900)


def test_cli_publishes_then_refuses_to_overwrite(tmp_path: Path) -> None:
    destination = tmp_path / "execution.json"
    arguments = [
        "E1",
        "--scenario",
        "stock_radar_scenario:accept",
        "--export",
        str(destination),
    ]
    assert main(arguments) == 0
    original = destination.read_bytes()
    assert json.loads(original)["schema_version"] == "9b-v1"
    assert main(arguments) == 2
    assert destination.read_bytes() == original
    assert tuple(tmp_path.iterdir()) == (destination,)


def test_writer_rejects_an_existing_symlink(tmp_path: Path) -> None:
    request = ExecutionRequest(Experiment.E1, ExecutionMode.FIXTURE)
    with challenge(request) as (scenario, outcomes):
        artifact = build_artifact(execute(request, scenario, outcomes))
    existing = tmp_path / "existing"
    existing.write_bytes(b"unchanged")
    destination = tmp_path / "report.json"
    destination.symlink_to(existing)
    with pytest.raises(FileExistsError):
        write_artifact(artifact, destination)
    assert existing.read_bytes() == b"unchanged"
