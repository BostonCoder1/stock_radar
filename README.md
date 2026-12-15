# Stock Radar

**Suman Gautam · Johns Hopkins University · EN.705.625 — Introduction to Agentic AI · Fall 2026**

I built Stock Radar to study how agents evaluate conflicting financial evidence while following deterministic risk constraints. The system combines financial and technical analysis, evidence retrieval, decision synthesis, and bounded Critic review. Every proposal must pass local validation before independent evaluation.

**[Read the research paper (PDF)](docs/final_project/report/Suman_Gautam_Stock_Radar.pdf)** · [Recorded OpenAI results](docs/final_project/openai/README.md) · [Experimental evidence](docs/final_project/evidence/README.md)

## Quick start

Install **Python 3.12**, **Node.js 20+**, **npm**, and **make**, then run these commands from the extracted project directory containing this README and `Makefile`:

```sh
make setup
make help
make demo
make dev
```

**One setup command: `make setup`.** It checks prerequisites, creates `.venv`, installs backend dependencies (including LangGraph, FastAPI, the OpenAI SDK, and test tools), installs frontend dependencies from `package-lock.json`, and checks offline imports. It requires internet and preserves existing configuration. No environment activation, API key, private database, ingestion, or model call is needed. Re-running it prepares the same environment. TeX is required only to rebuild the paper.

The default demonstration needs **no API key or private database**. After `make dev`, open:

- Frontend: http://localhost:3000
- Backend API documentation: http://127.0.0.1:8000/docs

