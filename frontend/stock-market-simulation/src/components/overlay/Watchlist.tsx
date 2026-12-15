'use client';

import { TickerLogo } from '@/components/ui/TickerLogo';
import { IconTrending } from '@/components/ui/icons';
import { buySoft, sellSoft } from '@/components/ui/primitives';
import { cn } from '@/lib/cn';
import { pct } from '@/lib/format';
import { useTradingStore } from '@/store/useTradingStore';
import { useUiStore } from '@/store/useUiStore';
import { LivePrice } from './HoldingsTable';

export function TrendingTopBuys() {
  const trending = useTradingStore((s) => s.trending);
  const openOrder = useUiStore((s) => s.openOrder);
  return (
    <div className="px-4 pb-2 pt-3">
      <div className="mb-2 flex items-center justify-between">
        <span className="flex items-center gap-1.5 text-sm font-semibold uppercase tracking-[1.4px] text-ink-dim"><IconTrending size={14} /> Top picks</span>
        <span className="text-sm text-ink-dim">Research score</span>
      </div>
      <div className="grid grid-cols-2 gap-2">
        {trending.map((t, i) => (
          <button
            key={t.symbol}
            onClick={() => openOrder({ symbol: t.symbol, side: 'BUY' })}
            className="rounded-xl border border-line bg-surface p-2.5 text-left transition hover:border-line-strong hover:bg-gray-50"
          >
            <div className="flex items-center justify-between">
              <b>
                <span className="mr-1 text-ink-dim">#{i + 1}</span>
                {t.symbol}
              </b>
              <span className="rounded-md bg-blue-50 px-2 text-sm font-bold tabular-nums text-blue-700">{t.score}</span>
            </div>
            <div className="mt-1 truncate text-[10.5px] text-ink-muted">{t.reason}</div>
          </button>
        ))}
        {trending.length === 0 && <p className="col-span-2 text-xs text-ink-muted">Loading picks…</p>}
      </div>
    </div>
  );
}

export function Watchlist() {
  const quotes = useTradingStore((s) => s.quotes);
  const positions = useTradingStore((s) => s.positions);
  const openOrder = useUiStore((s) => s.openOrder);
  const list = Object.values(quotes);

  return (
    <div>
      <TrendingTopBuys />
      <div className="px-4 pb-1 pt-2 text-sm font-semibold uppercase tracking-[1.4px] text-ink-dim">Watchlist</div>
      <ul>
        {list.map((q) => {
          const chg = q.prevClose > 0 ? ((q.price - q.prevClose) / q.prevClose) * 100 : 0;
          const held = positions.find((p) => p.symbol === q.symbol)?.shares ?? 0;
          return (
            <li key={q.symbol} className="flex items-center gap-3 border-b border-line px-4 py-2.5 hover:bg-gray-50">
              <TickerLogo symbol={q.symbol} size={28} />
              <div className="min-w-0 flex-1">
                <div className="font-bold">
                  {q.symbol} {held > 0 && <span className="ml-1 text-sm font-semibold text-ink-muted">{held} held</span>}
                </div>
                <div className="truncate text-sm text-ink-muted">{q.name}</div>
              </div>
              <div className="text-right">
                <LivePrice symbol={q.symbol} className="text-sm font-semibold" />
                <div className={cn('text-sm tabular-nums', chg >= 0 ? 'text-emerald-600' : 'text-rose-600')}>{pct(chg)}</div>
              </div>
              <div className="flex gap-1">
                <button
                  onClick={() => openOrder({ symbol: q.symbol, side: 'BUY' })}
                  className={buySoft}
                >
                  Buy
                </button>
                <button
                  disabled={held === 0}
                  onClick={() => openOrder({ symbol: q.symbol, side: 'SELL' })}
                  className={sellSoft}
                >
                  Sell
                </button>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
