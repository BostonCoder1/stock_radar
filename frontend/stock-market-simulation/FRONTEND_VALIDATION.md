# Stock Radar frontend validation

Date: 15 December 2026. Scope: frontend-only corrections, integration and audit.

**Final acceptance: BLOCKED for real-browser validation.** All executable source,
build, unit and in-process integration checks passed. Browser rendering,
interactive acceptance and screenshots were not established in this sandbox.
No claim of complete responsive acceptance is made.

## Backend protection — PASS

A task-start SHA-256 manifest covered **271 protected files**: backend Python
source, original database and local data/backups, root scripts and tests,
dependency/configuration files, original evidence if present, and root Git
index. Rechecking after implementation and API tests found **zero differences**.
The original database SHA-256 remains:

`296d0b84b4aea263f994eec0e5ee14656c802151f17707cc9411bbdb1d303af8`

No backend source, API contract, schema, ingestion workflow, agent, policy,
evaluator, backend configuration or dependency was modified. Existing user
changes were preserved. No staging, commits, pushes or paid provider requests
occurred. `hw5/` was excluded from traversal and modification.

Local hash evidence is in ignored `.audit-artifacts/final/backend-baseline.json`
and `backend-preservation.json`. These audit artifacts are local verification
outputs, separate from original research evidence.

## Page-by-page review

PASS below means individual source/content/contract review and successful
production route output checks. It does **not** mean browser interactions passed.
Every row's real-browser interaction and visual-responsiveness status is BLOCKED.

| Page | Backend or storage mapping | Issues corrected / review | Source/build | Browser |
|---|---|---|---|---|
| `/` | GET stocks, data-quality; external TradingView | Removed premature zero coverage and mislabeled simulated eligibility; fixed narrow navigation CTA; external-chart fallback. | PASS | BLOCKED |
| `/overview` | GET stocks, data-quality | Loading/error/empty states, stable ticker keys, strict eligibility labels, focusable contained table. | PASS | BLOCKED |
| `/research` | GET stocks, prices, technical, fundamentals, research/history/{ticker} | Query ticker selection, request ownership, separate full history and cutoff-selected inputs, real SEC units/periods/accessions, percentage units, raw provenance. | PASS | BLOCKED |
| `/agents` | POST research/runs; GET research/runs/{id}; POST research/historical-runs | Separate controlled/historical forms, AAPL-only fixed fixtures, explicit research opt-in, truthful statuses, bounded polling, actual findings/risk/gate/Critic/evaluation, no default hosted model. | PASS | BLOCKED |
| `/paper-trading` | GET stocks, prices; external chart; browser-local ledger | Fluid form; clear stale price/fill on ticker change; catch order errors synchronously; validate persisted ledger; prevent cash/holding violations; handle storage errors. | PASS | BLOCKED |
| `/portfolios` | Browser-local virtual ledger only | Explicit cost-based simulated equity; corrupt-storage warning without silent overwrite; wrapping positions and contained order table; explicit reset. | PASS | BLOCKED |
| `/backtesting` | GET experiments; GET experiments/{id} | Explicit loading/empty/error states, filtering, status column, original artifact inspection, zero-safe percentage formatting and arm alignment. | PASS | BLOCKED |
| `/data-quality` | GET data-quality | Stored versus canonical counts; strict PIT labeling; separate research annotations; complete loading/error states. | PASS | BLOCKED |
| `/activity` | GET history; GET research/runs/{id} | Refresh and inspect actual retained runs; failed/incomplete statuses; explain process lifetime and exclusion of direct historical runs. | PASS | BLOCKED |
| `/settings` | GET health | Retry, actual API/database status, no credential fields, accurate execution/evidence descriptions. | PASS | BLOCKED |
| `/privacy` | No backend endpoint | Corrected disclosure of local balances/orders, external TradingView traffic, and optional provider processing. | PASS | BLOCKED |
| `/terms` | No backend endpoint | Distinguish brokerage transactions from virtual orders; separate unknown canonical PIT and explicit research assumptions. | PASS | BLOCKED |
| `/account` | 307 to /portfolios | Preserved redirect; verified generated status and location metadata plus target stylesheet references. | PASS | BLOCKED |
| `/alerts` | 307 to /overview | Preserved redirect instead of introducing unsupported alerts. | PASS | BLOCKED |
| `/investors` | 307 to /research | Preserved redirect instead of fabricating institutional activity. | PASS | BLOCKED |
| `/wall-street` | 307 to /research | Preserved redirect instead of fabricating market rankings. | PASS | BLOCKED |

