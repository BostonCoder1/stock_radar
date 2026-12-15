'use client';

import { useMemo } from 'react';
import { Sparkline } from '@/components/charts/Sparkline';
import { IconClose, IconExpand, IconMinus } from '@/components/ui/icons';
import { cn } from '@/lib/cn';
import { pct, sim, simSigned } from '@/lib/format';
import { usePortfolioTotals, useTradingStore } from '@/store/useTradingStore';
import { useUiStore } from '@/store/useUiStore';

export function HudHeader() {
  const totals = usePortfolioTotals();
  const history = useTradingStore((s) => s.equityHistory);
  const minimized = useUiStore((s) => s.overlayMinimized);
  const toggleMinimized = useUiStore((s) => s.toggleMinimized);
  const close = useUiStore((s) => s.setOverlayOpen);
  const spark = useMemo(() => history.slice(-60).map((p) => p.equity), [history]);
  const up = totals.unrealized >= 0;

  return (
    <div className="relative overflow-hidden bg-navy px-4 pb-4 pt-3.5 text-white">
      <div className="relative mb-2.5 flex items-center justify-between">
        <div className="flex items-center gap-2 text-sm font-semibold uppercase tracking-[1.6px] text-white/80">
          <span className="h-2 w-2 rounded-full bg-emerald-300" aria-hidden />
          Trading HUD · SIM
        </div>
        <div className="flex items-center gap-1">
          <button
            onClick={toggleMinimized}
            className="rounded-md p-1.5 text-white/80 hover:bg-white/15 hover:text-white"
            aria-label={minimized ? 'Expand HUD' : 'Minimize HUD'}
            title={minimized ? 'Expand' : 'Minimize'}
          >
            {minimized ? <IconExpand size={16} /> : <IconMinus size={16} />}
          </button>
          <button
            onClick={() => close(false)}
            className="rounded-md p-1.5 text-white/80 hover:bg-white/15 hover:text-white"
            aria-label="Hide trading overlay"
            title="Hide"
          >
            <IconClose size={16} />
          </button>
        </div>
      </div>

      <div className="relative flex items-end justify-between gap-3">
        <div className="min-w-0">
          <div className="text-sm text-white/75">Total Equity</div>
          <div className="text-2xl font-extrabold leading-tight tracking-tight tabular-nums">{sim(totals.equity)}</div>
        </div>
        {spark.length > 1 && <Sparkline values={spark} width={110} height={34} color="#ffffff" />}
      </div>

      <div className="relative mt-3 grid grid-cols-2 gap-2">
        <div className="rounded-xl bg-white/10 px-2.5 py-2">
          <div className="text-sm font-semibold uppercase tracking-wider text-white/70">Cash</div>
          <div className="text-sm font-bold tabular-nums">{sim(totals.cash)}</div>
        </div>
        <div className="rounded-xl bg-white/10 px-2.5 py-2">
          <div className="text-sm font-semibold uppercase tracking-wider text-white/70">Unrealized P/L</div>
          <div className={cn('text-sm font-bold tabular-nums', up ? 'text-emerald-300' : 'text-rose-300')}>
            {simSigned(totals.unrealized)} <span className="text-xs">({pct(totals.unrealizedPct)})</span>
          </div>
        </div>
      </div>
    </div>
  );
}
