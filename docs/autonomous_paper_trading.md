# Controlled paper-trading demonstration

This optional local proof of concept demonstrates bounded paper sessions, explicit authorization, and emergency shutdown. Continuous portfolio-aware historical BUY/TRIM/SELL execution is future work. It does not connect to a brokerage, ingest market data, change the original research database, or alter E1–E4 benchmarks. Its portfolio is separate from both historical research and the older browser-local paper portfolio.

## Start and authorize

From the project root:

```sh
make setup                    # Only needed if project dependencies are absent
make bot-status               # Initializes a disabled private ledger and local capability
make dev                      # Frontend :3000; backend 127.0.0.1:8000
```

Open **Autonomous Trading** in the workspace. For local development, enter `agentictrade` and connect. This hardcoded development alias is accepted only for loopback clients and local frontend origins; forwarded remote clients are rejected. The generated secret in `.local-only/trading/control.token` remains supported. Keep that generated secret private. These are bot-control credentials, not OpenAI credentials. The page retains the entered token only in memory. Browser refresh requires reconnecting, but does not silently revoke a previously authorized bounded session.

Enter limits or load the explicitly labeled public DEMO configuration. Select **Review Configuration**, inspect the exact backend-validated settings, check the authorization statement, and select **Start Bot** within five minutes. A new configuration invalidates the old review capability. No financial production limits are preselected.

The ledger fixes its original portfolio name, capital, and data mode. Reconfiguration cannot erase prior losses, trades, or positions. Select all owned securities when reconfiguring. Sessions expire within seven days and require finite cycle and model-call budgets. Overnight UTC windows must be represented as separate authorizations; a session window must start and end within one UTC day.

## Architecture

```mermaid
flowchart TB
  User[Explicit user authorization] --> UI[Autonomous Trading page]
  UI --> API[Bearer-protected local FastAPI controls]
  API --> State[(Separate durable paper state)]
  State --> Worker[Bounded nonoverlapping cycle]
  Worker --> Evidence[Eligible observations at cutoff]
  Evidence --> Graph[Existing historical LangGraph workflow]
  Graph --> Agents[Fundamental / Technical / Generalist / Decision]
  Agents --> Risk[Existing deterministic research Risk checks]
  Risk --> Critic[Eligible E4 Critic and bounded revision]
  Critic --> Freeze[Existing decision validation and freeze]
  Freeze --> Gate[Atomic authorization + actual portfolio risk + idempotency]
  Gate --> Paper[Immediate simulated fill and ledger audit]
  Kill[Emergency kill: UI or local CLI] --> State
  State --> Gate
  Paper --> State
```

The workflow has no outcome reader. Historical replay does not pass later prices or evaluator results to agents. Its existing risk calculation assumes an all-cash starting portfolio; that assumption is preserved and disclosed. The separate execution gate checks actual paper holdings, cash, exposure, and transaction limits again. No model can submit an order, change configuration, or call the broker gateway directly.

## Supported modes and boundaries

| Mode | Evidence | Execution boundary |
|---|---|---|
| Controlled | Public synthetic `DEMO` observations and EPS; no private database or key | Explicitly simulated prices, never presented as a real security |
| Historical | Existing read-only research availability selector; assumed PIT disclosed | Chronological daily cutoffs, no future availability, no historical profitability claim |
| Paper | Existing stored observations with verified availability | Rejects stale or assumed-PIT prices; no automatic refresh, ingestion, or synthetic fallback |

E1 is deterministic. E2 uses the existing Generalist role; E3 uses specialist synthesis; E4 adds eligible bounded Critic review. These reuse the historical workflow's architectural configurations, not the original certified benchmark fixtures. Execution modes are offline scripted interpretation and explicitly configured local Ollama. No OpenAI execution or paid provider fallback is enabled by this module.

