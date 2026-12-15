'use client';

import Link from 'next/link';
import { useEffect, useState } from 'react';
import { FadeUp } from '@/components/landing/FadeUp';
import { PublicHeader } from '@/components/layout/PublicNav';
import { SiteFooter } from '@/components/layout/SiteFooter';
import { useAsync } from '@/hooks/useAsync';
import { stockRadarApi, type StockRecord } from '@/services/stockRadarApi';
import { TradingViewChart } from '@/components/charts/TradingViewChart';
import { Select, Tag } from '@/components/ui/primitives';

export default function HomePage() {
  const state = useAsync(async () => {
    const [stocks, quality] = await Promise.all([stockRadarApi.stocks(), stockRadarApi.quality()]);
    return { stocks, quality };
  }, []);
  const stocks = state.data?.stocks ?? [];
  const quality = state.data?.quality ?? null;
  const unavailable = !!state.error;

  return (
    <div>
      <PublicHeader />
      <main>
        <section className="page-gutter hero-section">
          <div className="grid w-full min-w-0 items-center gap-8 lg:grid-cols-[minmax(0,1.1fr)_minmax(0,0.9fr)] lg:gap-[clamp(2rem,4vw,6rem)]">
            <FadeUp>
              <p className="text-base font-semibold uppercase tracking-[0.12em] text-ink-dim">Evidence-aware financial research</p>
              <h1 className="mt-5 max-w-[14ch] font-display text-4xl sm:text-5xl xl:text-6xl leading-[1.02] tracking-[-0.035em] text-ink">
                Research decisions with <em className="text-ink-muted">evidence and control.</em>
              </h1>
              <p className="mt-7 max-w-[60ch] text-lg leading-relaxed text-ink-muted sm:text-xl">
                Stock Radar organizes financial and market evidence, coordinates specialist analysis, and applies deterministic risk and decision checks. It supports research; paper trading is virtual only.
              </p>
              <div className="mt-9 flex flex-wrap gap-3">
                <Link href="/research" className="inline-flex min-h-12 items-center rounded-md bg-brand px-6 font-semibold text-brand-fg no-underline hover:bg-brand-hover">Explore stock research</Link>
                <Link href="/agents" className="inline-flex min-h-12 items-center rounded-md border border-line-strong px-6 font-semibold text-ink no-underline hover:bg-gray-50">Run an agent scenario</Link>
              </div>
            </FadeUp>
            <FadeUp delay={0.08}><HeroMarketChart stocks={stocks} unavailable={unavailable} loading={state.loading} onRetry={state.reload} /></FadeUp>
          </div>
        </section>

        <section id="workflow" className="page-gutter section-spacing border-t border-line">
          <div className="grid w-full min-w-0 gap-8 lg:grid-cols-[minmax(0,0.8fr)_minmax(0,1.2fr)] lg:gap-[clamp(2rem,4vw,6rem)]">
            <FadeUp>
              <p className="text-base font-semibold uppercase tracking-[0.1em] text-ink-dim">A controlled research workflow</p>
              <h2 className="mt-3 font-display text-3xl leading-tight text-ink">Specialists analyze. The harness validates.</h2>
            </FadeUp>
            <div className="grid gap-5 sm:grid-cols-2">
              {[
                ['Evidence first', 'Inspect stored prices, SEC facts, reporting periods, and data-quality status with their source dates.'],
                ['Specialized analysis', 'Run the supported E1–E4 workflows against their controlled scenarios, including E4 Critic review.'],
                ['Deterministic controls', 'Risk checks, evidence validation, and the final authorization gate remain in the Python backend.'],
                ['Honest limitations', 'Unknown point-in-time availability and missing history remain visible instead of being filled with mock values.'],
              ].map(([title, body]) => (
                <FadeUp key={title} className="border-t border-line-strong pt-4">
                  <h3 className="text-lg font-semibold text-ink">{title}</h3>
                  <p className="mt-2 text-base leading-relaxed text-ink-muted">{body}</p>
                </FadeUp>
              ))}
            </div>
          </div>
        </section>

        <section id="evidence" className="page-gutter section-spacing border-t border-line">
          <div className="w-full min-w-0">
            <div className="flex flex-wrap items-end justify-between gap-4">
              <div>
                <p className="text-base font-semibold uppercase tracking-[0.1em] text-ink-dim">Local database coverage</p>
                <h2 className="mt-3 font-display text-3xl text-ink">Evidence currently available</h2>
              </div>
              <Link href="/data-quality" className="font-semibold text-blue-700 underline">View data quality</Link>
            </div>
            {unavailable ? (
              <p className="mt-8 border border-line p-5 text-ink-muted">The local API is unavailable. Start the Python backend to load database coverage.</p>
            ) : (
              <div className="mt-8 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <Coverage label="Stored tickers" value={quality ? stocks.length : undefined} />
                <Coverage label="Stored price observations" value={quality?.stored_price_count} />
                <Coverage label="SEC financial facts" value={quality?.financial_fact_count} />
                <Coverage label="Strict PIT-eligible prices" value={quality?.pit_eligible_price_count} />
              </div>
            )}
            {quality?.data_label && <Tag tone="warn">{quality.data_label}</Tag>}
            <p className="mt-5 max-w-[90ch] text-base leading-relaxed text-ink-muted">
              {quality?.data_label ? 'Price and SEC values are actual stored observations. Provisional identity, post-close price availability, and acceptance-based financial availability are POC assumptions only. Controlled agent runs remain separate unless explicitly labeled otherwise.' : 'Database observations are displayed with their actual coverage and eligibility. PIT_UNKNOWN rows are descriptive and cannot authorize certified historical decisions. Controlled agent demonstrations use separate synthetic fixtures.'}
            </p>
          </div>
        </section>
      </main>
      <SiteFooter />
    </div>
  );
}

