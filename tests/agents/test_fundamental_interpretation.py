"""Interpretation through the graph with a deterministic model boundary."""

from dataclasses import replace
from datetime import date
import json

import pytest

from stock_radar.agents.fundamental import interpretation

from stock_radar.agents.fundamental.contracts import (
    Concept,
    ConceptSelection,
    FundamentalQuery,
)
from stock_radar.agents.fundamental.interpretation import (
    InterpretationRequest,
    PROMPT_ID,
    interpret_fundamentals,
)
from stock_radar.agents.fundamental.metrics import (
    CALCULATOR_VERSION,
    FactSelector,
    MetricId,
    MetricRequest,
)
from stock_radar.agents.harness.model import (
    InferenceError,
    ModelConfig,
    ModelRequest,
    _checked_output,
    strict_json,
)
from stock_radar.agents.harness.state import RunState, StopReason
from stock_radar.agents.harness.bundles import ContextPackage
from stock_radar.agents.harness.memory import WithinRunMemory
from stock_radar.agents.fundamental.contracts import FundamentalEvidenceBundle
from stock_radar.agents.harness.orchestration import RunExecution
from stock_radar.agents.tools.contracts import ErrorCode, FilingArgs
from test_fundamental_calculations import (
    _MSFT_CURRENT,
    _MSFT_PRIOR,
    _msft_manifest,
    bundle,
    fact,
)

CONFIG = ModelConfig("qwen2.5:1.5b", PROMPT_ID, 1, 20000, 384)


def msft_request() -> InterpretationRequest:
    concept = Concept.DILUTED_EPS
    sources = (_MSFT_CURRENT, _MSFT_PRIOR)
    days = (date(2026, 9, 30), date(2025, 9, 30))
    query = FundamentalQuery(
        tuple(ConceptSelection(concept, revision_id=rev) for rev in sources),
        filings=(FilingArgs(form="10-Q", accession="0001193125-26-436133"),),
    )
    inputs = tuple(
        FactSelector(concept, end=day, revision_id=rev)
        for day, rev in zip(days, sources, strict=True)
    )
    metric = MetricRequest(MetricId.DILUTED_EPS_YOY, inputs)
    return InterpretationRequest(query, CONFIG, (metric,))


class FixtureModel:
    def __init__(self, reply: str | None = None, defect: str = "") -> None:
        self.reply = reply
        self.defect = defect
        self.calls: list[tuple[ModelRequest, int]] = []

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        self.calls.append((request, timeout_ms))
        if self.reply is not None:
            return self.reply
        payload = json.loads(request.prompt.split("\n", 1)[1])
        assert (
            payload["metrics"][0]["amount"]
            == "32.25806451612903225806451612903226"
        )
        metric = next(
            row
            for row in payload["claim_options"]
            if row["kind"] == "strength"
        )
        return _reply(metric, self.defect)


def _reply(metric: dict[str, object], defect: str) -> str:
    claims = [metric]
    if defect == "repeat":
        claims.append(metric)
    if defect in ("id", "kind", "value", "unit"):
        claims = [dict(metric, **{defect: "fabricated"})]
    if defect == "missing":
        return '{"claims":[{"kind":"strength","value":"1","unit":"%"}]}'
    return json.dumps({"claims": claims})


def _run(
    model: FixtureModel, tokens: int = 16000, strict: bool = False
) -> RunExecution:
    manifest, target = _msft_manifest(strict)
    policy = replace(manifest.policy, max_tokens=tokens)
    manifest = replace(
        manifest,
        policy=policy,
        calculator_version=CALCULATOR_VERSION,
        model_id=CONFIG.model,
        prompt_id=CONFIG.prompt_id,
        seed=CONFIG.seed,
    )
    return interpret_fundamentals(
        manifest, target, msft_request(), model, clock=lambda: 0
    )


def test_archive_finding_accounts_for_tokens_and_replays() -> None:
    model = FixtureModel()
    result = _run(model)
    assert result.result.stop_reason is StopReason.RETRIEVAL_ONLY
    (finding,) = result.result.findings
    assert finding.signal is None and finding.as_of is None
    assert {"descriptive_only", "historical_availability_unknown"} <= set(
        finding.warnings
    )
    assert (
        "Strength" in finding.rationale
        and "32.25806451612903225806451612903226 %" in finding.rationale
    )
    assert len(finding.evidence_ids) == 2
    assert result.tokens == model.calls[0][0].reservation
    assert result.tool_calls == 3 and len(result.context_ids) == 1
    assert _run(FixtureModel()).digest == result.digest


