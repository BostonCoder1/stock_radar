"""The comparison preserves missing E3 decisions in the shared denominator."""

import pytest

from stock_radar.agents.evaluation.baseline import run_baseline
from stock_radar.agents.evaluation.comparison import compare_experiments
from stock_radar.agents.evaluation.contracts import (
    DecisionIssue,
    FrozenDecision,
    OutcomeBook,
)
from stock_radar.agents.harness.contracts import Experiment

from test_evaluation_baseline import _outcome
from test_evaluation_generalist import _fixture, _Model, _run


def test_comparison_preserves_unavailable_e3_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest, inputs = _fixture(monkeypatch)
    book = OutcomeBook(manifest.digest, (_outcome(manifest, "one"),))
    e3 = FrozenDecision(
        manifest.digest,
        "one",
        Experiment.E3,
        None,
        None,
        DecisionIssue.INSUFFICIENT_EVIDENCE,
    )
    report = compare_experiments(
        manifest,
        book,
        e1=(run_baseline(manifest, "one", inputs).decision,),
        e2=(_run(manifest, inputs, _Model()).decision,),
        e3=(e3,),
    )
    assert report.e1.results[0].trade == report.e2.results[0].trade
    summary = report.e3.summary
    assert (summary.counts.abstentions, summary.trade_count) == (1, 0)
