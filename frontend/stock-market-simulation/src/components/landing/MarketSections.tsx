'use client';

import Link from 'next/link';
import { useState } from 'react';
import { motion, type Variants } from 'motion/react';
import { SECTION_EASE } from './FadeUp';
import { LivePrice } from '@/components/overlay/HoldingsTable';
import { TickerLogo } from '@/components/ui/TickerLogo';
import { useAsync } from '@/hooks/useAsync';
import { cn } from '@/lib/cn';
import { pct } from '@/lib/format';
import { tradingService } from '@/services/tradingService';
import { useTradingStore } from '@/store/useTradingStore';
import type { Quote } from '@/types/trading';

/** On phones only the first few rows show until the list is expanded. */
const PHONE_ROWS = 6;

const head = 'border-b border-line-strong py-3 text-sm font-medium uppercase tracking-[0.08em] text-ink-dim';

/** Skeleton rows while prices load. */
function SkeletonRows({ rows, cols = 3 }: { rows: number; cols?: number }) {
  return (
    <div aria-label="Loading" aria-busy="true">
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="flex items-center gap-4 border-b border-line py-4">
          <div className="h-8 w-8 animate-pulse rounded-full bg-gray-100" />
          <div className="h-3.5 w-24 animate-pulse bg-gray-100" />
          <div className="ml-auto flex gap-8">
            {Array.from({ length: cols - 1 }, (_, j) => (
              <div key={j} className="h-3.5 w-16 animate-pulse bg-gray-100" />
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}

function MarketTable({ rows, start, expanded }: { rows: Quote[]; start: number; expanded: boolean }) {
  return (
    <table className="w-full border-collapse">
      <thead>
        <tr>
          <th className={cn(head, 'text-left font-medium')}>Stock</th>
          <th className={cn(head, 'text-right font-medium')}>Price</th>
          <th className={cn(head, 'w-[96px] text-right font-medium')}>Today</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((q, i) => {
          const chg = q.prevClose ? ((q.price - q.prevClose) / q.prevClose) * 100 : 0;
          return (
            <tr key={q.symbol} className={cn('border-b border-line', !expanded && start + i >= PHONE_ROWS && 'hidden sm:table-row')}>
              <td className="py-3.5">
                <Link href={`/register?symbol=${q.symbol}`} className="flex items-center gap-3 no-underline">
                  <TickerLogo symbol={q.symbol} size={32} />
                  <span className="min-w-0">
                    <span className="block text-base font-semibold text-ink">{q.symbol}</span>
                    <span className="block truncate text-sm text-ink-dim">{q.name}</span>
                  </span>
                </Link>
              </td>
              <td className="py-3.5 text-right text-base font-medium tabular-nums text-ink">
                {/* Flashes green / red on every tick. */}
                <LivePrice symbol={q.symbol} />
              </td>
              <td className={cn('py-3.5 text-right text-sm font-medium tabular-nums', chg >= 0 ? 'text-emerald-600' : 'text-rose-600')}>{pct(chg)}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

/** Live simulated prices for every symbol, as two tables side by side on desktop. */
export function MarketsList() {
  const quotes = useTradingStore((s) => s.quotes);
  const list = Object.values(quotes);
  const [expanded, setExpanded] = useState(false);
  if (list.length === 0) return <SkeletonRows rows={8} />;
  const half = Math.ceil(list.length / 2);
  return (
    <>
      <div id="markets-list" className="grid gap-x-16 lg:grid-cols-2">
        <MarketTable rows={list.slice(0, half)} start={0} expanded={expanded} />
        <div className={cn(!expanded && 'hidden sm:block')}>
          <MarketTable rows={list.slice(half)} start={half} expanded={expanded} />
        </div>
      </div>
      {list.length > PHONE_ROWS && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          aria-expanded={expanded}
          aria-controls="markets-list"
          className="mt-5 w-full rounded-md border border-line-strong py-3 text-base font-semibold text-ink transition-colors hover:bg-gray-50 sm:hidden"
        >
          {expanded ? 'Show fewer' : `Show all ${list.length} stocks`}
        </button>
      )}
    </>
  );
}

/** Leaderboard rows cascade in 50 ms apart; each score bar then grows from 0 to its score. */
const ROWS: Variants = { hidden: {}, visible: { transition: { staggerChildren: 0.05 } } };
const ROW: Variants = { hidden: { opacity: 0, y: 24 }, visible: { opacity: 1, y: 0, transition: SECTION_EASE } };
const BAR: Variants = { hidden: { scaleX: 0 }, visible: { scaleX: 1, transition: { ...SECTION_EASE, duration: 0.9, delay: 0.15 } } };

/** Stocks ranked by research score (fundamental, technical and risk). */
export function Leaderboard() {
  const { data, error } = useAsync(() => tradingService.getTrending(8), []);
  if (error) return <p className="text-ink-muted">Leaderboard unavailable.</p>;
  if (!data) return <SkeletonRows rows={8} cols={2} />;
  return (
    <table className="w-full max-w-[1100px] border-collapse">
      <thead>
        <tr>
          <th className={cn(head, 'w-12 text-left font-medium')}>Rank</th>
          <th className={cn(head, 'text-left font-medium')}>Stock</th>
          <th className={cn(head, 'hidden text-left font-medium md:table-cell')}>Signal</th>
          <th className={cn(head, 'text-right font-medium')}>Research score</th>
        </tr>
      </thead>
      <motion.tbody variants={ROWS} initial="hidden" whileInView="visible" viewport={{ once: true, amount: 0.2 }}>
        {data.map((t, i) => (
          <motion.tr key={t.symbol} variants={ROW} className="border-b border-line">
            <td className="py-3.5 font-display text-2xl tabular-nums text-ink-dim">{i + 1}</td>
            <td className="py-3.5">
              <span className="flex items-center gap-3">
                <TickerLogo symbol={t.symbol} size={30} />
                <span className="text-base font-semibold text-ink">{t.symbol}</span>
              </span>
            </td>
            <td className="hidden py-3.5 text-sm text-ink-dim md:table-cell">{t.reason}</td>
            <td className="py-3.5">
              <span className="flex items-center justify-end gap-3">
                <span className="hidden h-1.5 w-32 bg-[#F4EFEA]/10 sm:block" aria-hidden>
                  <motion.span variants={BAR} className="block h-full origin-left bg-[#22C55E]" style={{ width: `${Math.max(0, Math.min(100, t.score))}%` }} />
                </span>
                <span className="w-8 text-right text-base font-semibold tabular-nums text-ink">{t.score}</span>
              </span>
            </td>
          </motion.tr>
        ))}
      </motion.tbody>
    </table>
  );
}
