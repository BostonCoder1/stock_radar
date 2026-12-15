# Stock Radar frontend

The existing Next.js workspace presents the authoritative Stock Radar API,
explicit controlled experiments, and a browser-local virtual paper portfolio.
It never executes brokerage transactions or substitutes mock financial values
for failed backend requests.

## Start locally

Use Python 3.12 for the existing backend and Node.js 20 or newer for Next.js.
The test loader additionally requires Node.js 22.15 or newer; validation used
Node.js 24.12.0. Install frontend dependencies with the existing lockfile:

```sh
# From capstone_project/frontend/stock-market-simulation/
npm ci
test -f .env.local || cp .env.example .env.local
npm run dev
```

Start the unchanged backend separately, from `capstone_project/`, using its
installed Python environment:

```sh
PYTHONPATH=src:tests/agents .venv/bin/python -m uvicorn \
  stock_radar.api.main:app --host 127.0.0.1 --port 8000
```

Alternatively, `make dev` at the project root starts both applications.
Open <http://localhost:3000>. Production checks use `npm run build` followed
by `npm start`. Environment values are embedded at build time.

`NEXT_PUBLIC_API_BASE_URL` defaults to `http://127.0.0.1:8000/v1` and must match
the actual backend address. The frontend CSP permits this same origin. The
backend's existing CORS policy remains authoritative. No backend configuration
is changed by this frontend. API credentials must never be placed in browser
settings or `NEXT_PUBLIC_*` variables.

## Pages and evidence modes

- **Dashboard:** stored security coverage and canonical eligibility counts.
- **Stock Research:** descriptive price history, observation-based technical
  returns, available SEC facts, and explicitly opted-in cutoff-selected research
  inputs. The full descriptive chart is independent of the research cutoff.
- **Agent Analysis:** choose either fixed synthetic AAPL inputs or actual stored
  historical inputs. E1 is deterministic; E2–E4 support the modes offered by the
  backend. Historical research supports scripted or installed Ollama inference;
  hosted OpenAI is available only for controlled runs. No provider is called
  automatically. Hosted execution can incur charges.
- **Paper Trading:** select a stored security and enter a virtual fill price.
  TradingView is an external reference and never supplies the fill price.
- **Paper Portfolio:** browser-local balances, positions at average paper cost,
  and virtual orders. These values are simulations, not backend holdings or
  marked-to-market performance. Corrupt or unavailable storage produces an
  explicit error; reset is an explicit user action.
- **Experiments:** backend-recorded artifacts, filtering, and original JSON
  inspection. An empty artifact directory produces an explicit empty state.
- **Data Quality:** canonical classifications returned by the API. Research
  assumptions do not increase strict PIT eligibility counts.
- **Execution History:** controlled runs retained in backend process memory.
  Historical executions return directly and are not retained in this list.
- **Settings:** API health and configuration guidance; no credential inputs.
- **Privacy / Terms:** local storage, external charts, evidence limitations,
  optional providers, and virtual-order disclosures.

Legacy routes remain compatible: `/account` redirects to `/portfolios`,
`/alerts` to `/overview`, and `/investors` and `/wall-street` to `/research`.
Legacy simulator modules are not used by the active research pages.

Strict historical selection accepts only independently verified eligible
observations. The frontend does not relax that policy. Explicit research mode
can use the existing `HISTORICAL_RESEARCH_ASSUMED_PIT` policy. Future, unknown or
unresolved evidence remains subject to backend rejection. Abstention is a valid
result; failed, incomplete and unknown executions are not displayed as success.

The original database has incomplete fundamental coverage. The ordinary
fundamental reader exposes only supported issuer joins; broader prepared
financial context uses the historical research interface. SPY is a benchmark
ETF. Missing financial values remain unavailable.

## Charts and responsiveness

The original palette, typefaces, navigation and dashboard identity are retained.
Layouts use fluid grids; wide tables scroll inside focusable regions; audit IDs
wrap; mobile controls retain touch-friendly sizing. The mobile drawer traps
keyboard focus, closes on Escape, and restores focus to its trigger. The legal
pages and paper-order form use flexible columns. Historical charts resize with
their containers and support keyboard access.

TradingView requires external network access. Set
`NEXT_PUBLIC_TRADINGVIEW_WIDGET=false` before building to disable it. Failed
widget loads show an explicit fallback without generating prices. The Privacy
page discloses that scripts and frames communicate with the external provider.

