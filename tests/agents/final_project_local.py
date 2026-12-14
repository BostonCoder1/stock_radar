"""Bounded loopback execution and measurement for the final project."""

from argparse import ArgumentParser
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from time import monotonic_ns

from pytest import MonkeyPatch

from stock_radar import application
from stock_radar.agents.evaluation.reporting import (
    build_artifact,
    write_artifact,
)
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.harness.model import (
    InferenceError,
    ModelRequest,
    OllamaModel,
)
from stock_radar.agents.tools.contracts import canonical_json, fingerprint
from stock_radar.application import (
    ExecutionMode,
    ExecutionRequest,
    ExecutionResult,
    execute,
)
from stock_radar_scenario import accept, challenge


@dataclass(frozen=True)
class ModelCall:
    model: str
    prompt: str
    request_digest: str
    timeout_ms: int
    elapsed_ms: int
    reserved_tokens: int
    reply: str | None = None
    error: str | None = None


class MeasuredOllama:
    def __init__(self) -> None:
        self.calls: list[ModelCall] = []
        self.adapter = OllamaModel()

    def generate(self, request: ModelRequest, timeout_ms: int) -> str:
        start = monotonic_ns()
        call = _new_call(request, timeout_ms)
        try:
            reply = self.adapter.generate(request, timeout_ms)
        except InferenceError as error:
            self.calls.append(
                replace(
                    call, elapsed_ms=_elapsed(start), error=error.reason.value
                )
            )
            raise
        self.calls.append(
            replace(call, elapsed_ms=_elapsed(start), reply=reply)
        )
        return reply


def _new_call(request: ModelRequest, timeout_ms: int) -> ModelCall:
    return ModelCall(
        request.config.model,
        request.config.prompt_id,
        fingerprint(asdict(request)),
        timeout_ms,
        0,
        request.reservation,
    )


def _elapsed(start: int) -> int:
    return (monotonic_ns() - start) // 1_000_000


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("arm", choices=("E2", "E4"))
    parser.add_argument("model")
    parser.add_argument("--timeout-ms", type=int, default=45000)
    args = parser.parse_args()
    run(args.output, Experiment(args.arm), args.model, args.timeout_ms)


def run(output: Path, arm: Experiment, tag: str, timeout_ms: int) -> None:
    request = ExecutionRequest(
        arm, ExecutionMode.OLLAMA, model=tag, timeout_ms=timeout_ms
    )
    observer = MeasuredOllama()
    fixture = challenge if arm is Experiment.E4 else accept
    start = monotonic_ns()
    with MonkeyPatch.context() as patch, fixture(request) as (
        scenario,
        outcomes,
    ):
        patch.setattr(application, "OllamaModel", lambda: observer)
        result = execute(request, scenario, outcomes)
    suffix = f"local_{arm.value.lower()}_{tag.replace(':', '_')}"
    _publish(output, suffix, result, observer.calls, _elapsed(start))


def _publish(
    output: Path,
    suffix: str,
    result: ExecutionResult,
    calls: list[ModelCall],
    elapsed: int,
) -> None:
    write_artifact(build_artifact(result), output / f"{suffix}.json")
    audit = {
        "elapsed_ms": elapsed,
        "calls": [asdict(row) for row in calls],
        "execution_digest": result.digest,
        "status": result.status.value,
    }
    with (output / f"{suffix}_calls.json").open(
        "x", encoding="utf-8"
    ) as stream:
        stream.write(canonical_json(audit) + "\n")
    print(
        canonical_json(
            {
                "status": result.status,
                "calls": len(calls),
                "digest": result.digest,
            }
        )
    )


if __name__ == "__main__":
    main()
