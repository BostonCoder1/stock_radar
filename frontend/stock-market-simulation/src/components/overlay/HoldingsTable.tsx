'use client';

import { TickerLogo } from '@/components/ui/TickerLogo';
import { buySoft, sellSoft, td, th } from '@/components/ui/primitives';
import { cn } from '@/lib/cn';
import { unrealizedPL, unrealizedPLPct } from '@/lib/finance';
import { pct, sim, simSigned, tone } from '@/lib/format';
import { usePortfolioTotals, useTradingStore } from '@/store/useTradingStore';
import { useUiStore } from '@/store/useUiStore';

/** Live price cell that flashes green/red on every tick. */
export function LivePrice({ symbol, className }: { symbol: string; className?: string }) {
  const price = useTradingStore((s) => s.prices[symbol]);
  const prev = useTradingStore((s) => s.prevPrices[symbol]);
  if (price === undefined) return <span className="text-ink-dim">-</span>;
  const dir = prev === undefined || prev === price ? '' : price > prev ? 'animate-flash-up' : 'animate-flash-down';
  return (
    <span key={price} className={cn('rounded px-1 tabular-nums', dir, className)}>
      {sim(price)}
    </span>
  );
}

export function HoldingsTable({ compact = false }: { compact?: boolean }) {
  const positions = useTradingStore((s) => s.positions);
  const prices = useTradingStore((s) => s.prices);
  const totals = usePortfolioTotals();
  const openOrder = useUiStore((s) => s.openOrder);

  if (positions.length === 0) {
    return <p className="p-4 text-base text-ink-muted">No open positions. Use the Watchlist to place a simulated BUY.</p>;
  }

  return (
    <div className="overflow-x-auto">
      <table className={cn('w-full border-collapse', compact ? 'text-[12.5px]' : 'text-sm')}>
        <thead>
          <tr>
            <th className={th}>Ticker</th>
            <th className={cn(th, 'text-right')}>Shares</th>
            {!compact && <th className={cn(th, 'text-right')}>Avg cost</th>}
            <th className={cn(th, 'text-right')}>Price</th>
            {!compact && <th className={cn(th, 'text-right')}>Value</th>}
            {!compact && <th className={cn(th, 'text-right')}>Weight</th>}
            <th className={cn(th, 'text-right')}>Unrealized P/L</th>
            <th className={th} />
          </tr>
        </thead>
        <tbody>
          {positions.map((p) => {
            const price = prices[p.symbol] ?? p.avgCost;
            const pl = unrealizedPL(p.shares, price, p.avgCost);
            const plPct = unrealizedPLPct(price, p.avgCost);
            const value = p.shares * price;
            return (
              <tr key={p.symbol} className="hover:bg-blue-50/70">
                <td className={cn(td, 'font-bold text-ink')}>
                  <span className="flex items-center gap-2">
                    {!compact && <TickerLogo symbol={p.symbol} size={26} />}
                    {p.symbol}
                  </span>
                </td>
                <td className={cn(td, 'text-right tabular-nums')}>
                  <div>{p.shares}</div>
                  {compact && <div className="text-sm text-ink-dim">@ {sim(p.avgCost)}</div>}
                </td>
                {!compact && <td className={cn(td, 'text-right tabular-nums text-ink-muted')}>{sim(p.avgCost)}</td>}
                <td className={cn(td, 'text-right')}>
                  <LivePrice symbol={p.symbol} />
                </td>
                {!compact && <td className={cn(td, 'text-right tabular-nums')}>{sim(value)}</td>}
                {!compact && (
                  <td className={cn(td, 'text-right tabular-nums text-ink-muted')}>
                    {totals.equity > 0 ? ((value / totals.equity) * 100).toFixed(1) : '0.0'}%
                  </td>
                )}
                <td className={cn(td, 'text-right tabular-nums', tone(pl))}>
                  <div>{simSigned(pl)}</div>
                  <div className="text-sm opacity-80">{pct(plPct)}</div>
                </td>
                <td className={cn(td, 'text-right')}>
                  <div className="flex justify-end gap-1">
                    {!compact && (
                      <button
                        onClick={() => openOrder({ symbol: p.symbol, side: 'BUY' })}
                        className={buySoft}
                      >
                        Buy
                      </button>
                    )}
                    <button
                      onClick={() => openOrder({ symbol: p.symbol, side: 'SELL', qty: p.shares })}
                      className={sellSoft}
                      title={`Quick-sell all ${p.shares} ${p.symbol}`}
                    >
                      Sell
                    </button>
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