function Coverage({ label, value }: { label: string; value: number | undefined }) {
  return <div className="border border-line bg-surface p-5"><p className="text-base text-ink-muted">{label}</p><p className="mt-2 text-3xl font-semibold tabular-nums text-ink">{value ?? '—'}</p></div>;
}

function HeroMarketChart({ stocks, unavailable, loading, onRetry }: { stocks: StockRecord[]; unavailable: boolean; loading: boolean; onRetry: () => void }) {
  const [ticker, setTicker] = useState('');
  useEffect(() => {
    const first = stocks[0];
    if (first) setTicker((current) => stocks.some((stock) => stock.ticker === current) ? current : first.ticker);
  }, [stocks]);
  return <div className="overflow-hidden rounded-xl border border-line bg-surface shadow-card">
    <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-4 py-3">
      <div><p className="font-semibold text-ink">Market chart</p><p className="text-xs text-ink-muted">TradingView reference</p></div>
      {stocks.length > 0 && <Select aria-label="Chart ticker" value={ticker} onChange={(event) => setTicker(event.target.value)} className="!mb-0 w-auto min-w-[130px]">{stocks.map((stock) => <option key={stock.ticker}>{stock.ticker}</option>)}</Select>}
      {unavailable && <Tag tone="warn">API unavailable</Tag>}
    </div>
    {ticker && !unavailable ? <div className="hero-chart-size"><TradingViewChart symbol={ticker} interval="1D" /></div> : <div className="flex min-h-40 flex-col items-center justify-center gap-4 px-6 py-8 text-center text-base text-ink-muted" role="status"><p>{loading ? 'Loading available market data…' : unavailable ? 'Market data is unavailable. Check the API connection in Settings.' : 'No stored securities are available.'}</p>{!loading && <div className="flex flex-wrap justify-center gap-3"><Link className="inline-flex min-h-11 items-center font-semibold underline" href="/settings">Connection settings</Link><button type="button" className="min-h-11 rounded-md border border-line-strong px-4 font-semibold text-ink" onClick={onRetry}>Retry connection</button></div>}</div>}

    <p className="border-t border-line px-4 py-2 text-xs text-ink-muted">External market chart. Paper orders use a manually entered virtual fill price.</p>
  </div>;
}