All 76 TypeScript/TSX source modules were inventoried; static import analysis
identified 48 route-reachable modules. Shared active components, hooks, services,
layouts and disclosures were reviewed with the pages. The dormant simulator
adapters, mock fixtures, old overlays and unused landing components are not
imported by the active route tree. Their proposed trading/WebSocket endpoints
are not presented as implemented backend capabilities. Their runtime behavior
is NOT TESTED; they were not activated or removed during this audit.

## Integration and domain correctness — PASS for executed checks

- The active client uses the backend's exact paths and request field names.
  It handles structured validation errors, non-JSON responses, invalid
  collections, cancellation and timeouts. A timeout leaves execution status
  unknown and does not infer success or failure.
- Every stored ticker was exercised through price, technical, fundamental and
  cutoff-selected research readers. API counts, record ordering, numeric types,
  reporting units and explicit unavailable joins were checked.
- Controlled E1–E4, E4 Critic challenge, actual historical E4, strict abstention,
  risk veto, AMZN missing fundamentals, SPY benchmark abstention and XOM's
  ineligible research evidence were executed against the unchanged FastAPI app.
- Integration uses a test-only stdio bridge and FastAPI TestClient. The actual
  frontend request/parsing/presentation code is exercised with real backend
  responses; this is **not** live HTTP/CORS or browser end-to-end validation.
- Financial calculations, evidence selection, risk enforcement, final freezing,
  and scoring stay in Python. Presentation reads returned findings, source IDs,
  typed handoffs, risk checks, gate status, review outcome and evaluation fields.
  No model claims, citations or financial results are invented by the UI.
- Research selection is explicit; the strict policy is never silently relaxed.
  Full descriptive price history is labeled separately from cutoff inputs.
- Only backend-reported fields are formatted. Missing values remain unavailable;
  fractions are converted to percentages for display, with valid zero retained.
  Browser-local paper orders are separately labeled simulations, not backend
  holdings, agent decisions or brokerage operations.

## Responsive and accessibility corrections

Fluid grids replace the paper-order form's fixed column widths. Grid children
can shrink, wide tables scroll within keyboard-focusable regions, and long
audit IDs wrap. Wider screens use more of the available workspace. Mobile
navigation uses a compact CTA, off-canvas drawer, focus trap and Escape handling.
Controls have visible focus and touch-friendly sizing. Legal columns are fluid;
historical charts resize with their containers and expose keyboard access.
The original palette, typography and design identity are preserved.

Static active dark-palette checks passed for seven foreground/surface pairs;
contrast ratios ranged from **5.34:1 to 15.12:1**. This is not a full computed-style
or WCAG conformance assessment. Keyboard operation, touch, focus restoration,
screen-reader behavior, real chart resizing and visual overflow checks remain
BLOCKED pending actual browser execution.

| Requested width | Browser/layout result |
|---:|---|
| 320 | BLOCKED |
| 375 | BLOCKED |
| 390 | BLOCKED |
| 414 | BLOCKED |
| 768 | BLOCKED |
| 1024 | BLOCKED |
| 1280 | BLOCKED |
| 1440 | BLOCKED |
| 1920 | BLOCKED |
| 2560 | BLOCKED |

Native browser zoom: NOT TESTED. Browser console/network and stylesheet HTTP
responses: BLOCKED. Generated stylesheet files and all route references: PASS.
Before/after screenshots: BLOCKED; no screenshots were fabricated.

## Commands and actual outcomes

Commands were run from `frontend/stock-market-simulation/` using Node 24.12.0,
npm 11.6.2 and the existing installed dependencies. API integration used the
existing Python environment through `STOCK_RADAR_TEST_PYTHON`.

