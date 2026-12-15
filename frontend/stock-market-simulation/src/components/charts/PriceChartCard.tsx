'use client';

import { TickerLogo } from '@/components/ui/TickerLogo';
import dynamic from 'next/dynamic';
import { useEffect, useState } from 'react';
import { TradingViewChart } from '@/components/charts/TradingViewChart';
import { IconBell, IconClose } from '@/components/ui/icons';
import { Note } from '@/components/ui/primitives';
import { env } from '@/config/env';
import { useAsync } from '@/hooks/useAsync';
import { cn } from '@/lib/cn';
import { pct, sim } from '@/lib/format';
import { tradingService } from '@/services/tradingService';
import { useSymbolPriceAlerts, useTradingStore } from '@/store/useTradingStore';
import { useUiStore } from '@/store/useUiStore';
import type { CandleInterval } from '@/types/trading';

// Lightweight Charts needs the DOM; load it client-side only.
const CandleChart = dynamic(() => import('./CandleChart'), {
  ssr: false,
  loading: () => <ChartSkeleton />,
});

type Source = 'sim' | 'market';
const INTERVALS: CandleInterval[] = ['5m', '1h', '1D', '1W'];
const INTERVAL_LABEL: Record<CandleInterval, string> = { '5m': '5m', '1h': '1H', '1D': '1D', '1W': '1W' };

function ChartSkeleton() {
  return <div className="h-full w-full animate-pulse rounded-lg bg-gray-50" aria-label="Loading chart" />;
}

const chip = (active: boolean) =>
  cn(
    'min-h-[32px] shrink-0 rounded-lg px-3 text-xs font-semibold transition',
    active ? 'bg-ink text-surface' : 'text-ink-muted hover:bg-gray-100 hover:text-ink',
  );

/**
 * Price chart for the selected symbol.
 * - "Simulated": candlesticks of the SIM price the app trades on (live ticks).
 * - "Real market": TradingView's embedded chart (USD, real data, for reference).
 */
