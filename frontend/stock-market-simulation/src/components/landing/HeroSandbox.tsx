'use client';

import { useRouter } from 'next/navigation';
import { useEffect, useState, type ReactNode } from 'react';
import { FEE_RATE } from '@/config/env';
import { cn } from '@/lib/cn';
import { buyCost, sellProceeds } from '@/lib/finance';
import { sim } from '@/lib/format';
import { useTradingStore } from '@/store/useTradingStore';
import { useUiStore } from '@/store/useUiStore';
import { LiveLineChart } from './LiveLineChart';
import { LiveLineHero } from './LiveLineHero';

/** Symbol shown in the landing demo. */
const HERO_SYMBOL = 'NVDA';
type Side = 'BUY' | 'SELL';

/* ── Landing wrapper: starts the live simulated market for the public page ── */

export function LandingProvider({ children }: { children: ReactNode }) {
  useEffect(() => useTradingStore.getState().connect(), []);
  return <>{children}</>;
}

/* ── Hero: one live line and a one-tap simulated trade ── */

export function Hero() {
  return <LiveLineHero />;
}

/* ── Try a trade (live chart + quick order) ── */

export function TryTrade() {
  return (
    <div className="w-full border border-line-strong bg-surface p-5 sm:p-7">
      <LiveLineChart symbol={HERO_SYMBOL} />
      <QuickOrder symbol={HERO_SYMBOL} />
    </div>
  );
}

/** Quick order: pick side and size, see the cost, then review it in the paper-trading ticket. */
function QuickOrder({ symbol }: { symbol: string }) {
  const [side, setSide] = useState<Side>('BUY');
  const [qty, setQty] = useState(1);
  const price = useTradingStore((s) => s.prices[symbol]);
  const router = useRouter();
  const selectSymbol = useUiStore((s) => s.selectSymbol);
  const openOrder = useUiStore((s) => s.openOrder);
  const total = price === undefined ? undefined : side === 'BUY' ? buyCost(qty, price, FEE_RATE) : sellProceeds(qty, price, FEE_RATE);

  const review = () => {
    selectSymbol(symbol);
    openOrder({ symbol, side, qty });
    router.push('/paper-trading');
  };

  return (
    <div className="mt-6 border-t border-line pt-6">
      <div className="grid grid-cols-2 border border-line-strong" role="radiogroup" aria-label="Order side">
        {(['BUY', 'SELL'] as const).map((s, i) => (
          <button
            key={s}
            type="button"
            role="radio"
            aria-checked={side === s}
            onClick={() => setSide(s)}
            className={cn(
              'min-h-[42px] text-sm font-semibold transition-colors',
              i > 0 && 'border-l border-line-strong',
              side === s ? (s === 'BUY' ? 'bg-emerald-600 text-canvas' : 'bg-[#FF0000] text-white hover:bg-[#E00000]') : 'text-ink-muted hover:text-ink',
            )}
          >
            {s === 'BUY' ? 'Buy' : 'Sell'}
          </button>
        ))}
      </div>
      <div className="mt-5 flex items-center justify-between gap-3">
        <label htmlFor="quick-qty" className="text-sm text-ink-muted">
          Shares
        </label>
        <div className="flex items-center border border-line-strong">
          <button type="button" aria-label="Fewer shares" onClick={() => setQty((q) => Math.max(1, q - 1))} className="grid h-10 w-10 place-items-center text-lg text-ink-muted hover:text-ink">
            -
          </button>
          <input
            id="quick-qty"
            inputMode="numeric"
            value={qty}
            onChange={(e) => {
              const n = Number(e.target.value.replace(/\D/g, ''));
              setQty(Math.min(10_000, Math.max(1, n || 1)));
            }}
            className="h-10 w-14 border-x border-line-strong bg-transparent text-center text-base font-semibold tabular-nums text-ink outline-none"
          />
          <button type="button" aria-label="More shares" onClick={() => setQty((q) => Math.min(10_000, q + 1))} className="grid h-10 w-10 place-items-center text-lg text-ink-muted hover:text-ink">
            +
          </button>
        </div>
      </div>
      <div className="mt-3 flex items-center justify-between text-sm">
        <span className="text-ink-muted">{side === 'BUY' ? 'Estimated cost, fee included' : 'Estimated credit, fee deducted'}</span>
        <span className="font-semibold tabular-nums text-ink">{total === undefined ? '-' : sim(total)}</span>
      </div>
      <button
        type="button"
        onClick={review}
        className={cn(
          'mt-5 w-full rounded-md border py-3.5 text-base font-semibold transition-colors',
          side === 'BUY'
            ? 'border-transparent bg-emerald-600 text-canvas hover:bg-emerald-700'
            : 'border-transparent bg-[#FF0000] text-white hover:bg-[#E00000]',
        )}
      >
        {`Review ${side === 'BUY' ? 'buy' : 'sell'} ${symbol}`}
      </button>
    </div>
  );
}
