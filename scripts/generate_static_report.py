"""Generate a static experiment report from Stock Radar JSON artifacts."""

from __future__ import annotations

from html import escape
import json
from pathlib import Path
import sys


def _read_cases(directory: Path) -> list[tuple[str, dict[str, object]]]:
    cases = []
    for path in sorted(directory.glob("*.json")):
        artifact = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(artifact, dict) and "arms" in artifact:
            cases.append((path.stem, artifact))
    return cases


def _scenario_row(name: str, artifact: dict[str, object]) -> str:
    execution = artifact.get("execution", {})
    scores = execution.get("scores", []) if isinstance(execution, dict) else []
    rows = []
    for score in scores if isinstance(scores, list) else []:
        results = score.get("results", []) if isinstance(score, dict) else []
        if not results or not isinstance(results[0], dict):
            continue
        result = results[0]
        decision = result.get("decision", {})
        explanation = decision.get("explanation", {})
        risk = decision.get("risk", {})
        trade = result.get("trade") or {}
        values = (
            name,
            decision.get("arm", "N/A"),
            explanation.get("action", "N/A"),
            risk.get("status", "N/A"),
            explanation.get("gate_status", "N/A"),
            result.get("status", "N/A"),
            trade.get("net_return", "N/A"),
        )
        cells = "".join(f"<td>{escape(str(value))}</td>" for value in values)
        rows.append(f"<tr>{cells}</tr>")
    if not rows and isinstance(execution, dict):
        rows.extend(_portfolio_rows(name, execution))
    return "\n".join(rows) or f"<tr><td>{escape(name)}</td><td colspan=5>No scored arm in artifact</td></tr>"


def _portfolio_rows(name: str, execution: dict[str, object]) -> list[str]:
    run_rows = execution.get("executions", [])
    portfolios = execution.get("portfolio", [])
    if not run_rows or not isinstance(run_rows[0], dict):
        return []
    decision = run_rows[0].get("decision", {})
    explanation = decision.get("explanation", {})
    risk = decision.get("risk", {})
    rows = []
    for record in portfolios if isinstance(portfolios, list) else []:
        transitions = record.get("transitions", [])
        action = transitions[0].get("action", "N/A") if transitions else "N/A"
        values = (
            name, record.get("arm", "N/A"), action,
            risk.get("status", "N/A"),
            explanation.get("gate_status", "N/A"), record.get("label", "N/A"),
            record.get("net_return", "N/A"),
        )
        cells = "".join(f"<td>{escape(str(value))}</td>" for value in values)
        rows.append(f"<tr>{cells}</tr>")
    return rows


def _document(rows: list[str], count: int) -> str:
    body = "\n".join(rows)
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Stock Radar controlled experiment report</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:1100px;margin:3rem auto;padding:0 1rem;color:#172333}}table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #bdc7d1;padding:.55rem;text-align:left}}th{{background:#edf3f7}}.note{{border-left:4px solid #c88420;padding:.5rem 1rem;background:#fff8e8}}</style>
<h1>Stock Radar controlled experiment report</h1>
<p>This report summarizes {count} JSON artifacts read from the supplied
experiment output directory. The cases use synthetic observations and scripted
model responses. They test workflow behavior, not historical performance.</p>
<div class="note">Risk validation and final authorization are deterministic.
Outcome scoring is performed after the decision is frozen. This report does not
claim historical PIT certification or investment returns.</div>
<h2>Observed decisions</h2><table><thead><tr><th>Case</th><th>Arm</th><th>Action</th><th>Risk</th><th>Gate</th><th>Evaluation</th><th>Simulated return</th></tr></thead>
<tbody>{body}</tbody></table>
<p>Each row is derived directly from its JSON artifact. Consult the source
artifacts and final-project report for scenario inputs, findings, gate status,
and evaluation limitations.</p></html>"""


def main() -> int:
    if len(sys.argv) != 3:
        raise SystemExit("usage: generate_static_report.py INPUT_DIR OUTPUT_HTML")
    source, target = map(Path, sys.argv[1:])
    cases = _read_cases(source)
    if not cases:
        raise SystemExit(f"no experiment JSON artifacts found in {source}")
    rows = [_scenario_row(name, artifact) for name, artifact in cases]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_document(rows, len(cases)), encoding="utf-8")
    print(f"wrote {target} from {len(cases)} artifacts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
