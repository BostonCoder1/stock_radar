'use client';

import { useEffect } from 'react';
import { IconPlus, IconWallet } from '@/components/ui/icons';
import { BREAKPOINTS, useBodyScrollLock, useMediaQuery } from '@/hooks/useMediaQuery';
import { cn } from '@/lib/cn';
import { sim, simSigned, tone } from '@/lib/format';
import { usePortfolioTotals, useTradingStore } from '@/store/useTradingStore';
import { useUiStore, type OverlayTab } from '@/store/useUiStore';
import { HoldingsTable } from './HoldingsTable';
import { HudHeader } from './HudHeader';
import { Watchlist } from './Watchlist';

const TABS: Array<{ id: OverlayTab; label: string }> = [
  { id: 'portfolio', label: 'Portfolio' },
  { id: 'watchlist', label: 'Watchlist' },
];

/**
 * Collapsible side-drawer that floats over the host app.
 * Self-contained: it only reads from the stores, so it can be mounted on any page.
 */
export function TradingOverlay() {
  const open = useUiStore((s) => s.overlayOpen);
  const minimized = useUiStore((s) => s.overlayMinimized);
  const tab = useUiStore((s) => s.overlayTab);
  const setTab = useUiStore((s) => s.setOverlayTab);
  const setOpen = useUiStore((s) => s.setOverlayOpen);
  const openOrder = useUiStore((s) => s.openOrder);
  const selected = useUiStore((s) => s.selectedSymbol);
  const ready = useTradingStore((s) => s.ready);
  const error = useTradingStore((s) => s.error);
  const totals = usePortfolioTotals();
  // Below xl the HUD floats over the page instead of docking beside it.
  const docked = useMediaQuery(`(min-width: ${BREAKPOINTS.xl}px)`);
  const floating = open && !docked;
  useBodyScrollLock(floating && !minimized);

  useEffect(() => {
    if (!floating) return;
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false);
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [floating, setOpen]);

  if (!open) {
    return (
      <button
        onClick={() => setOpen(true)}
        className="fixed bottom-[max(1rem,env(safe-area-inset-bottom))] right-4 z-50 flex items-center gap-2.5 rounded-md border border-line-strong bg-surface py-1.5 pl-1.5 pr-4 shadow-pop transition hover:border-gray-300 sm:bottom-5 sm:right-5 sm:gap-3 sm:py-2 sm:pl-2 sm:pr-5"
      >
        <span className="grid h-9 w-9 place-items-center rounded-full bg-brand text-brand-fg"><IconWallet size={18} /></span>
        <span className="text-left leading-tight">
          <span className="sr-only">Open trading HUD. </span>
          <span className="block text-sm font-bold tabular-nums text-ink">{sim(totals.equity)}</span>
          <span className={cn('block text-sm tabular-nums', tone(totals.unrealized))}>{simSigned(totals.unrealized)}</span>
        </span>
      </button>
    );
  }

  return (
    <>
    {floating && !minimized && <div className="fixed inset-0 z-[49] bg-black/50" onClick={() => setOpen(false)} aria-hidden />}
    <aside
      className={cn(
        'fixed right-0 top-0 z-50 flex w-full flex-col border-l border-line bg-surface shadow-pop sm:w-[420px] xl:shadow-none',
        minimized ? 'h-auto max-h-[100dvh]' : 'h-[100dvh]',
      )}
      aria-label="Trading overlay"
    >
      <HudHeader />

      {!minimized && (
        <>
          <div className="flex gap-1 border-b border-line px-3 pt-2" role="tablist">
            {TABS.map((t) => (
              <button
                key={t.id}
                role="tab"
                aria-selected={tab === t.id}
                onClick={() => setTab(t.id)}
                className={cn(
                  '-mb-px min-h-[40px] border-b-2 px-3 py-2 text-sm font-semibold transition',
                  tab === t.id ? 'border-brand text-ink' : 'border-transparent text-ink-muted hover:text-ink',
                )}
              >
                {t.label}
              </button>
            ))}
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto">
            {error && <p className="m-4 rounded bg-rose-50 p-3 text-base text-rose-600">{error}</p>}
            {!ready && !error && <p className="p-4 text-base text-ink-muted">Connecting to trading service…</p>}
            {ready && tab === 'portfolio' && <HoldingsTable compact />}
            {ready && tab === 'watchlist' && <Watchlist />}
          </div>

          <div className="border-t border-line p-3 pb-[max(0.75rem,env(safe-area-inset-bottom))]">
            <button
              onClick={() => openOrder({ symbol: selected, side: 'BUY' })}
              className="flex w-full items-center justify-center gap-1.5 rounded-xl bg-brand py-2.5 font-semibold text-brand-fg hover:bg-brand-hover"
            >
              <IconPlus size={16} /> New order
            </button>
          </div>
        </>
      )}
    </aside>
    </>
  );
}
