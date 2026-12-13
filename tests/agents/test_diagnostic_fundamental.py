"""Diagnostic manifest construction preserves the accepted E4 fixture."""

from dataclasses import asdict

import pytest

from diagnostic_fundamental import diagnostic_experiment, diagnostic_manifest
from stock_radar.agents.harness.contracts import Experiment
from test_evaluation_generalist import _fixture


def test_diagnostic_manifest_has_isolated_ninety_second_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, _ = _fixture(monkeypatch)
    original = source.run_manifest("one", Experiment.E4)

    diagnostic_exp = diagnostic_experiment(source)
    diagnostic = diagnostic_manifest(source, "one")

    assert diagnostic.policy.call_timeout_ms == 90000
    assert diagnostic.policy.max_wall_ms >= 90000
    assert diagnostic.request.run_id != original.request.run_id
    assert diagnostic.code_version == "local-fundamental-diagnostic-v1"
    assert diagnostic.prompt_id == original.prompt_id
    assert diagnostic.model_id == "qwen2.5:1.5b"
    assert len({row.policy.policy_id for row in diagnostic_exp.arms}) == 1
    assert len({row.policy.version for row in diagnostic_exp.arms}) == 1
    assert asdict(source.run_manifest("one", Experiment.E4)) == asdict(
        original
    )
