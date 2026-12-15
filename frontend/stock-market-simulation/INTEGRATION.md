# Frontend integration verification — 16 December 2026

## Confirmed findings

The frontend was listening on port 3000; no process was listening on port 8000. Direct requests could not reach the backend. Starting the supported application command was blocked by this environment's `operation not permitted` socket-binding restriction. Therefore actual browser-to-server transport is not claimed as verified.

The unmodified FastAPI application reads the original `data/stock_radar.sqlite`. Its in-process HTTP responses return all 259 prices for each of the ten selected tickers. The descriptive fundamentals endpoint explicitly supports the verified AAPL issuer path; other companies' research-assumed facts are retrieved through the existing research endpoint after explicit opt-in. At the 2026-12-01 21:30 UTC cutoff, AAPL/COST/MSFT return 17/40/41 selected facts respectively.

The frozen recorded-experiment endpoint searches `docs/final_project/evidence`, while final audits are stored under `docs/final_project/openai`; its list is empty. The frontend now also displays six clearly labeled bundled final audits, copied byte-for-byte from the originals. No recorded action, metric, outcome, or source audit was edited.

## Frontend corrections

- Default browser URL `/api/stock-radar/v1` is rewritten by Next.js to the server-only `STOCK_RADAR_API_BASE_URL` (default `http://127.0.0.1:8000/v1`). Browser and upstream origins are separate configuration concerns.
- Connection errors are actionable; HTTP failures never become fabricated financial data.
- Cutoff-selected research financial facts have a table preserving backend values, units, periods, and availability metadata.
- Recorded experiment access is labeled separately from current backend responses and new inference.
- Existing request-keyed state prevents previous ticker responses from appearing under a new selection.

## Executed checks

- Frontend tests: 42 passed, zero failed.
- Actual-backend integration tests through the test-only HTTP/stdio bridge: 19 passed, zero failed. These include all ten ticker readers, controlled E1–E4, Risk veto, historical cutoffs, and server-rendered financial facts. No paid inference was performed.
- TypeScript and ESLint: passed.
- Production build: blocked by unavailable Google Fonts downloads for the existing IBM Plex fonts. Typography was not changed to conceal this limitation.
- Browser/viewport tests: blocked because Playwright is unavailable. No claim of measured 390/768/1366/1920-pixel rendering is made.
- Backend, original database, six source audits, and Git index: SHA-256 preservation check passed.

## Start locally

After setup, run `make dev` from the project root. If the frontend is already running, start only `make backend` in another terminal. The Python backend must remain running. Restart Next.js after changing environment settings. The proxy does not start the backend.

This verification does not update the academic paper, original research evidence, or submission ZIP.

## Optional autonomous paper controls

`/autonomous-trading` uses the same API base and same-origin proxy, with an additional local bearer capability held only in page memory. Initialize disabled state with `make bot-status`, read `.local-only/trading/control.token` locally, then review and authorize configuration in the page. Never use a provider key as this token. Shutdown is confirmed only by a backend `KILLED` response; `make bot-kill` works if HTTP is unavailable. See [the feature guide](../../docs/autonomous_paper_trading.md). Run `npm run test:trading` for request/error/initial-render tests. No real brokerage connection is present.
