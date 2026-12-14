"""Summarize selected facts from a Stock Radar audit artifact."""

import argparse
import json
from pathlib import Path
from typing import Any


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or "execution" not in value:
        raise ValueError("expected a Stock Radar execution artifact")
    return value


def _primary(run: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    execution = run["execution"]
    if len(execution["executions"]) != 1:
        raise ValueError("summary expects a single-case run")
    return execution, execution["executions"][0]


def _summary(run: dict[str, Any]) -> str:
    execution, result = _primary(run)
    decision = result["decision"]
    explanation = decision["explanation"]
    outcome = execution["scores"][0]["results"][0]
    scores = execution["scores"][0]["summary"]
    handoffs = result["handoffs"]
    findings = [_finding(row) for row in handoffs]
    reserved = sum(row["execution"]["tokens"] for row in handoffs)
    reserved += result["interpretation"]["execution"]["tokens"]
    return _render_summary(
        run, execution, result, explanation, outcome, scores, findings, reserved
    )


def _finding(handoff: dict[str, Any]) -> str:
    result = handoff["execution"]["result"]
    rows = result.get("findings", [])
    if not rows:
        return f"- {handoff['role']}: no finding was recorded."
    finding = rows[0]
    warnings = ", ".join(finding["warnings"]) or "none"
    return (
        f"- **{handoff['role']}**: {finding['status']}; "
        f"{finding['rationale']} Warnings: {warnings}."
    )


def _render_summary(
    run: dict[str, Any],
    execution: dict[str, Any],
    result: dict[str, Any],
    explanation: dict[str, Any],
    outcome: dict[str, Any],
    scores: dict[str, Any],
    findings: list[str],
    reserved: int,
) -> str:
    decision = result["decision"]
    risk = explanation["risk"]
    counts = scores["counts"]
    return "\n".join(
        (
            "# Primary E3 execution summary",
            "",
            f"- Artifact schema: `{run['schema_version']}`; scenario: "
            f"`{execution['scenario']}`; mode: `fixture`; status: "
            f"`{execution['status']}`.",
            f"- Case: `{decision['case_id']}`; experiment: `E3`; "
            f"model mode: scripted fixture; prompt: "
            f"`{execution['manifest']['arms'][2]['prompt']}`.",
            f"- Specialist handoffs: {', '.join(row['role'] for row in result['handoffs'])}.",
            *findings,
            f"- Decision: **{explanation['action']}**, quantity "
            f"`{explanation['proposed_quantity']}`; reason: "
            f"{explanation['primary_reason']}",
            f"- Risk: `{risk['status']}`; checks: {len(risk['checks'])}; "
            f"violations: {len(risk['violations'])}; warnings: "
            f"{', '.join(explanation['limitations']) or 'none'}.",
            f"- Final gate: `{explanation['gate_status']}`; selection: "
            f"`{decision['selection_status']}`.",
            f"- Evaluation: `{outcome['status']}`; covered {counts['covered']}/"
            f"{scores['case_count']}; failures {counts['failures']}; "
            f"incomplete {counts['incomplete']}; simulated return "
            f"`{scores['cumulative_return']}`; directional hit "
            f"`{outcome['directional_hit']}`.",
            f"- Harness token reservations recorded: {reserved}; actual "
            "provider token usage and latency: unavailable in this fixture run.",
            f"- Audit digest: `{run['digest']}`.",
            "",
            "The score and outcome quotes are certified synthetic fixture "
            "data, not historical investment performance.",
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    summary = _summary(_load(args.artifact)) + "\n"
    if args.output:
        args.output.write_text(summary, encoding="utf-8")
    print(summary, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