The selectable policy is **historical-research-v1**. The existing certified **evidence-balanced research-v1** contract has not been adapted to this bot's dynamic portfolio and assumed historical evidence. It is rejected rather than relabeled. The historical decision workflow can propose BUY, HOLD, AVOID, and ABSTAIN. The execution gateway additionally validates TRIM/SELL against an exact, separately user-authorized owned reduction. No current autonomous analysis adapter generates those reduction proposals; gateway tests establish accounting and authorization support, not end-to-end autonomous TRIM/SELL operation.

## Lifecycle and shutdown

- Initial state: DISABLED. Valid reviewed configuration: READY. Confirmed start: RUNNING.
- Pause revokes pending proposals and scheduling. Explicit resume creates a new authorization epoch within the existing session limits.
- Normal stop records STOPPING then STOPPED in one transaction. No later order can pass the old epoch.
- Kill atomically persists KILLED, revokes authorization, increments the epoch, and prevents further fills. The UI reports successful shutdown only after the backend acknowledges KILLED.
- Kill does **not** liquidate existing holdings. There are no external pending orders: fills are immediate and atomic. Uncommitted proposals are fenced; committed fills remain in the ledger.
- Restart never resumes a running or paused session automatically. A killed session stays killed. Recovery clears orphaned in-flight markers while preserving the kill latch and audit.
- Recover after kill with **Acknowledge kill and reset**, then review a configuration and explicitly authorize a new session. Reset preserves money, holdings, and history.
- On request failure, shutdown status is **unconfirmed**. Use the independent local fallback:

```sh
make bot-kill
make bot-status
```

The local CLI uses the same durable transaction boundary and does not need a running HTTP server. It does not activate a scheduler. An order committed before kill acquires the database lock remains committed; an order attempting the boundary after kill acknowledgement is rejected.

## Execution controls

Each order requires active authorization, an unexpired session, allowed UTC weekday/window, current authorization epoch, valid mandatory evidence, a valid frozen decision, passing workflow risk, eligible timestamps, and fresh marks for owned positions. BUY quantity is the explicit user configuration, not a model-calculated size.

The gate checks cash, fees, slippage, maximum total transaction cost, position exposure, gross exposure, open-position count, daily trade count, and daily loss including projected execution costs. Daily accounting carries the last stored NAV across the UTC boundary before repricing, so a new day cannot erase an overnight loss. Valuation uses stored marks, not live prices. A rejected proposal does not change positions; inspect its recorded proposal and rejection reason for the attempted observation.

A unique ticker/observation/action key prevents duplicate fills after retries and restarts. Repeated analysis of the same observation cannot repeatedly BUY. Reductions require ownership, whole positive available quantity, exact user authorization, and consistent SELL/TRIM semantics. HOLD requires ownership; HOLD, AVOID, and ABSTAIN never create orders. Risk rejection cannot be overridden by a model.

SQLite serializes kill and the final fill in `BEGIN IMMEDIATE` transactions with durable commits. No model inference holds that transaction open. One active cycle is claimed in the store, preventing overlapping controllers from trading concurrently. Run one API worker for this local proof of concept; multiworker orchestration and multiuser deployment are not supported. A second worker restart revokes outstanding grants rather than assuming ownership of a session.

## API