@pytest.mark.parametrize("strict,tokens", [(True, 16000), (False, 1)])
@pytest.mark.local_evidence
def test_pit_and_budget_stop_before_model(strict: bool, tokens: int) -> None:
    model = FixtureModel()
    result = _run(model, tokens, strict)
    assert not model.calls and not result.result.findings
    if strict:
        assert result.tool_error is ErrorCode.IDENTITY_UNRESOLVED
    else:
        assert result.result.stop_reason is StopReason.BUDGET_EXHAUSTED


@pytest.mark.parametrize(
    "reply,reason",
    [
        (
            '{"summary":"one","summary":"two","citations":["x"]}',
            StopReason.MALFORMED_RESULT,
        ),
        ('{"claims":[]}', StopReason.MALFORMED_RESULT),
        (
            '{"summary":"one","citations":["x"],"signal":"BUY"}',
            StopReason.MALFORMED_RESULT,
        ),
    ],
)
def test_invalid_model_result_is_not_registered(
    reply: str, reason: StopReason
) -> None:
    model = FixtureModel(reply)
    result = _run(model)
    assert result.result.stop_reason is reason
    assert not result.result.findings and len(model.calls) == 1


def test_ollama_metadata_bounds() -> None:
    request = ModelRequest(CONFIG, "a prompt", "{}")
    payload = {
        "model": CONFIG.model,
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 10,
        "eval_count": 12,
        "response": "{}",
    }
    assert _checked_output(payload, request) == "{}"
    for field, value in (
        ("done_reason", "length"),
        ("eval_count", True),
        ("prompt_eval_count", request.input_limit + 1),
    ):
        with pytest.raises(InferenceError):
            _checked_output({**payload, field: value}, request)
    with pytest.raises(InferenceError):
        strict_json("NaN")


@pytest.mark.parametrize(
    "defect", ["id", "kind", "value", "unit", "repeat", "missing"]
)
def test_claim_validation_fails_closed(defect: str) -> None:
    model = FixtureModel(defect=defect)
    result = _run(model)
    expected = (
        StopReason.MALFORMED_RESULT
        if defect == "missing"
        else StopReason.INVALID_EVIDENCE
    )
    assert result.result.stop_reason is expected
    assert not result.result.findings and len(model.calls) == 1


def test_target_mismatch_at_handoff(monkeypatch: pytest.MonkeyPatch) -> None:
    context = interpretation._role_context

    def wrong_target(
        run: RunState,
        memory: WithinRunMemory,
        bundle: FundamentalEvidenceBundle,
    ) -> ContextPackage:
        original = context(run, memory, bundle)
        return replace(
            original, target=replace(original.target, issuer_cik="0000000001")
        )

    monkeypatch.setattr(interpretation, "_role_context", wrong_target)
    model = FixtureModel()
    result = _run(model)
    assert result.result.stop_reason is StopReason.INVALID_EVIDENCE
    assert not result.result.findings and not model.calls


def test_missing_metric_is_reported_as_uncertainty() -> None:
    from stock_radar.agents.fundamental.output_validation import (
        claim_options,
        claim_sources,
        validate_finding,
    )
    from stock_radar.agents.fundamental.calculations import calculate_metrics

    row = fact("eps", Concept.DILUTED_EPS, "3.72", unit="USD/shares")
    evidence = bundle(row)
    metrics = calculate_metrics(
        evidence, (MetricRequest(MetricId.TOTAL_DEBT),)
    )
    sources = claim_sources(evidence, evidence.facts, metrics)
    result = validate_finding(
        json.dumps({"claims": claim_options(sources)}),
        sources,
        evidence,
        metrics,
    )
    assert "metric.insufficient_evidence" in result.warnings
    assert result.evidence_ids == ("eps",)


def test_two_competing_values_for_same_period_are_rejected() -> None:
    from stock_radar.agents.fundamental.output_validation import (
        claim_options,
        claim_sources,
        validate_finding,
    )

    first = fact("first", Concept.DILUTED_EPS, "3.72", unit="USD/shares")
    second = fact("second", Concept.DILUTED_EPS, "4.10", unit="USD/shares")
    evidence = bundle(first, second)
    sources = claim_sources(evidence, evidence.facts, ())
    with pytest.raises(InferenceError) as error:
        validate_finding(
            json.dumps({"claims": claim_options(sources)}),
            sources,
            evidence,
            (),
        )
    assert error.value.reason is StopReason.INVALID_EVIDENCE
