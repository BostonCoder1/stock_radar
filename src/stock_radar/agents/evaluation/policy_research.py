"""Opt-in research Decision profile and CLI using the existing execution service."""

from argparse import ArgumentParser
from dataclasses import asdict, replace
from pathlib import Path

from stock_radar.agents.decision.research_policy import (
    POLICY_ID,
    PROMPT_ID,
    WIRE_VERSION,
)
from stock_radar.agents.evaluation.contracts import OutcomeBook
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.tools.contracts import canonical_json, fingerprint
from stock_radar.application import (
    CertifiedScenario,
    ExecutionMode,
    ExecutionRequest,
    execute,
)


def with_research_policy(scenario: CertifiedScenario) -> CertifiedScenario:
    """New prompt/version/digest; no changes to evidence or risk policy."""
    original = scenario.manifest
    manifest = replace(
        original,
        strategy_digest=fingerprint((POLICY_ID, original.strategy_digest)),
        code_version=POLICY_ID,
        arms=tuple(
            (
                replace(arm, prompt=PROMPT_ID)
                if arm.arm in (Experiment.E3, Experiment.E4)
                else arm
            )
            for arm in original.arms
        ),
    )
    return replace(
        scenario, name=f"{scenario.name}-{POLICY_ID}", manifest=manifest
    )


def main() -> int:
    from stock_radar.__main__ import _factory

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=("E3", "E4"))
    parser.add_argument(
        "--policy", choices=("original", "research-v1"), default="research-v1"
    )
    parser.add_argument("--scenario", required=True)
    parser.add_argument(
        "--mode", choices=tuple(ExecutionMode), default="fixture"
    )
    parser.add_argument("--model")
    parser.add_argument("--timeout-ms", type=int, default=60000)
    parser.add_argument("--max-output-tokens", type=int, default=1024)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--audit", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[4]
    if args.output is None and not args.audit:
        parser.error("Specify --output or --audit")
    output = args.output.resolve() if args.output else None
    archive = root / "docs/final_project/evidence"
    updated = archive / "openai/updated_policy"
    if (
        output
        and output.is_relative_to(archive)
        and not output.is_relative_to(updated)
    ):
        parser.error(
            "Original experimental evidence is protected; select a new local output path"
        )
    if output and output.exists():
        parser.error("Refusing to overwrite an existing execution artifact")
    request = ExecutionRequest(
        Experiment(args.arm),
        ExecutionMode(args.mode),
        model=args.model,
        timeout_ms=args.timeout_ms,
        max_output_tokens=args.max_output_tokens,
    )
    with _factory(args.scenario)(request) as (scenario, outcome_factory):
        base = scenario.manifest.digest
        if args.policy == "research-v1":
            scenario = with_research_policy(scenario)

        # The outcome factory remains private to the application; rebind approval only.
        def outcomes() -> OutcomeBook:
            return replace(
                outcome_factory(), experiment_digest=scenario.manifest.digest
            )

        result = execute(request, scenario, outcomes)
    body = {
        "policy_id": (
            POLICY_ID if args.policy == "research-v1" else "original-benchmark"
        ),
        "response_contract": (
            WIRE_VERSION if args.policy == "research-v1" else None
        ),
        "original_experiment_digest": base,
        "execution": asdict(result),
        "model_behavior": (
            "scripted" if args.mode == "fixture" else "live-provider"
        ),
    }
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            stream.write(canonical_json(body) + "\n")
    if args.audit:
        print(
            canonical_json(
                {
                    **asdict(result),
                    "policy_id": body["policy_id"],
                    "model_behavior": body["model_behavior"],
                }
            )
        )
        return 0 if result.status.value == "complete" else 1
    print(
        canonical_json(
            {
                "policy": body["policy_id"],
                "status": result.status,
                "actions": [
                    (
                        row.decision.explanation.action
                        if row.decision.explanation
                        else "ABSTAIN"
                    )
                    for row in result.executions
                ],
            }
        )
    )
    return 0 if result.status.value == "complete" else 1