## Executed checks and reproduction

```sh
npm run typecheck
npm run lint
npm test
npm run build
npm run test:build
```

Unit tests exercise the actual API client, response presentation, UTC input
validation and virtual-ledger behavior. Build smoke tests inspect all 16 actual
production route outputs, referenced stylesheets and intentional redirect
metadata. These checks do not establish browser layout or interaction success.

Integration tests require the original private database and an existing Python
environment with backend dependencies. They call the unchanged FastAPI app in
process through a test-only stdio bridge, avoiding local socket requirements:

```sh
STOCK_RADAR_TEST_PYTHON=../../.venv/bin/python npm run test:integration
```

The integration bridge is not imported by application code. It makes only
read-only data requests and explicit fixture/scripted runs; it never makes paid
provider requests. Missing private data blocks these particular integration
checks, while `npm test`, production builds and controlled demonstrations remain
independent of it. Dependency installation was not repeated during this audit.

## Optional real-browser validation

A separate Playwright installation is needed for browser tests; it is not a
production dependency. In an environment permitting browser launches and local
servers, install it without changing the tracked dependency manifests:

```sh
npm install --no-save --package-lock=false playwright
npx playwright install chromium firefox webkit
# Start the existing frontend and backend in separate terminals first.
npm run test:browser
```

The script covers all 16 routes at widths 320, 375, 390, 414, 768, 1024, 1280,
1440, 1920 and 2560, and captures major-page screenshots at mobile, tablet,
laptop and desktop widths. It also exercises navigation, ticker changes,
controlled E1–E4 and explicitly assumed-PIT historical execution. It selects
only free scripted/deterministic inference. A narrow CSS viewport checks
zoom-equivalent reflow; native browser zoom still requires manual testing.

Results are written to ignored `.audit-artifacts/browser/`. Exit codes are
0 for completed passing checks, 1 for failures, and 2 for unavailable browser
infrastructure. This audit environment denied server socket binding and aborted
the system Chrome launch; Playwright was unavailable. Responsive browser checks,
screenshots, console/network inspection and cross-browser acceptance therefore
remain **BLOCKED / NOT TESTED**, not passed.

See [frontend validation report](FRONTEND_VALIDATION.md) for the page-by-page
review, actual results, modified files and backend preservation evidence.

### Viewport and typography correction

Public, workspace and footer containers now fill the available viewport with
fluid side gutters. Fixed outer width caps no longer confine the landing page
to a small central column on wide monitors. Content columns stack at smaller
breakpoints and chart height follows available width. Prose retains readable
line lengths; wide financial tables retain contained scrolling.


### Automatic screen-based text sizing

Typography now scales proportionally with the viewport. The shared base is
`clamp(24px, calc(18px + 0.75vw), 36px)`: phones retain a readable 24px base,
larger tablets/laptops gradually increase it, and wide monitors reach 36px.
Rem-based labels, body copy, controls, statistics and headings share this scale;
they retain consistent hierarchy instead of independent arbitrary pixel sizes.
Historical chart tick labels use the same relative sizing. Browser zoom remains
under user control, and layout reflows as its available viewport changes.


## API connection

The default browser endpoint is `/api/stock-radar/v1`. Next.js proxies it to `STOCK_RADAR_API_BASE_URL`, defaulting to `http://127.0.0.1:8000/v1`. For a deployed backend, set the server-only upstream URL to its HTTP(S) address including `/v1`. Keep `NEXT_PUBLIC_API_BASE_URL=/api/stock-radar/v1` for same-origin browser requests; do not put API keys in either URL. Restart Next.js after configuration changes. Existing custom direct public URLs remain supported but require appropriate backend CORS configuration.

Start both services with `make dev` from the project root after setup. A proxy does not start the Python backend. In a clean installation, private-data pages report unavailable data while controlled workflows remain usable. The six bundled final audit files are unchanged copies of the public recorded evidence and are clearly identified in Experiments. To synchronize them after an authorized change to source evidence, run `node scripts/sync-recorded-audits.mjs` from this frontend directory; it never writes original evidence.

The frozen descriptive fundamentals endpoint supports the verified AAPL path. Other companies' research-assumed facts are accessible through the Research page's explicit research-availability opt-in and cutoff selection. Missing canonical mappings must not be interpreted as zero financial values.
