# Stock Radar

Stock Radar's ingestion layer captures immutable market and SEC evidence,
validates it through Components 1–6, and stores admitted revisions in
`data/stock_radar.sqlite`. For the approved 11-symbol cohort, the raw price
archive covers 2025-12-01 through 2026-12-10. Full-history canonical admission
still requires historical SecurityMaster evidence. Historical publication
availability remains unverified.

The frozen Data Ingestion Architecture v1.2 (local editable source)
governs ingestion. The [approved change record](docs/decisions/data-ingestion-architecture-v1.2-changes.md)
explains the transition to v1.2. The frozen multi-agent blueprint and guide are in
`../Stock_Radar_Final_Architecture_Package/`. See the
[provider decision](docs/decisions/adr-0001-v1-data-providers.md),
[contracts](docs/contracts/), and [package consolidation history](docs/history/consolidation.md).

## Offline operation

Run from the project root with the existing Python environment.

```sh
PYTHONPATH=src python -B -m stock_radar.ingestion.daily_ingestion plan --ready-through 2026-12-10
PYTHONPATH=src python -B -m stock_radar.ingestion.daily_ingestion replay --ready-through 2026-12-10
PYTHONPATH=src python -B -m stock_radar.ingestion.daily_ingestion dry-run
```

The [daily ingestion runbook](docs/validation/daily_price_ingestion.md) describes calendar bounds and explicit live authorization.
Preserve the private `.validation-evidence/` archives for lineage and replay.

## Data access

- The research gateway exposes admitted canonical prices to agent roles.
  The separate ingestion readback also supports
  `VERIFIED_RAW_RESEARCH` for qualified read-only inspection.
- Fundamental tools can read admitted revisions with
  `SqliteCanonicalStore.read_assessment` and `read_revision` in
  `stock_radar.ingestion.persistence.sqlite_store`. The
  [Component 6 contract](docs/contracts/component_6.md) describes SEC
  proof verification, exact-row normalization, and replay.
- SEC freshness and missing-evidence planning use
  `stock_radar.ingestion.sec_evidence_plan.plan_sec_issuer_evidence`.

## Verification

```sh
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider
BLACK_CACHE_DIR=/dev/null python -B -m black --check --line-length 79 src tests
PYTHONDONTWRITEBYTECODE=1 python -m mypy --strict --no-incremental --cache-dir /dev/null src/stock_radar
git diff --check
```

The full test suite is verified in the complete local workspace. Several
ingestion and readback regressions use local databases and private evidence
that the submission ZIP excludes. The certified research examples below
run from the extracted ZIP without those files.

### Certified research execution

From the repository root with the project environment active, use the
certified one-case development scenario to run an offline comparison.

```sh
PYTHONPATH=src:tests/agents python -m stock_radar compare --scenario stock_radar_scenario:accept
PYTHONPATH=src:tests/agents python -m stock_radar E4 --scenario stock_radar_scenario:challenge --audit
```

The fixture also supports `stock_radar_scenario:abstain`. Results are labeled
SIMULATED. For one bounded local E2 run with a model already installed, use
the same scenario with `--mode ollama --model <installed-tag> --timeout-ms 20000`.
The CLI returns 1 for incomplete execution and 2 for invalid input. Use
`PYTHONPATH=src python -m stock_radar --help` for selectors and budgets.

## Application architecture

![Stock Radar six-role system architecture](docs/final_project/architecture.svg)

*Architecture overview. The workflow uses serial specialist handoffs;
Risk and final authorization are deterministic. Critic review is E4-only.*

LangGraph coordinates the roles. The Python harness validates state,
tool permissions, budgets and stop conditions. The read-only gateway
retrieves structured evidence, and within-run memory exposes only
admitted role-scoped records. Fundamental interprets filings and facts,
Technical interprets deterministic price indicators, and Sector/Macro
reports supported context or explicit unavailability. Risk validates
portfolio evidence and constraints. Decision synthesizes cited findings
and passes through deterministic validation and the final gate. In E4,
Critic may request one validated Decision revision. E1 and E2 reuse the
same research and evaluation boundaries with their respective baseline
and generalist roles. The shared Ollama adapter serves bounded model-backed
interpretation; it does not control Risk policy or final authorization.

## Reproduce the final-project study

Use Python 3.12. Install the pinned runtime and verification dependencies
from the single requirements file.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

From the repository root, run any of `E1`, `E2`, `E3`, `E4` or
`compare` with the same certified scenario. Use an empty output directory
for export reproduction. The suite also runs the six portfolio actions
with a separate position-aware return denominator.

```sh
PYTHONPATH=src:tests/agents python -m stock_radar E1 --scenario stock_radar_scenario:accept
PYTHONPATH=src:tests/agents python -m stock_radar E2 --scenario stock_radar_scenario:accept
PYTHONPATH=src:tests/agents python -m stock_radar E3 --scenario stock_radar_scenario:accept
PYTHONPATH=src:tests/agents python -m stock_radar E4 --scenario stock_radar_scenario:challenge
mkdir -p /tmp/stock-radar-replay
PYTHONPATH=src:tests/agents python tests/agents/final_project_suite.py /tmp/stock-radar-replay
```

The scripted fixture requires neither network access nor a model. For a
real local attempt, run `ollama list` to find an installed tag and use
`--mode ollama --model <tag>`. See [local observations](docs/final_project/local_model_demo.md)
and the [evaluation protocol](docs/final_project/evaluation_protocol.md).
Use the same Python interpreter for terminal and editor imports. Install
requirements into that interpreter if imports fail. An existing export
path causes an error. Select a new output path for a fresh run.

OpenAI is an optional provider using the official Python SDK and Responses
API. The SDK is included in `requirements.txt`; configure
`OPENAI_API_KEY` in the process environment without placing it in command
arguments, then select `--mode openai --model gpt-6-luna`. Requests use
strict JSON Schema output,
the configured output-token cap and per-call timeout, and SDK retries are
disabled. The adapter does not send temperature or seed because support for
those request parameters is not documented for GPT-6 Luna; the manifest seed
remains pinned for run authorization and audit. OpenAI API usage may incur
charges. Fixture mode makes no provider calls.

```sh
PYTHONPATH=src:tests/agents python -m stock_radar E2 \
  --scenario stock_radar_scenario:accept \
  --mode openai --model gpt-6-luna
```

These examples are research simulations. The application has no live
trading interface. Synthetic returns do not establish investment
performance. Production databases are unnecessary for the certified
study and are excluded from the submission package.
