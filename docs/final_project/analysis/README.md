# Verified research analysis

`verified_results.json` is derived by `analyze_results.py` from all final and available earlier hosted audits, fresh controlled suite artifacts, the policy study, and optional read-only SQLite queries. Source audit content is never edited. Provider diagnostics are deduplicated by response ID. Historical fact coverage is an existence test at each price research-availability cutoff, not a complete statement or growth-comparability metric.

Reproduce the controlled suite with `make experiments`. Reproduce the policy study with `PYTHONPATH=src:tests/agents .venv/bin/python tests/agents/run_policy_study.py NEW_DIRECTORY`. Results here are new verification outputs; original evidence remains separate. Figure vector sources are in ../figures and rebuild with `generate_figures.py` using a TeX installation. Rebuilding the database summary requires the private database, which is deliberately excluded from the ZIP.

Final backend verification: 2452 passed, zero failed, 42 skipped. The complete test suite ran once; private-evidence skips remain unverified. Frontend TypeScript and production build passed. These checks do not replace a browser audit or prove a clean dependency installation.

## Decision policy and response contract

The final recorded E3/E4 runs use `evidence-balanced-research-v1` and the compact `decision-research-wire-v2` contract. Default E1–E4 benchmark definitions remain unchanged. Fundamental evidence, Technical evidence, deterministic Risk approval, scoped citations, and temporal eligibility are mandatory. Missing optional Sector/Macro data remains a disclosed limitation. Missing comparable periods cannot support earnings-growth claims.

The model selects a permitted action, concise rationale, evidence IDs with stances, and reconsideration conditions. Python reconstructs exact citations, quantities, scope, supporting/opposing lists, and known uncertainty disclosures. This reconstruction does not fabricate model-selected evidence or imply independent acknowledgment of every warning. Valid replies require a nonblank 1–300-character rationale; original benchmark validators are separate.

HOLD requires an existing verified position. TRIM/SELL require a valid Risk-approved order and sellability; quantity is supplied, not optimized by the model. AVOID declines new exposure without selling an existing holding. E3 has no Critic. E4 reviews eligible proposals and allows at most one supported revision, followed by revalidation and freezing before outcome access.

The policy study changes scripted interpreter behavior as well as policy representation. Its 18/22 coverage is not an external-model improvement. Final hosted-model outcomes and exposed token/latency measurements are documented in [the OpenAI guide](../openai/README.md); earlier failed raw audits are absent from this checkout.

Optional additional hosted scenarios, after secure OpenAI configuration, use these commands (charges apply):

```sh
PYTHONPATH=src:tests/agents .venv/bin/python -m stock_radar.pipelines.decision_policy E4 --scenario policy_scenarios:challenge --policy research-v1 --mode openai --model "$OPENAI_MODEL" --timeout-ms 60000 --max-output-tokens 1024 --output .local-only/E4-challenge-new.json
PYTHONPATH=src:tests/agents .venv/bin/python -m stock_radar.pipelines.decision_policy E4 --scenario policy_scenarios:existing_trim --policy research-v1 --mode openai --model "$OPENAI_MODEL" --timeout-ms 60000 --max-output-tokens 1024 --output .local-only/E4-trim-new.json
```

Output paths must be fresh. The scenario name does not force acceptance, challenge, revision, or a reduction. Model failures never silently substitute scripted inference.