`make dev` runs both processes in one terminal; it does not open additional terminal windows. Press **Ctrl+C** there to stop both services. For separate logs, follow the [two-terminal instructions](START_HERE.md#run-the-web-application): `make backend` in Terminal 1 and `make frontend` in Terminal 2. Make commands use `.venv/bin/python`; if it is missing, run `make setup` first. On Windows, use WSL.

## Research approach

Fundamentals, momentum, and portfolio limits can point in different directions. Stock Radar separates model interpretation from financial calculations and authorization. The research examines architectural differences, specialist disagreement, Critic intervention, and the treatment of missing or invalid evidence.

![Stock Radar architecture](docs/final_project/figures/architecture.png)

LangGraph routes operations through a scoped tool gateway. Python calculates metrics and enforces Risk, quantities, and the final gate. Outcomes become available to the evaluator only after decisions freeze. Historical research and controlled synthetic experiments use separate evidence paths.

## Agents and implementation

| Component | Responsibility and source |
|---|---|
| Generalist | [Single-agent interpretation](src/stock_radar/agents/evaluation/generalist.py) in E2 |
| Fundamental | [Financial-fact analysis](src/stock_radar/agents/fundamental) with reporting-period and evidence checks |
| Technical | [Price and indicator analysis](src/stock_radar/agents/technical) using deterministic calculations |
| Sector/Macro | [Optional context](src/stock_radar/agents/sector_macro); missing data remains disclosed |
| Risk | [Deterministic constraints](src/stock_radar/agents/risk) and quantity authorization |
| Decision | [Permitted action and evidence-based rationale](src/stock_radar/agents/decision) |
| Critic | [Eligible E4 review](src/stock_radar/agents/critic), with at most one supported revision |

See the [execution harness](src/stock_radar/agents/harness), [retrieval tools](src/stock_radar/agents/tools), [temporal reader](src/stock_radar/ingestion/persistence/research_readback.py), [independent evaluator](src/stock_radar/agents/evaluation/scoring.py), and [functional tests](tests).

## E1–E4 commands

| Experiment | Offline command | Optional OpenAI command |
|---|---|---|
| E1 — deterministic baseline | `make e1` | Not applicable: E1 never uses an LLM |
| E2 — Generalist | `make e2` | `make e2-openai` |
| E3 — specialist coordination | `make e3` | `make e3-openai` |
| E4 — coordination with Critic | `make e4` | `make e4-openai` |

Offline commands use the original controlled benchmark. OpenAI E3/E4 commands use `evidence-balanced-research-v1` and `decision-research-wire-v2`. These are different experimental conditions.

```sh
make compare       # Four-arm acceptance comparison
make experiments   # Six scenarios, portfolio cases, and an HTML report
make results       # Inspect the included measured results
```

Fresh suite outputs are written under `.local-only/experiments/`. To reproduce the separate policy study, use a new directory:

```sh
PYTHONPATH=src:tests/agents .venv/bin/python tests/agents/run_policy_study.py .local-only/policy-study-new
```

## Verified results

These are observed results, not target actions.

| Controlled scenario | E1 | E2 | E3 | E4 |
|---|---|---|---|---|
| Strong fundamentals and momentum | BUY | BUY | BUY | BUY |
| Strong EPS, weak momentum | AVOID | HOLD | AVOID | AVOID |
| Weak EPS, strong momentum | BUY | BUY | HOLD | HOLD |
| Risk veto | ABSTAIN | ABSTAIN | ABSTAIN | ABSTAIN |
| Missing mandatory technical evidence | ABSTAIN | ABSTAIN | ABSTAIN | ABSTAIN |
| Conflicting evidence with Critic review | BUY | BUY | BUY | HOLD |

Across six scenarios, all architectures agreed in **3/6** cases. Each produced recommendations in **4/6** cases. The separate scripted policy study produced **18/22 recommendations (81.8%)**, nine Critic executions, one revision, and zero authorized Risk violations. Its original interpreter explicitly abstained on missing information, so the coverage difference does not isolate a policy effect or establish improved OpenAI performance.

### Final recorded executions

| Execution | Final action | Critic result |
|---|---|---|
| E1 deterministic baseline | BUY | Not in arm |
| E2 OpenAI Generalist | BUY | Not in arm |
| E3 OpenAI multi-agent | HOLD | Not in arm |
| E4 OpenAI Critic workflow | HOLD | Inconclusive; proposal retained |
| E4 OpenAI challenge scenario | AVOID | Accepted; no revision |
| E4 OpenAI portfolio reduction | TRIM | Accepted; no revision |

All six final gates passed. The challenge scenario did not trigger a live revision. TRIM reduced a 20-share position by seven shares using a supplied, Risk-approved order; the model did not optimize that quantity. Inputs and policies differ across runs, so BUY versus HOLD cannot be attributed to architecture alone.

Full records: [controlled experiments](docs/final_project/analysis/offline_controlled), [final OpenAI audits](docs/final_project/openai/README.md), and [measured results](docs/final_project/analysis/verified_results.json). The audit trail follows evidence → findings → Risk → proposal → eligible Critic → final gate → frozen decision → evaluation. Recorded provider durations and tokens cover exposed calls, not complete workflow usage.

## Read the evidence and findings

1. Read the [paper](docs/final_project/report/Suman_Gautam_Stock_Radar.pdf) for the research questions, methods, results, and limitations.
2. Use the [evidence index](docs/final_project/evidence/README.md) to locate controlled comparisons, risk cases, Critic revisions, and the policy study.
3. Open the [recorded OpenAI guide](docs/final_project/openai/README.md), then follow its links to the six original JSON audits. Its portfolio example traces a real recorded decision through Risk, Critic, and the final gate.
4. Run `make results` to inspect the derived [measured summary](docs/final_project/analysis/verified_results.json). Use `make experiments` for new offline outputs; archived audits are preserved.

For example, inspect an entire recorded run without calling OpenAI:

```sh
.venv/bin/python -m json.tool docs/final_project/openai/E3_multi_agent.json
```

Check `execution.executions[0].decision` for the action, rationale, Risk, and gate. E4 review is under `revision.request.critique`. A filename containing “challenge” does not establish that the Critic changed a proposal. See the evidence index for the complete field map.

## Optional OpenAI setup

You can inspect every included OpenAI audit without making another paid request. For new inference, configure credentials on the backend. In macOS zsh:

```zsh
read -s "OPENAI_API_KEY?Enter OpenAI API key: "
echo
export OPENAI_API_KEY
export OPENAI_MODEL='gpt-6-luna'  # Recorded identifier; choose a model available to your account.

make e2-openai
make e3-openai
make e4-openai
```

**These commands may incur charges.** They use a 60-second per-call timeout and a 1,024-output-token limit. Failures are reported without substituting scripted responses. Keep keys out of frontend configuration and Git. See [policy methodology and additional scenarios](docs/final_project/analysis/README.md#decision-policy-and-response-contract).

## Historical data

The private database contains **2,598 prices**, including **2,590 selected observations across ten tickers**, plus **1,277 original financial facts**, **99 supplemental share observations**, and **45 filings**. All selected prices use assumed research availability; independently verified PIT-eligible price count is zero. At declared availability cutoffs, 1,554 selected prices have at least one associated original financial fact.

AMZN, CAT, and UNH lack captured fundamentals; SPY is a benchmark ETF. The private database and raw captures are excluded from submission. Historical views may report unavailable data without preventing controlled demonstrations.

`make ingest-history` and `make ingest-daily` default to planning. Live acquisition requires separate provider configuration and may incur charges. It is not part of setup. See [historical methodology](docs/historical_research_methodology.md), [SEC financial readback](docs/sec_financial_readback.md), and the sanitized [.env.example](.env.example).

## Repository and commands

```text
src/stock_radar/                 Agents, API, ingestion, and operational pipelines
frontend/stock-market-simulation/ Next.js application and dependency lockfile
scripts/                        Setup, startup, and offline report generation
tests/                          Functional tests and controlled fixtures
docs/final_project/             Analysis, audits, figures, LaTeX, and paper
data/                           Private local data; excluded from submission
```

| Command | Purpose |
|---|---|
| `make help`, `make doctor` | List commands and check installed prerequisites/imports |
| `make setup`, `make dev` | Prepare both environments and start the application |
| `make demo`, `make e1` … `make e4` | Run credential-free controlled examples |
| `make compare`, `make experiments`, `make results` | Compare architectures, reproduce scenarios, inspect results |
| `make data-quality` | Read-only quality report; requires the private database |
| `make test` | Run retained backend tests |
| `make clean` | Remove source/test bytecode caches |

## Tests and verification limits

```sh
make test
cd frontend/stock-market-simulation
npm run typecheck
npm run build
npm test
```

The archived research-submission backend run recorded **2,452 passed, zero failed, and 42 skipped**; retired checks are not counted as passed. The optional bot has separate focused tests (`make bot-test`) and was added after that full run. Frontend TypeScript and unit checks passed. An archived production build passed; the latest restricted-environment build was blocked by existing Google Font downloads. Extracted-package offline commands ran with installed dependencies. Fresh installation was blocked by package-index DNS access, and browser automation was unavailable. These limits do not establish a verified clean installation or responsive browser session.

## Limitations and troubleshooting

Small samples, scripted interpretation, unequal inputs, incomplete provider accounting, unadjusted prices, and assumed historical availability limit generalization. The synthetic **8.8%** evaluator example is not historical investment performance. Working memory is run-scoped; bounded revision is not learned adaptation. Stock Radar supports research and simulated decisions, not personalized investment advice or brokerage execution.

- **Failed to fetch:** start `make backend` and check the API URL in frontend Settings.
- **Port already in use:** stop the earlier application launch; startup does not kill unrelated services.
- **Missing historical data:** use the controlled experiments; private data is not required for them.
- **Installation fails:** confirm prerequisites and internet access before retrying `make setup`.

[Research paper PDF](docs/final_project/report/Suman_Gautam_Stock_Radar.pdf) · [Editable LaTeX](docs/final_project/report/Suman_Gautam_Stock_Radar.tex) · [References](docs/final_project/report/references.bib) · [Evidence guide](docs/final_project/evidence/README.md) · [Analysis](docs/final_project/analysis/README.md) · [Architecture PDF](docs/final_project/figures/architecture.pdf)

## Optional paper-trading demonstration

The [Autonomous Trading page](http://localhost:3000/autonomous-trading) is a local demonstration of explicit authorization, bounded monitoring, simulated accounting, and a persistent emergency kill switch. It starts disabled. For local development, connect with `agentictrade`, load the public DEMO configuration, review it, and explicitly confirm Start. The generated private token also remains supported.

```sh
make bot-demo    # Public synthetic E4 example; verifies shutdown and restart
make bot-test    # Focused offline safety checks
make bot-status  # Inspect local state without starting execution
make bot-kill    # Persist shutdown even when the web server is unavailable
```

The page's loaded DEMO configuration permits two evaluations, five seconds apart. It can BUY once; duplicate protection blocks another fill from the same observation, and the cycle limit pauses the session. The terminal `make bot-demo` runs one cycle, then verifies shutdown and restart. These demonstrate execution controls, not a continuous trading strategy. Existing portfolio experiments separately demonstrate supplied, Risk-approved reduction orders.

**Future capability:** connect the portfolio-aware policy to chronological historical replay so changing evidence can support BUY, HOLD, TRIM, and SELL. The current bot adapter does not autonomously generate TRIM or SELL, has no live market feed or brokerage connection, and is excluded from the paper's E1–E4 result tables. See the [demonstration guide](docs/autonomous_paper_trading.md).
