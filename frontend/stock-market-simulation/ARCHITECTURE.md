# Architecture: Stock Simulation

Project context for developers. Read it before making changes.

## What this project is
A Next.js web app that simulates stock trading with a virtual currency (`SIM`), live simulated prices and explainable
stock research. There are no accounts and no AI agents: **Get started** opens the dashboard, and the simulated
portfolio is saved in the visitor's browser. A collapsible **trading overlay** (side drawer) sits on every dashboard page.

Goal: fully functional locally on mock data now, structured so a backend engineer can plug in a Python/FastAPI backend
later **without touching any UI component**.

## Tech stack
- Next.js 15.5 (App Router), React 19, TypeScript **strict** (`noUncheckedIndexedAccess` on)
- Tailwind CSS 3, Zustand 4, Recharts 2, TradingView Lightweight Charts 5.2.1, `motion` 12 (landing motion only)
- Run: `npm install`, `npm run dev` (http://localhost:3000). Check: `npm run typecheck`, `npm run lint`, `npm run build`

## Design system
- **Theme:** one dark theme on every page. `<html class="dark theme-burgundy">`; tokens in the `.theme-burgundy` block of
  `globals.css`, registered in `tailwind.config.ts` (add a shade in both places before using it). Background #14110F,
  surface #1D1916, text #F3EEE6, muted #A79E92, soft gold #D9B26A for main buttons and highlights (dark text on gold),
  up #6FBF8E, down #E07A5F (always with an arrow or word too). All text WCAG AA. No theme switch.
- **Type:** IBM Plex Sans for headlines and UI (`font-sans`, `font-display`); IBM Plex Mono for prices, tickers,
  percentages and order numbers (`.tabular-nums` switches to Plex Mono; tickers use `font-mono`). Tabular figures everywhere.
- **Rules:** no drop shadows, no glass blur on content, no pure white, no Inter / Geist / Space Grotesk, no feature cards in
  a row, no bento grids, no checkmark bullet lists, no emoji or sparkle icons, no em dashes in copy. Always: real product
  UI, skeleton loaders while loading, Terms (`/terms`) and Privacy (`/privacy`) pages.
- **Shape:** radius scale is capped (lg/xl 6px, 2xl/3xl 8px). `shadow-card` / `shadow-pop` compile to none: separate with borders.
- **Brand:** name **Stock Simulation**; `LogoMark` + wordmark. Virtual currency written `SIM` (e.g. `SIM 50,000.00`).
  Icons from `src/components/ui/icons.tsx` only. Company logos via `TickerLogo` (Simple Icons, CC0).
- **Landing** (`src/app/page.tsx`, `src/components/landing/`): `LiveLineHero` ("Risk nothing.", random-walk SIMX chart from
  `src/lib/simx.ts`, fixed price panel with demo Buy / Sell, bottom block with **Get started**), word-by-word thesis,
  Markets tables, Try it (quick order that opens the paper-trading ticket), research Leaderboard, How it works, closing CTA.
- **Public pages** share `PublicHeader` (Markets, Leaderboards, Get started) and `SiteFooter`; legal pages use `LegalPage`.
- **Dashboard:** sidebar, top bar (breadcrumb, MOCK DATA badge, alerts), trading overlay (HUD, Portfolio, Watchlist, order ticket).
- **Minimal content:** each page shows only data, controls and short labels. The mock / not-investment-advice disclaimer
  lives in the MOCK DATA badge and the footer.

## Architecture rules (do not break)
1. **Components never call `fetch` or contain mock logic.** Data flow: component → Zustand store (`src/store/*`) →
   `tradingService` → adapter.
2. `src/services/tradingService.ts` is the switchboard, controlled by `NEXT_PUBLIC_USE_MOCK_DATA`:
   `true` → `mockAdapter.ts` (price ticks, SIM ledger, limit orders, alerts); `false` → `fastApiAdapter.ts` (REST + WebSockets).
3. Both adapters implement `TradingAdapter` in `src/services/adapter.ts`. Adding a capability = add it to the interface,
   implement it in **both** adapters, expose it via a store.
4. `src/types/trading.ts` is the JSON contract with the backend. Change it deliberately.
5. **All portfolio math lives in `src/lib/finance.ts`.** Never re-implement formulas in components.
6. `tabular-nums` on every live financial number. Formatting: `sim()` / `simSigned()` for SIM values, `usd()` only for
   real-world reference values. Reuse primitives from `src/components/ui/primitives.tsx`.

## Financial invariants (must always hold)
- Total Equity `E = C + Σ(s_i · P_i)` → `totalEquity`, `portfolioTotals`
- Unrealized P/L `Δ_i = s_i · (P_i − P̄_i)`, `%Δ_i = (P_i − P̄_i)/P̄_i × 100` → `unrealizedPL`, `unrealizedPLPct`
- Solvency: reject BUY if `cash < k · P_j · (1 + τ)` → `isSolvent` (τ = `FEE_RATE`, default 0.001)
- Weighted avg cost `P̄' = (s·P̄ + k·P) / (s + k)` → `weightedAvgCost` (fees excluded from avg cost)
- BUY debits `k·P·(1+τ)`; SELL credits `k·P·(1−τ)`. Orders carry an `idempotencyKey` so double clicks never double-fill.

## Folder map
```
src/app/                      landing (/), /terms, /privacy
src/app/(workspace)/          dashboard: overview, research, wall-street, investors, paper-trading, portfolios,
                              backtesting, alerts, activity, account, settings
src/components/landing/       LiveLineHero, HeroSandbox (Hero, TryTrade, QuickOrder, LandingProvider), MarketSections,
                              LiveLineChart, ScrollThesis, FadeUp
src/components/overlay/       TradingOverlay, HudHeader, HoldingsTable (+LivePrice), Watchlist (+TrendingTopBuys), OrderModal
src/components/providers/     WorkspaceShell (store connection + dashboard layout)
src/components/research/      StockPicker, TargetPanel, InfoGrid, Loading, ErrorCard
src/components/charts/        PriceChartCard, CandleChart, TradingViewChart, EquityChart, Sparkline
src/store/                    useTradingStore (+usePortfolioTotals, useSymbolPriceAlerts), useUiStore, useThemeStore
src/services/                 adapter.ts, tradingService.ts, mockAdapter.ts (+mockPersistence.ts), fastApiAdapter.ts, mockData.ts
src/lib/                      finance.ts, format.ts, candles.ts, chartTheme.ts, simx.ts, cn.ts
src/hooks/                    useAsync, useMediaQuery (BREAKPOINTS, useBodyScrollLock)
```

## Backend contract (proposed; FastAPI)
Base `NEXT_PUBLIC_API_BASE_URL` (default `http://localhost:8000/v1`), errors as `{"detail": "..."}`.
REST: `/quotes`, `/stocks/{symbol}/research`, `/stocks/{symbol}/candles?interval=`, `/stocks/trending`,
`/institutional-activity`, `/portfolios/primary`, `/paper/orders` (Idempotency-Key header), `/paper/reset` (POST),
`/backtests`, `/alerts` (GET/POST), `/alerts/{id}` (DELETE).
WebSockets (`NEXT_PUBLIC_WS_BASE_URL`): `/quotes` → `Quote[]`; `/events` → `TradingEvent` (`order` / `alert` /
`alert_removed` / `reset`). Full table in README.md. The backend must enforce solvency and idempotency server-side.

## Charts
- Simulated candles: `tradingService.getCandles(symbol, interval)` → `Candle[]`, rendered by `CandleChart` (keep the
  Lightweight Charts attribution logo). Live quotes are folded into the last bar with `mergeTick`.
- Real-market chart: `TradingViewChart` embeds TradingView's Advanced Chart widget (third-party script + iframe, USD, real data).
  It is a reference view only, outside the adapter data flow, and must stay labelled as independent of SIM prices.
  Toggle with `NEXT_PUBLIC_TRADINGVIEW_WIDGET`; symbol mapping in `TRADINGVIEW_SYMBOLS` (`src/config/env.ts`).

## Price alerts
`AlertRequest = { symbol, price, direction: 'above' | 'below' }`. Alerts live in `useTradingStore.alerts` (create /
delete / live `alert` events with a toast on trigger). Charts draw them as dashed price lines; "Add alert" on the chart
card lets the user type a price or click the chart to pick one.

## Conventions
- Client components start with `'use client'`. Pages using `useSearchParams` are wrapped in `<Suspense>`.
- All market data, analyst targets, filings and backtests are **synthetic**: keep the disclaimers visible.
- Mock state is saved to localStorage (`src/services/mockPersistence.ts`, key `stocksim-mock-v1`): validated on load
  (older saves with agent fields still load), debounced saves, cross-tab sync via the `storage` event, alerts fire only
  in the visible tab. Reset from the Account page (`resetPortfolio(startingCash)`, SIM 10K / 50K / 100K). The prevClose
  rolls to the last price on a new local day.
- Security headers for every route live in `next.config.mjs` (CSP, frame denial, nosniff, Referrer-Policy, Permissions-Policy, HSTS).
- `.env.local` is gitignored; copy from `.env.example`.
