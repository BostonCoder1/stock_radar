'use client';

import { Card, Field, Note, Select, StatCard, td, th } from '@/components/ui/primitives';
import { cn } from '@/lib/cn';
import { mean, median } from '@/lib/finance';
import { sim, usd } from '@/lib/format';
import { useTradingStore } from '@/store/useTradingStore';
import { useUiStore } from '@/store/useUiStore';
import type { StockResearch } from '@/types/trading';

export function StockPicker({ showPrice = true }: { showPrice?: boolean }) {
  const symbol = useUiStore((s) => s.selectedSymbol);
  const select = useUiStore((s) => s.selectSymbol);
  const quotes = useTradingStore((s) => s.quotes);
  const q = quotes[symbol];
  return (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <div className="text-2xl font-bold tracking-tight">
          {symbol} <span className="text-xs font-normal text-ink-muted">{q?.name}</span>
        </div>
        {showPrice && <div className="tabular-nums text-ink-muted">{q ? sim(q.price) : '-'}</div>}
      </div>
      <Field label="Choose symbol" htmlFor="pick" className="!mb-0 min-w-[170px]">
        <Select id="pick" value={symbol} onChange={(e) => select(e.target.value)}>
          {Object.keys(quotes).map((k) => (
            <option key={k}>{k}</option>
          ))}
        </Select>
      </Field>
    </div>
  );
}

export function TargetPanel({ research }: { research: StockResearch }) {
  const price = useTradingStore((s) => s.prices[research.symbol]) ?? 0;
  const targets = research.analysts.map((a) => a.target);
  if (targets.length === 0) {
    return <Card>Coverage unavailable for {research.symbol}.</Card>;
  }
  const med = median(targets);
  const up = price > 0 ? (med / price - 1) * 100 : 0;
  return (
    <>
      <div className="grid gap-[15px] md:grid-cols-3">
        <StatCard
          label="Median price target"
          value={usd(med)}
          sub={<span className={up >= 0 ? 'text-emerald-600' : 'text-rose-600'}>{`${up >= 0 ? '+' : ''}${up.toFixed(1)}% vs live quote`}</span>}
        />
        <StatCard label="Mean price target" value={usd(mean(targets))} sub={`${targets.length} firms`} />
        <StatCard
          label="Target range"
          value={`${usd(Math.min(...targets))}–${usd(Math.max(...targets))}`}
          valueClass="!text-2xl"
        />
      </div>
      <Card className="mt-[15px]" title="Firm-level coverage">
        <div className="overflow-x-auto">
          <table className="w-full border-collapse">
            <thead>
              <tr>
                {['Firm', 'Rating', 'Target', 'Upside / downside', 'Report date'].map((h) => (
                  <th key={h} className={th}>
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {research.analysts.map((a) => (
                <tr key={a.firm}>
                  <td className={td}>{a.firm}</td>
                  <td className={td}>{a.rating}</td>
                  <td className={td}>{usd(a.target)}</td>
                  <td className={cn(td, a.target >= price ? 'text-emerald-600' : 'text-rose-600')}>{price > 0 ? ((a.target / price - 1) * 100).toFixed(1) : '-'}%</td>
                  <td className={td}>{a.date}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <Note>Illustrative ratings, not actual research from these firms.</Note>
      </Card>
    </>
  );
}

/** Skeleton placeholder while research data loads. */
export function Loading({ what = 'data' }: { what?: string }) {
  return (
    <Card>
      <div aria-busy="true" aria-label={`Loading ${what}`} className="grid gap-3">
        <div className="h-4 w-1/3 animate-pulse bg-gray-100" />
        <div className="h-3 w-full animate-pulse bg-gray-100" />
        <div className="h-3 w-5/6 animate-pulse bg-gray-100" />
        <div className="h-3 w-2/3 animate-pulse bg-gray-100" />
      </div>
    </Card>
  );
}

export function ErrorCard({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <Card className="border-rose-200 text-rose-600">
      {message}{' '}
      {onRetry && (
        <button className="ml-2 underline" onClick={onRetry}>
          Retry
        </button>
      )}
    </Card>
  );
}