| Command / check | Status | Measured result |
|---|---|---|
| `npm run typecheck` | PASS | TypeScript succeeds |
| `npm run lint` | PASS | No ESLint warnings/errors; Next prints its CLI deprecation notice |
| `npm test` | PASS | 38 passed, 0 failed, 0 skipped |
| `STOCK_RADAR_TEST_PYTHON=/tmp/stock-radar-1d-env/bin/python npm run test:integration` | PASS | 16 passed, 0 failed, 0 skipped; actual FastAPI responses |
| `npm run build` | PASS | Production compilation, types, lint and static generation succeed |
| `npm run test:build` | PASS | 16 route checks passed, including four actual 307 redirect metadata checks |
| `node --check tests/browser-audit.mjs` | PASS | Browser-runner syntax only |
| `npm run test:browser` | BLOCKED | Playwright unavailable; exit 2, no browser tests run |
| Next development server on 127.0.0.1:3000 | BLOCKED | Sandbox returns EPERM on bind |
| System Chrome headless launch | BLOCKED | Browser process aborts with exit 134 |
| Firefox / WebKit execution | NOT TESTED | Browser automation engines unavailable |
| Git diff whitespace checks | PASS | Parent and nested frontend checks clean |
| Protected backend/data/config hashes | PASS | 271 checked; 0 changes |

New tests caught and corrected out-of-contract HTTP fixture data and a build
smoke assumption about redirect shells. The final counts above are the completed
retests, not counts from intermediate failed runs. Original research outcomes
and evidence files were not overwritten. The full backend regression suite was
not rerun because backend source and dependencies did not change.

## Screenshots and browser test reproduction

The optional runner in `tests/browser-audit.mjs` covers all pages and requested
widths, saves actual screenshots at 390, 768, 1440 and 2560 widths, and tests mobile
navigation, controlled E1–E4, ticker selection, explicit historical execution,
virtual paper-order persistence/reset and a deliberate API-failure state. It
uses a new isolated browser context and only scripted/deterministic inference.
It requires both local servers, the original data for historical checks, and
separately installed Playwright/browser engines. No screenshot or interactive
result from this unexecuted runner is counted as passed.

See README for setup commands. A narrow CSS viewport checks zoom-equivalent
reflow; native browser zoom requires manual testing. Browser results and
screenshots are written to ignored `.audit-artifacts/browser/` when executable.

## Backend limitations documented without modification

1. Ordinary fundamental endpoints expose only supported issuer mappings; the
   original database's broader prepared context is accessed through the separate
   historical research endpoint. Unsupported ordinary joins remain unavailable.
2. The legacy `/fundamentals/as-of` endpoint requires POC availability tables and
   returns 409 without them. The frontend uses the existing research reader for
   recovered research metadata; it does not create a POC database or change SQL.
3. The quality endpoint reports canonical classifications, not recovered research
   eligibility totals. Labels explicitly preserve that distinction.
4. Recorded experiment artifacts are absent in this checkout. The list/empty
   response was tested. Actual recorded artifact-detail loading is NOT TESTED
   until evidence is restored; the frontend does not generate replacement results.
5. Historical run responses are not persisted in backend process-local history.
   The frontend explains this instead of implying that history contains them.
6. The technical endpoint's insufficient-history reason refers to canonical
   sessions while its reader counts stored observation dates. The frontend labels
   displayed returns by observation count and preserves backend unavailability.
7. CORS, live HTTP transport, external TradingView loading, console behavior and
   cross-browser rendering require an environment allowing local servers/browsers.
8. The existing local submission packager has an explicit frontend allowlist; it
   must include the new frontend tests and this report during the separate final
   packaging task. Its protected script was not modified in this frontend-only task.

## Modified files

Paths are relative to this frontend root and compare source against the original
audit snapshot. Includes subsequent viewport and typography corrections.
Pre-existing unrelated modifications and ignored generated output are excluded.
Dependency versions and the lockfile were not changed.

