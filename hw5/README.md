# Homework 5: Design and Evaluation of an Agentic System

**Suman Gautam** · EN.705.625, Introduction to Agentic AI · Johns Hopkins
University · Fall 2026

This focused demonstration reuses Stock Radar's E3 multi-agent research path.
The harness retrieves a synthetic AAPL case, runs specialist handoffs, checks
risk, validates a Decision, freezes it, and then scores it against a separate
synthetic OutcomeBook. The model is a scripted fixture; no paid model or API
credentials are used.

![Stock Radar E3 architecture](figures/architecture.png)

## Reproduce from the repository root

Use Python 3.12.2 (or a compatible Python 3.12 installation). The commands
below use the active `python` interpreter:

```bash
python --version
python -m venv .venv
source .venv/bin/activate
python -m pip install -r hw5/requirements.txt
```

Run the complete offline demonstration from the repository root:

```bash
python hw5/scripts/run_demo.py
```

The command prints the structured result and writes an audit with a unique
`stock-radar-hw5-run-<id>.json` name in the system temporary directory; the
exact path is printed, so repeated runs do not overwrite or collide.
For a fixed path and a summary, use:

```bash
python hw5/scripts/run_demo.py /tmp/stock-radar-hw5-run.json
python hw5/scripts/generate_summary.py /tmp/stock-radar-hw5-run.json
```

Use a path that does not already exist for an explicit export; the CLI keeps
existing audit files intact and will not overwrite them.

The equivalent application command is:

```bash
PYTHONPATH=src:tests/agents python -m stock_radar E3 \
  --scenario stock_radar_scenario:accept \
  --mode fixture --export /tmp/stock-radar-hw5-run.json
```
The wrapper only sets local import paths and invokes this existing CLI; it
contains no financial reasoning.

## Observed result

The included audit records a complete run, a locally validated BUY proposal
for 10 shares, eight passing risk checks with no violations, and a passing
final gate. The Fundamental finding cites one diluted-EPS observation for
2026 Q3. Technical reports a positive 0.21 five-session return, but its
scripted role mapping labels that finding dissent. Sector/Macro evidence and
four risk metrics are unavailable. The evaluator computes a 0.088 return from
synthetic post-decision quotes; this is not historical backtesting or market
performance.

Representative fields extracted from the included run:

```text
status=complete  action=BUY (10 shares)  risk=pass (8 checks, 0 violations)
gate=gate_passed  evaluation=1/1 covered  synthetic_return=0.088
```

## Included materials

- [Complete execution audit](evidence/execution_audit.json)
- [Captured console log](evidence/execution.log), from the same primary run as the audit. The risk run ID, action, and scored return match.
- [Supplementary Part D evaluation summary](evidence/part_d_supplementary_evaluations.md) · [Structured results](evidence/part_d_supplementary_evaluations.json)
- [E3 abstain-name probe audit](evidence/e3_factory_abstain_probe.json) · [E3 challenge-name probe audit](evidence/e3_factory_challenge_probe.json)
- [LaTeX source](report/Suman_Gautam_HW5.tex) · [References](report/references.bib)
- [Architecture diagram](figures/architecture.png)

Implementation references: `src/stock_radar/__main__.py`,
`src/stock_radar/application.py`,
`src/stock_radar/agents/harness/orchestration.py`,
`src/stock_radar/agents/evaluation/multi_agent.py`,
`src/stock_radar/agents/evaluation/scoring.py`, and fixture modules in
`tests/agents/`.

## Limitations

This one-case fixture demonstrates application control and contracts, not
autonomous LLM quality, generalization, or investment performance. The audit
records token reservations, not provider token usage, and has no latency
measurement. The fixture marks cited evidence PIT eligible, but does not
independently establish real public availability timestamps. No real-model
supplementary run is included. E3 factory probes named `abstain` and `challenge`
still produce the standard BUY path because those fixture settings apply only
to E4 Critic behavior. Existing tests demonstrate component-level Decision
abstention and Risk veto guards, but no full application E3 abstention or veto
run with independent scoring is available.
