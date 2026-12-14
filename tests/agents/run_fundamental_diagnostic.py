"""Run one certified Fundamental inference through the Stock Radar harness."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from time import monotonic_ns
from typing import TypedDict
from uuid import uuid4

from pytest import MonkeyPatch

from diagnostic_fundamental import (
    CALL_TIMEOUT_MS,
    diagnostic_experiment,
    diagnostic_manifest,
    fundamental_manifest,
)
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
from stock_radar.agents.fundamental.output_validation import CLAIM_SCHEMA
from stock_radar.agents.evaluation.contracts import ExperimentManifest
from stock_radar.agents.harness.model import (
    InferenceError,
    Model,
    ModelConfig,
    ModelRequest,
    OllamaModel,
)
from stock_radar.agents.harness.contracts import Experiment, RunManifest
from stock_radar.agents.harness.evidence import AgentFinding
from stock_radar.agents.harness.orchestration import RunExecution
from stock_radar.agents.tools import gateway
from stock_radar.agents.tools.contracts import canonical_json, fingerprint
from test_evaluation_generalist import _fixture
from test_evaluation_multi_agent import _financial_and_filing
from test_tool_gateway import clock


@dataclass(frozen=True)
class MeasuredModel:
    delegate: Model
    requests: list[ModelRequest]

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        self.requests.append(request)
        return self.delegate.generate(request, timeout_ms)


class DiagnosticRecord(TypedDict):
    run_id: str
    manifest_digest: str
    model_id: str
    prompt_id: str
    authorized_timeout_ms: int
    request_digest: str
    prompt_bytes: int | None
    schema_bytes: int
    reserved_tokens: int | None
    elapsed_ms: int
    status: str
    error: str | None
    stop_reason: str | None
    finding: dict[str, object] | None
    schema_validation: str
    evidence_citation_pit_validation: str
    recorded_at: str


def main() -> None:
    with MonkeyPatch.context() as patch:
        _execute(patch, Path("docs/final_project/evidence"))


def _execute(patch: MonkeyPatch, output: Path) -> Path:
    source, _ = _fixture(patch)
    experiment = diagnostic_experiment(source)
    base = diagnostic_manifest(source, "one")
    run = fundamental_manifest(base)
    patch.setattr(gateway, "_read_tool", _financial_and_filing)
    request = _request(run)
    model_requests: list[ModelRequest] = []
    model = MeasuredModel(OllamaModel(), model_requests)
    started = monotonic_ns()
    result: RunExecution | None = None
    error: str | None = None
    try:
        result = interpret_fundamentals(
            run,
            experiment.opportunity("one").target,
            request,
            model,
            clock=clock,
        )
    except InferenceError as failure:
        error = failure.reason.value
    except (ValueError, OSError) as failure:
        error = type(failure).__name__
    elapsed = (monotonic_ns() - started) // 1_000_000
    return _write_record(output, run, request, model_requests, result, error, elapsed)


def _e4() -> Experiment:
    return Experiment.E4


def _request(run: RunManifest) -> InterpretationRequest:
    query = FundamentalQuery((ConceptSelection(Concept.DILUTED_EPS),))
    config = ModelConfig(
        run.model_id, PROMPT_ID, run.seed or 1, CALL_TIMEOUT_MS, 256
    )
    return InterpretationRequest(query, config)


def _write_record(
    output: Path,
    run: RunManifest,
    request: InterpretationRequest,
    requests: list[ModelRequest],
    result: RunExecution | None,
    error: str | None,
    elapsed: int,
) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    finding = _finding(result)
    run_result = result.result if result is not None else None
    stop = (
        run_result.stop_reason.value
        if run_result and run_result.stop_reason
        else None
    )
    record: DiagnosticRecord = {
        "run_id": run.request.run_id,
        "manifest_digest": fingerprint(asdict(run)),
        "model_id": run.model_id,
        "prompt_id": PROMPT_ID,
        "authorized_timeout_ms": run.policy.call_timeout_ms,
        "request_digest": fingerprint(asdict(request)),
        "prompt_bytes": requests[0].prompt_bytes if requests else None,
        "schema_bytes": len(CLAIM_SCHEMA.encode("utf-8")),
        "reserved_tokens": requests[0].reservation if requests else None,
        "elapsed_ms": elapsed,
        "status": "finding" if finding else "failed",
        "error": error,
        "stop_reason": stop,
        "finding": asdict(finding) if finding else None,
        "schema_validation": "passed" if finding else "not_accepted",
        "evidence_citation_pit_validation": (
            "passed" if finding else "not_accepted"
        ),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    destination = output / f"diagnostic_fundamental_{uuid4().hex}.json"
    with destination.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, sort_keys=True, separators=(",", ":"))
        stream.write("\n")
    json.loads(destination.read_text(encoding="utf-8"))
    return destination


def _finding(result: RunExecution | None) -> AgentFinding | None:
    if result is None or not result.result.findings:
        return None
    return result.result.findings[0]


if __name__ == "__main__":
    main()