- `.gitignore`
- `FRONTEND_VALIDATION.md`
- `README.md`
- `next.config.mjs`
- `package.json`
- `src/app/(workspace)/activity/page.tsx`
- `src/app/(workspace)/agents/page.tsx`
- `src/app/(workspace)/backtesting/page.tsx`
- `src/app/(workspace)/data-quality/page.tsx`
- `src/app/(workspace)/overview/page.tsx`
- `src/app/(workspace)/research/page.tsx`
- `src/app/(workspace)/settings/page.tsx`
- `src/app/globals.css`
- `src/app/page.tsx`
- `src/app/privacy/page.tsx`
- `src/app/terms/page.tsx`
- `src/components/charts/CandleChart.tsx`
- `src/components/charts/EquityChart.tsx`
- `src/components/charts/HistoricalPriceChart.tsx`
- `src/components/charts/PriceChartCard.tsx`
- `src/components/charts/TradingViewChart.tsx`
- `src/components/landing/HeroSandbox.tsx`
- `src/components/landing/LiveLineChart.tsx`
- `src/components/landing/LiveLineHero.tsx`
- `src/components/landing/MarketSections.tsx`
- `src/components/layout/LegalPage.tsx`
- `src/components/layout/Logo.tsx`
- `src/components/layout/PublicNav.tsx`
- `src/components/layout/Sidebar.tsx`
- `src/components/layout/SiteFooter.tsx`
- `src/components/overlay/HoldingsTable.tsx`
- `src/components/overlay/HudHeader.tsx`
- `src/components/overlay/OrderModal.tsx`
- `src/components/overlay/TradingOverlay.tsx`
- `src/components/overlay/Watchlist.tsx`
- `src/components/providers/WorkspaceShell.tsx`
- `src/components/research/AsyncNotice.tsx`
- `src/components/research/PaperPortfolioWorkspace.tsx`
- `src/components/research/ResearchParts.tsx`
- `src/components/research/RunResultPanel.tsx`
- `src/components/ui/primitives.tsx`
- `src/hooks/useAsync.ts`
- `src/hooks/useDialogFocus.ts`
- `src/lib/paperLedger.ts`
- `src/lib/researchPresentation.ts`
- `src/services/stockRadarApi.ts`
- `tailwind.config.ts`
- `tests/api_bridge.py`
- `tests/backend.integration.mjs`
- `tests/browser-audit.mjs`
- `tests/build-smoke.mjs`
- `tests/frontend.test.mjs`
- `tests/register-typescript.mjs`

## Final acceptance

Backend preservation, frontend build, source review, client/unit contracts,
actual in-process API integration, and generated route/assets checks: PASS.
Real browser end-to-end acceptance, all viewport/zoom measurements, screenshot
review and interactive accessibility: BLOCKED / NOT TESTED as detailed above.
The environment limitation prevents claiming complete frontend acceptance.

## Screenshot follow-up: fluid containers and consistent typography

The supplied widescreen image revealed excessive side whitespace caused by
fixed outer width caps. Those caps were removed from active landing sections,
footer, workspace and legal-page containers. Shared fluid gutters, flexible
columns and viewport-responsive chart dimensions replace them. The header can
wrap on narrow screens. The page adapts through layout reflow, not forced zoom.

The final typography correction uses a shared viewport-responsive base,
from 16px on phones to 24px on wide screens. All application 9–13px utility text was replaced with the shared readable
scale: proportional supporting text/labels/chart ticks, body-sized inputs,
larger statistics, and standard heading levels. Landing headings use 40/48/60px breakpoints rather
than an oversized viewport-based font. Colors and typefaces are preserved.

This follow-up changes frontend presentation only. Build, type checks, lint,
38 unit tests and 16 production-route checks were rerun. In-process API contracts
were unchanged; prior integration checks remain applicable. Live screenshot and
viewport acceptance remain BLOCKED in this sandbox.

## Readability correction after the supplied screenshot

Main body paragraphs and footer links now use the standard 16px text size.
Labels and secondary metadata retain a 14px minimum. An unavailable market chart
no longer reserves a large empty viewport-scaled chart area: it shows a compact,
honest status with connection settings and a retry action. Available charts have
a bounded responsive height. The landing page no longer stretches the main area
to force a large blank region before its footer.

The supplied screenshot also shows uniform visual reduction (including fixed
pixel logo and header dimensions). Browser zoom/display scaling must be checked
in the live environment; zoom cannot be confirmed from this sandbox. The local
running URL was unreachable here. No CSS zoom or forced scaling workaround was
introduced, and no live browser acceptance is claimed.

## Final requested typography policy: proportional viewport sizing

The user's final preference supersedes the fixed-size policy above. The shared
root now uses `clamp(16px, calc(12px + 0.5vw), 24px)`. All semantic rem-based text
scales together: a 16px minimum base on phones rises to 24px on wide screens.
Supporting text, headings, controls and statistics preserve their relative
sizes, and historical chart ticks use rem units. No forced browser zoom is used.
Build/type/lint and existing frontend tests are rerun for this change. Live
viewport rendering remains unverified because browser execution is blocked.

## Requested 50% font increase

The complete shared root scale was multiplied by 1.5, including its minimum,
viewport expression and maximum. It is now
`clamp(24px, calc(18px + 0.75vw), 36px)`. Rem-based body, labels, controls,
statistics, headings and historical chart labels inherit this increase.
Backend behavior and financial values are unchanged. Browser layout acceptance
remains blocked as documented above.
