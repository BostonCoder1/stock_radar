"""Offline paired policy study: identical evidence, deterministic interpreter."""

from argparse import ArgumentParser
from dataclasses import asdict, replace
from pathlib import Path
from collections import Counter
import json

from stock_radar.agents.decision.research_policy import POLICY_ID
from stock_radar.agents.evaluation.policy_research import with_research_policy
from stock_radar.agents.harness.contracts import Experiment
from stock_radar.agents.tools.contracts import canonical_json
from stock_radar.application import ExecutionMode, ExecutionRequest, execute
from policy_scenarios import SPECS, factory


def run(output: Path) -> dict[str, object]:
    protected = (
        Path(__file__).resolve().parents[2] / "docs/final_project/evidence"
    )
    if output.resolve().is_relative_to(protected):
        raise ValueError("Original experimental evidence is protected")
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    totals = {policy: Counter() for policy in ("original", POLICY_ID)}
    for spec in SPECS:
        for arm in (Experiment.E3, Experiment.E4):
            paired = {}
            for policy in ("original", POLICY_ID):
                request = ExecutionRequest(
                    arm, ExecutionMode.FIXTURE, max_output_tokens=1024
                )
                with factory(request, spec) as (scenario, book):
                    if policy == POLICY_ID:
                        scenario = with_research_policy(scenario)

                    def outcomes():
                        return replace(
                            book(), experiment_digest=scenario.manifest.digest
                        )

                    result = execute(request, scenario, outcomes)
                    again = execute(request, scenario, outcomes)
                    same = result.to_json() == again.to_json()
                    assert same, (spec.key, arm, policy)
                    data = asdict(result)
                    target = output / f"{spec.key}-{arm.value}-{policy}.json"
                    with target.open("x") as stream:
                        stream.write(canonical_json(data) + "\n")
                item = result.executions[0]
                decision = item.decision
                action = (
                    decision.explanation.action.value
                    if decision.explanation
                    else "ABSTAIN"
                )
                risk = decision.risk
                review = (
                    item.revision.request.critique
                    if arm is Experiment.E4
                    else None
                )
                critic = (
                    review.review.outcome.value if review else "not_in_arm"
                )
                reason = (
                    decision.explanation.primary_reason
                    if decision.explanation
                    else str(decision.issue)
                )
                record = {
                    "action": action,
                    "reason": reason,
                    "risk": risk.status.value if risk else "unavailable",
                    "critic": critic,
                    "critic_executed": bool(review and review.execution),
                    "reproducible": same,
                    "issue": decision.issue.value if decision.issue else None,
                    "risk_violations": len(risk.violations) if risk else 0,
                    "gate": (
                        decision.gate.status.value if decision.gate else None
                    ),
                    "model_behavior": "controlled-scripted-interpreter",
                }
                if arm is Experiment.E4:
                    record["critic_revision_count"] = (
                        item.revision.audit.revision_count
                    )
                else:
                    record["critic_revision_count"] = 0
                totals[policy]["attempted"] += 1
                totals[policy]["completed"] += (
                    result.status.value == "complete"
                )
                totals[policy]["abstentions"] += action == "ABSTAIN"
                totals[policy]["actionable"] += action != "ABSTAIN"
                totals[policy]["detected_risk_violations"] += record[
                    "risk_violations"
                ]
                totals[policy]["risk_violations"] += (
                    record["risk_violations"] if action != "ABSTAIN" else 0
                )
                totals[policy]["unsupported_recommendations"] += (
                    action != "ABSTAIN" and record["gate"] != "pass"
                )
                totals[policy]["critic_executions"] += record[
                    "critic_executed"
                ]
                totals[policy]["critic_revisions"] += record[
                    "critic_revision_count"
                ]
                totals[policy]["consistent_repeats"] += same
                paired[policy] = record
            rows.append(
                {
                    "scenario": spec.key,
                    "arm": arm.value,
                    "evidence": {
                        "eps": spec.eps,
                        "momentum_direction": spec.momentum,
                        "position_order": (
                            spec.order.value if spec.order else None
                        ),
                        "quantity": spec.quantity if spec.order else None,
                        "origin": "synthetic_fixture",
                    },
                    **paired,
                }
            )
    summary = {}
    for policy, counter in totals.items():
        summary[policy] = {
            **dict(counter),
            "action_coverage": counter["actionable"] / counter["attempted"],
            "abstention_rate": counter["abstentions"] / counter["attempted"],
            "consistency_rate": counter["consistent_repeats"]
            / counter["attempted"],
        }
    report = {
        "policy": POLICY_ID,
        "scenarios": rows,
        "metrics": summary,
        "limitations": [
            "Scripted evidence interpreter; not a live OpenAI comparison.",
            "Original and updated E3/E4 use identical underlying specialist inputs; policy and run-scoped identifiers differ.",
            "Portfolio order intent and quantity are supplied inputs and prevalidated by Risk, not selected by a portfolio optimizer.",
            "Unsupported recommendation counts measure citation/action/gate validity, not an independent semantic truth benchmark.",
            "No investment-performance superiority is inferred.",
        ],
    }
    with (output / "comparison.json").open("x") as stream:
        stream.write(json.dumps(report, indent=2) + "\n")
    lines = [
        "Scenario | Arm | Original | Updated | Risk | Critic",
        "---|---|---|---|---|---",
    ]
    for row in rows:
        lines.append(
            f"{row['scenario']} | {row['arm']} | {row['original']['action']} | {row[POLICY_ID]['action']} | {row[POLICY_ID]['risk']} | {row[POLICY_ID]['critic']}"
        )
    (output / "comparison.md").write_text("\n".join(lines) + "\n")
    print(json.dumps(summary, indent=2))
    return report


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.output)