All endpoints require `Authorization: Bearer <local control token>`, including reads. The default supported origins are `http://localhost:3000` and `http://127.0.0.1:3000`. Keep the backend bound to loopback. A same-origin Next.js proxy forwards the control header. This single-owner local capability is not a public multiuser authentication system.

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/v1/trading/status` | Acknowledged state and limits |
| GET / PUT | `/v1/trading/config` | Supported contract / validate and review configuration |
| POST | `/v1/trading/start` | Confirm reviewed configuration with one-use nonce |
| POST | `/v1/trading/pause`, `/resume`, `/stop` | Explicit lifecycle controls |
| POST | `/v1/trading/kill` | Persistent emergency shutdown with JSON reason |
| POST | `/v1/trading/reset` | Acknowledge killed state; no automatic restart |
| POST | `/v1/trading/reduction-authorization` | Exact owned TRIM/SELL authorization while paused; no order submission |
| GET | `/v1/trading/portfolio` | Cash, holdings, stored-mark valuation and P&L |
| GET | `/v1/trading/orders` | Latest 500 fills; no external pending orders |
| GET | `/v1/trading/activity` | Latest 500 lifecycle/decision records; complete ledger remains local |
| GET | `/v1/trading/risk` | Limits, counters, kill latch and current rejection reason |

`STOCK_RADAR_TRADING_DIR` changes the private state directory (default `.local-only/trading`). The directory holds `paper.sqlite` and a mode-0600 `control.token`; both are ignored by Git. `STOCK_RADAR_DATABASE` selects an existing read-only research database for non-demo modes. Do not point the private state directory at submission artifacts. `STOCK_RADAR_TRADING_ORIGINS` can explicitly allow an additional frontend origin; it does not make public deployment safe.

## Verification

```sh
make bot-demo
make bot-test
cd frontend/stock-market-simulation
npm run test:trading
npm run typecheck
npm run lint
```

The public demo creates a fresh temporary ledger and explicitly authorizes one controlled E4 cycle. Observed output: BUY 1 synthetic share at $125.125, $1 fee, $9,873.875 cash, passing research risk and Critic ACCEPT. It then activates kill, rejects three later cycle attempts, reopens the ledger, and verifies KILLED with zero later orders. Full findings, claims, Critic result, timestamps, decision digest, and fills remain in the printed audit directory. This is an execution-safety demonstration, not an investment return experiment.

Validation results and environment limits are recorded in the final implementation response. Browser rendering must be verified separately when browser automation and local socket binding are available. The page uses the existing responsive grid and contained table scrolling, but static rendering and TypeScript do not establish viewport correctness.

### Executed checks

| Check | Actual result |
|---|---|
| New paper-bot suite | 61 passed; includes an actual blocked LangGraph model call followed by kill |
| Existing API and historical workflow regressions | 30 passed; combined run with the then-current 60 bot tests: 90 passed |
| Frontend suite | 46 passed, including 4 new trading client/initial-render tests |
| TypeScript / ESLint | PASS |
| Strict source mypy | 163 source files passed; the 7 new modules were checked again after final changes |
| Controlled E1–E4 bot adapters | All four executed BUY on the explicitly synthetic positive-evidence fixture |
| Demo shutdown | KILLED persisted after reopening; zero subsequent orders |
| Local server startup | BLOCKED: sandbox denied binding ports 3000 and 8000 (`EPERM`) |
| Production frontend build | BLOCKED: existing IBM Plex font downloads could not resolve `fonts.googleapis.com` |
| Browser / responsive screenshots | BLOCKED: Playwright unavailable; no viewport pass is claimed |
| Preservation | Original database and recorded research JSON hashes unchanged; existing source changes limited to API router registration and CORS support |

No dependencies were installed, no paid provider was invoked, and no real-money or brokerage order was submitted during these checks. Deprecation warnings from the installed FastAPI/Starlette versions remain nonblocking. These checks support the controlled demonstration only. Continuous portfolio-aware historical trading remains outside the current submission scope and requires separate implementation and evaluation.

### Changed files

New backend files: `src/stock_radar/trading/__init__.py`, `contracts.py`, `store.py`, `controller.py`, `analysis.py`, and `api.py`; `src/stock_radar/pipelines/autonomous_trading.py`; `tests/trading/test_controller.py`.

Existing backend integration: `src/stock_radar/api/main.py` (router registration, PUT and Authorization CORS support only).

Frontend files under `frontend/stock-market-simulation/`: new `src/app/(workspace)/autonomous-trading/page.tsx`, `src/services/tradingApi.ts`, and `tests/trading.test.mjs`; updated `src/components/layout/nav.ts`, `package.json`, and `INTEGRATION.md`.

Project documentation and wrappers: `README.md`, `Makefile`, and this guide. Existing `.gitignore` already excludes the private state directory; no ignore change was needed. The academic paper and submission ZIP were not edited.
