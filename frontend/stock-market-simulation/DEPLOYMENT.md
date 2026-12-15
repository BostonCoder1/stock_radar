# Vercel deployment

Deploy this Next.js directory, not the Python repository root. The local directory is linked to the Vercel project `stock-market-simulation`; account access is still required to publish.

For Git import, select repository `BostonCoder1/stock_radar`, framework **Next.js**, and root directory **frontend/stock-market-simulation**. Use the lockfile installation command `npm ci`, build command `npm run build`, and Next.js's default output directory. Importing Git deploys committed code; it does not include local working changes.

For a direct deployment of the current local files, use an authenticated Vercel connection or, from this directory:

```sh
npx vercel login
npx vercel deploy --prod
```

## Backend connection

Vercel hosting the frontend does not start the Python API running on your laptop. For connected historical views and agent execution, configure these project environment variables before building:

```text
NEXT_PUBLIC_API_BASE_URL=/api/stock-radar/v1
STOCK_RADAR_API_BASE_URL=https://YOUR-PUBLIC-BACKEND/v1
NEXT_PUBLIC_USE_MOCK_DATA=false
NEXT_PUBLIC_TRADINGVIEW_WIDGET=false
```

Replace the backend placeholder with an actual reachable HTTPS API URL. The existing Next.js rewrite proxies requests through the frontend origin. Never put an OpenAI key, control token, or private database in frontend environment variables or public assets.

Without a public backend, the frontend can still display its bundled, authentic recorded experimental audits. Historical views and execution controls will report the unavailable backend; they are not a working hosted backend demonstration. No synthetic fallback is added.

The optional paper bot remains a local demonstration. Its hardcoded development token is limited to local requests; it is not remote authorization. Do not expose the bot's local SQLite state or attempt to move its worker into this frontend deployment.

## Verification and boundaries

After deployment, verify the home page, `/backtesting` recorded results, and navigation. When a public backend is configured, also verify `/api/stock-radar/v1/health`, historical data, and an explicitly selected offline execution. Do not run paid inference as a deployment smoke test.

The existing font setup downloads IBM Plex fonts during the build. Local build verification may be blocked when internet/DNS access is restricted; that is not a successful production build. Vercel's build must complete before the site is reported as deployed.

`.vercelignore` excludes local environment files, dependencies, caches, databases, and control tokens from CLI uploads. The historical database, academic paper, and research experiment definitions are not changed by this frontend deployment.

References: [Next.js on Vercel](https://vercel.com/docs/frameworks/full-stack/nextjs), [deployment exclusions](https://vercel.com/docs/deployments/vercel-ignore).
