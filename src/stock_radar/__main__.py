"""Command-line interface for certified research and replay."""

from argparse import ArgumentParser, Namespace
from contextlib import AbstractContextManager
from datetime import datetime
from dataclasses import asdict
from importlib import import_module
from pathlib import Path
import sys
from typing import Callable, cast

from stock_radar.agents.evaluation.contracts import OutcomeBook
from stock_radar.agents.evaluation.generalist import GeneralistResult
from stock_radar.agents.evaluation.portfolio import PortfolioReplay
from stock_radar.agents.evaluation.reporting import (
    build_artifact,
    write_artifact,
)
from stock_radar.agents.harness.contracts import ContractError, Experiment, utc
from stock_radar.agents.tools.contracts import canonical_json
from stock_radar.application import (
    CertifiedScenario,
    ExecutionMode,
    ExecutionRequest,
    ExecutionResult,
    ARM_RESULT,
    ExecutionStatus,
    execute,
)


def _parser() -> ArgumentParser:
    parser = ArgumentParser(description="Run certified Stock Radar research.")
    parser.add_argument("experiment", choices=(*Experiment, "compare"))
    parser.add_argument(
        "--scenario", required=True, help="Trusted local module:factory"
    )
    parser.add_argument(
        "--mode", choices=tuple(ExecutionMode), default="fixture"
    )
    parser.add_argument(
        "--export", type=Path, help="Write a new 9B JSON artifact"
    )
    _selectors(parser)
    return parser


def _selectors(parser: ArgumentParser) -> None:
    parser.add_argument("--target", help="Certified security ID")
    parser.add_argument(
        "--as-of", help="Certified timezone-aware ISO timestamp"
    )
    parser.add_argument("--manifest-digest")
    parser.add_argument("--policy-id")
    parser.add_argument("--model", help="Pinned provider model identifier")
    parser.add_argument("--timeout-ms", type=int, default=10000)
    parser.add_argument("--max-output-tokens", type=int, default=512)
    parser.add_argument(
        "--audit", action="store_true", help="Print the full execution record"
    )


def _request(args: Namespace) -> ExecutionRequest:
    return ExecutionRequest(
        None if args.experiment == "compare" else Experiment(args.experiment),
        ExecutionMode(args.mode),
        args.target,
        utc(datetime.fromisoformat(args.as_of)) if args.as_of else None,
        args.manifest_digest,
        args.policy_id,
        args.model,
        args.timeout_ms,
        args.max_output_tokens,
    )


SCENARIO_FACTORY = Callable[
    [ExecutionRequest],
    AbstractContextManager[
        tuple[CertifiedScenario, Callable[[], OutcomeBook]]
    ],
]


def _factory(spec: str) -> SCENARIO_FACTORY:
    module, separator, name = spec.partition(":")
    if not separator or not all(
        part.isidentifier() for part in (*module.split("."), name)
    ):
        raise ContractError("scenario must be a local module:factory")
    factory = getattr(import_module(module), name, None)
    if not callable(factory):
        raise ContractError("scenario factory is not callable")
    return cast(SCENARIO_FACTORY, factory)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        request = _request(args)
        with _factory(args.scenario)(request) as (scenario, outcomes):
            result = execute(request, scenario, outcomes)
        if args.export is not None:
            write_artifact(build_artifact(result), args.export)
    except (ImportError, OSError, ValueError) as error:
        print(f"Stock Radar: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    print(result.to_json() if args.audit else _summary(result))
    return 0 if result.status is ExecutionStatus.COMPLETE else 1


def _summary(result: ExecutionResult) -> str:
    return canonical_json(_summary_fields(result))


def _summary_fields(result: ExecutionResult) -> dict[str, object]:
    return {
        "label": result.label,
        "scenario": result.scenario,
        "mode": result.request.mode,
        "status": result.status,
        "digest": result.digest,
        "arms": tuple(asdict(score.summary) for score in result.scores),
        "comparison": (
            tuple(asdict(row) for row in result.comparison.cases)
            if result.comparison
            else None
        ),
        "issues": tuple(row.decision.issue for row in result.executions),
        "portfolio": tuple(
            _portfolio_summary(row) for row in result.portfolio
        ),
        "explanations": tuple(_explanation(row) for row in result.executions),
        "stop_reasons": tuple(_stop_reason(row) for row in result.executions),
    }


def _portfolio_summary(result: PortfolioReplay) -> dict[str, object]:
    return {
        "arm": result.arm,
        "net_return": result.net_return,
        "final_balances": asdict(result.transitions[-1].after),
        "actions": tuple(row.action for row in result.transitions),
    }


def _explanation(row: ARM_RESULT) -> dict[str, object] | None:
    return (
        asdict(row.decision.explanation) if row.decision.explanation else None
    )


def _stop_reason(row: ARM_RESULT) -> str | None:
    if isinstance(row, GeneralistResult):
        return row.execution.result.stop_reason.value
    if row.decision.gate is not None:
        return row.decision.gate.stop_reason.value
    return row.decision.issue.value if row.decision.issue is not None else None


if __name__ == "__main__":
    raise SystemExit(main())