export function PriceChartCard({ showPicker = false, className }: { showPicker?: boolean; className?: string }) {
  const symbol = useUiStore((s) => s.selectedSymbol);
  const select = useUiStore((s) => s.selectSymbol);
  const quotes = useTradingStore((s) => s.quotes);
  const quote = quotes[symbol];
  const [source, setSource] = useState<Source>('sim');
  const [interval, setTimeframe] = useState<CandleInterval>('1D');
  const candles = useAsync(() => tradingService.getCandles(symbol, interval), [symbol, interval]);
  const market = source === 'market' && env.tradingViewWidget;
  const chg = quote && quote.prevClose ? ((quote.price - quote.prevClose) / quote.prevClose) * 100 : 0;

  // ── Price alerts on the chart ──
  const alerts = useSymbolPriceAlerts(symbol);
  const createAlert = useTradingStore((s) => s.createAlert);
  const deleteAlert = useTradingStore((s) => s.deleteAlert);
  const notify = useUiStore((s) => s.notify);
  const [alertOpen, setAlertOpen] = useState(false);
  const [draft, setDraft] = useState('');
  const [saving, setSaving] = useState(false);
  const draftPrice = Number(draft);
  const draftValid = Number.isFinite(draftPrice) && draftPrice > 0;
  const direction = quote && draftValid && draftPrice < quote.price ? 'below' : 'above';

  useEffect(() => setAlertOpen(false), [symbol]);
  useEffect(() => {
    if (!alertOpen) return;
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setAlertOpen(false);
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [alertOpen]);

  const startAlert = () => {
    setDraft(quote ? (quote.price * 1.02).toFixed(2) : '');
    setAlertOpen(true);
  };
  const saveAlert = async () => {
    if (!draftValid) return notify('Enter a valid alert price.', true);
    setSaving(true);
    try {
      await createAlert({ symbol, price: draftPrice, direction });
      notify(`Alert set: ${symbol} ${direction} ${sim(draftPrice)}.`);
      setAlertOpen(false);
    } catch (e) {
      notify(e instanceof Error ? e.message : 'Could not save alert.', true);
    } finally {
      setSaving(false);
    }
  };
  const removeAlert = (id: string) => void deleteAlert(id).catch(() => notify('Could not delete alert.', true));

  return (
    <section className={cn('min-w-0 rounded-xl border border-line bg-surface shadow-card', className)} aria-label={`${symbol} price chart`}>
      <div className="flex flex-wrap items-start justify-between gap-3 px-4 pt-4 sm:px-5 sm:pt-5">
        <div className="min-w-0">
          <div className="flex items-baseline gap-2">
            <TickerLogo symbol={symbol} size={26} className="self-center" />
            <h3 className="text-base font-bold text-ink">{symbol}</h3>
            <span className="truncate text-xs text-ink-dim">{quote?.name}</span>
          </div>
          {quote && (
            <div className="mt-1 flex items-baseline gap-2">
              <span className="text-2xl font-bold tracking-tight tabular-nums text-ink">{sim(quote.price)}</span>
              <span className={cn('text-xs font-semibold tabular-nums', chg >= 0 ? 'text-emerald-600' : 'text-rose-600')}>{pct(chg)} today</span>
            </div>
          )}
        </div>
        {env.tradingViewWidget && (
          <div className="flex rounded-lg border border-line-strong p-0.5" role="tablist" aria-label="Chart data source">
            {([['sim', 'Simulated'], ['market', 'Real market']] as const).map(([v, label]) => (
              <button key={v} role="tab" aria-selected={source === v} onClick={() => setSource(v)} className={chip(source === v)}>
                {label}
              </button>
            ))}
          </div>
        )}
      </div>

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 px-4 sm:px-5">
        <div className="flex shrink-0 gap-1" role="tablist" aria-label="Timeframe">
          {INTERVALS.map((i) => (
            <button key={i} role="tab" aria-selected={interval === i} onClick={() => setTimeframe(i)} className={chip(interval === i)}>
              {INTERVAL_LABEL[i]}
            </button>
          ))}
        </div>
        <div className="flex min-w-0 items-center gap-2">
          {!market && (
            <button
              type="button"
              onClick={() => (alertOpen ? setAlertOpen(false) : startAlert())}
              aria-expanded={alertOpen}
              aria-label={`Add price alert for ${symbol}`}
              className={cn(
                'inline-flex min-h-[34px] shrink-0 items-center gap-1.5 rounded-lg border px-2.5 text-xs font-semibold transition',
                alertOpen ? 'border-amber-200 bg-amber-50 text-amber-700' : 'border-line-strong text-ink-muted hover:bg-gray-50 hover:text-ink',
              )}
            >
              <IconBell size={14} /> <span className="hidden sm:inline">Add alert</span><span className="sm:hidden">Alert</span>
            </button>
          )}
        {showPicker && (
          <label className="flex min-w-0 items-center gap-2 text-xs text-ink-dim">
            <span className="hidden sm:inline">Symbol</span>
            <select
              value={symbol}
              onChange={(e) => select(e.target.value)}
              aria-label="Chart symbol"
              className="min-h-[34px] w-full min-w-0 max-w-[200px] rounded-lg border border-line-strong bg-surface px-2.5 text-sm font-semibold text-ink outline-none focus:border-blue-600 focus:ring-2 focus:ring-blue-100"
            >
              {Object.values(quotes)
                .sort((a, b) => a.symbol.localeCompare(b.symbol))
                .map((q) => (
                  <option key={q.symbol} value={q.symbol}>
                    {q.symbol} · {q.name}
                  </option>
                ))}
            </select>
          </label>
        )}
        </div>
      </div>

      {alertOpen && !market && (
        <form
          className="mx-4 mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 text-sm text-ink sm:mx-5"
          onSubmit={(e) => {
            e.preventDefault();
            void saveAlert();
          }}
        >
          <label htmlFor="chart-alert-price" className="font-medium">
            Alert when {symbol} goes <b>{direction}</b>
          </label>
          <span className="flex items-center gap-1.5">
            <span className="text-xs text-ink-muted">SIM</span>
            <input
              id="chart-alert-price"
              type="number"
              inputMode="decimal"
              step="0.01"
              min="0.01"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              className="w-28 rounded-md border border-line-strong bg-surface px-2 py-1.5 text-base tabular-nums text-ink outline-none focus:border-blue-600 focus:ring-2 focus:ring-blue-100 sm:text-sm"
            />
          </span>
          <button type="submit" disabled={saving || !draftValid} className="rounded-md bg-brand px-3 py-1.5 text-xs font-semibold text-brand-fg hover:bg-brand-hover disabled:opacity-50">
            {saving ? 'Saving…' : 'Save alert'}
          </button>
          <button type="button" onClick={() => setAlertOpen(false)} className="rounded-md px-2 py-1.5 text-xs font-semibold text-ink-muted hover:text-ink">
            Cancel
          </button>
          <span className="w-full text-xs text-ink-muted sm:ml-auto sm:w-auto">Tip: click the chart to pick a price.</span>
        </form>
      )}

      <div className="mt-3 h-[300px] px-2 sm:h-[420px] sm:px-3">
        {market ? (
          <TradingViewChart symbol={symbol} interval={interval} />
        ) : candles.error ? (
          <div className="grid h-full place-items-center text-sm text-rose-600">
            <div className="text-center">
              Could not load price history.
              <button onClick={candles.reload} className="mt-2 block w-full text-xs font-semibold text-blue-700 underline">
                Try again
              </button>
            </div>
          </div>
        ) : candles.data ? (
          <CandleChart
            candles={candles.data}
            interval={interval}
            livePrice={candles.loading ? undefined : quote?.price}
            alerts={alerts}
            picking={alertOpen}
            onPickPrice={(p) => setDraft(p.toFixed(2))}
          />
        ) : (
          <ChartSkeleton />
        )}
      </div>

      {!market && alerts.length > 0 && (
        <ul className="flex flex-wrap gap-1.5 px-4 pt-3 sm:px-5" aria-label={`${symbol} price alerts`}>
          {alerts.map((a) => (
            <li
              key={a.id}
              className={cn(
                'inline-flex items-center gap-1.5 rounded-md border py-1 pl-2.5 pr-1 text-xs font-medium tabular-nums',
                a.triggered ? 'border-line-strong text-ink-dim' : 'border-amber-200 bg-amber-50 text-amber-700',
              )}
            >
              <IconBell size={12} />
              {a.direction === 'below' ? 'Below' : 'Above'} {a.price !== undefined ? sim(a.price) : ''}
              <span className="text-sm opacity-80">· {a.triggered ? 'hit' : 'watching'}</span>
              <button
                type="button"
                onClick={() => removeAlert(a.id)}
                aria-label={`Delete alert ${a.direction ?? ''} ${a.price ?? ''}`}
                className="grid h-6 w-6 place-items-center rounded-md hover:bg-black/10"
              >
                <IconClose size={12} />
              </button>
            </li>
          ))}
        </ul>
      )}

      {market ? (
        <Note className="px-4 pb-4 sm:px-5">Real market data in USD from TradingView, independent of SIM prices.</Note>
      ) : (
        <div className="pb-4" />
      )}
    </section>
  );
}
