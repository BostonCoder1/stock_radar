'use client';

import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type PointerEvent } from 'react';
import { TickerLogo } from '@/components/ui/TickerLogo';
import { useAsync } from '@/hooks/useAsync';
import { cn } from '@/lib/cn';
import { pct, sim, simSigned } from '@/lib/format';
import { tradingService } from '@/services/tradingService';
import { useTradingStore } from '@/store/useTradingStore';
import type { CandleInterval } from '@/types/trading';

const RANGES: Array<{ interval: CandleInterval; label: string }> = [
  { interval: '5m', label: '1D' },
  { interval: '1h', label: '1W' },
  { interval: '1D', label: '6M' },
];

const W = 600;
const H = 200;
const PAD = 8;

const stamp = (sec: number, interval: CandleInterval) =>
  new Date(sec * 1000).toLocaleString('en-US', interval === '1D' ? { month: 'short', day: 'numeric', year: 'numeric' } : { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });

/**
 * Live simulated price line with a scrub crosshair: hover (or use the arrow keys) to read the
 * price at any point; the header shows the hovered value, otherwise the live price.
 */
export function LiveLineChart({ symbol }: { symbol: string }) {
  const [interval, setRange] = useState<CandleInterval>('5m');
  // Refetch history every 15 s so the line never drifts away from the live price (no end-of-line spike).
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const id = setInterval(() => setRefresh((n) => n + 1), 15_000);
    return () => clearInterval(id);
  }, []);
  const candles = useAsync(() => tradingService.getCandles(symbol, interval), [symbol, interval, refresh]);
  const live = useTradingStore((s) => s.prices[symbol]);
  const name = useTradingStore((s) => s.quotes[symbol]?.name);
  const [hover, setHover] = useState<number | null>(null);
  const svgRef = useRef<SVGSVGElement>(null);

  // Closing prices, with the last point following the live tick.
  const points = useMemo(() => {
    const rows = (candles.data ?? []).map((c) => ({ t: c.time, p: c.close }));
    const last = rows[rows.length - 1];
    if (last && live !== undefined) rows[rows.length - 1] = { t: last.t, p: live };
    return rows;
  }, [candles.data, live]);

  const first = points[0]?.p ?? 0;
  const lastPoint = points[points.length - 1];
  const shown = hover !== null ? points[hover] : lastPoint;
  const value = shown?.p ?? 0;
  const change = value - first;
  const up = change >= 0;

  const { path, xs, ys, baseY } = useMemo(() => {
    if (points.length < 2) return { path: '', xs: [] as number[], ys: [] as number[], baseY: H / 2 };
    const ps = points.map((d) => d.p);
    const min = Math.min(...ps);
    const max = Math.max(...ps);
    const span = max - min || 1;
    const x = (i: number) => (i / (points.length - 1)) * W;
    const y = (p: number) => PAD + (1 - (p - min) / span) * (H - PAD * 2);
    const xs = points.map((_, i) => x(i));
    const ys = points.map((d) => y(d.p));
    return { path: xs.map((xv, i) => `${i ? 'L' : 'M'}${xv.toFixed(1)},${ys[i]!.toFixed(1)}`).join(' '), xs, ys, baseY: y(points[0]!.p) };
  }, [points]);

  const indexAt = (clientX: number) => {
    const r = svgRef.current?.getBoundingClientRect();
    if (!r || points.length < 2) return null;
    const ratio = Math.min(1, Math.max(0, (clientX - r.left) / r.width));
    return Math.round(ratio * (points.length - 1));
  };
  const onMove = (e: PointerEvent<SVGSVGElement>) => setHover(indexAt(e.clientX));
  const onKey = (e: KeyboardEvent<SVGSVGElement>) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    e.preventDefault();
    const step = e.shiftKey ? 10 : 1;
    setHover((h) => {
      const cur = h ?? points.length - 1;
      return Math.min(points.length - 1, Math.max(0, cur + (e.key === 'ArrowLeft' ? -step : step)));
    });
  };

  const stroke = up ? 'rgb(var(--emerald-500))' : 'rgb(var(--rose-500))';
  const hx = hover !== null ? xs[hover] : undefined;
  const hy = hover !== null ? ys[hover] : undefined;

  return (
    <div>
      <div className="flex items-center gap-2.5">
        <TickerLogo symbol={symbol} size={30} />
        <span className="text-base font-semibold text-ink">{symbol}</span>
        <span className="truncate text-sm text-ink-dim">{name}</span>
      </div>
      <div className="mt-1 text-3xl font-bold leading-tight tracking-tight tabular-nums text-ink">{points.length ? sim(value) : '-'}</div>
      <div className={cn('text-sm font-medium tabular-nums', up ? 'text-emerald-600' : 'text-rose-600')}>
        {points.length ? (
          <>
            {simSigned(change)} ({pct(first ? (change / first) * 100 : 0)}){' '}
            <span className="font-normal text-ink-dim">{hover !== null && shown ? stamp(shown.t, interval) : RANGES.find((r) => r.interval === interval)?.label}</span>
          </>
        ) : (
          <span className="text-ink-dim">Loading prices</span>
        )}
      </div>

      <div className="relative mt-4 h-[180px]">
        {points.length < 2 ? (
          <div className="h-full animate-pulse rounded-lg bg-gray-50" aria-hidden />
        ) : (
          <svg
            ref={svgRef}
            viewBox={`0 0 ${W} ${H}`}
            preserveAspectRatio="none"
            className="h-full w-full cursor-crosshair touch-none rounded-sm outline-none focus-visible:ring-2 focus-visible:ring-blue-600"
            role="img"
            tabIndex={0}
            aria-label={`${symbol} simulated price chart. Use the left and right arrow keys to read prices.`}
            onPointerMove={onMove}
            onPointerDown={onMove}
            onPointerLeave={() => setHover(null)}
            onBlur={() => setHover(null)}
            onKeyDown={onKey}
          >
            <line x1="0" x2={W} y1={baseY} y2={baseY} stroke="rgb(var(--ink-dim))" strokeOpacity=".5" strokeDasharray="2 5" vectorEffect="non-scaling-stroke" />
            <path d={path} fill="none" stroke={stroke} strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" />
            {hx !== undefined && hy !== undefined && (
              <>
                <line x1={hx} x2={hx} y1="0" y2={H} stroke="rgb(var(--ink-muted))" strokeOpacity=".6" vectorEffect="non-scaling-stroke" />
                <line x1="0" x2={W} y1={hy} y2={hy} stroke="rgb(var(--ink-muted))" strokeOpacity=".25" vectorEffect="non-scaling-stroke" />
              </>
            )}
          </svg>
        )}
        {/* The dot is HTML so it stays round while the SVG stretches. */}
        {hx !== undefined && hy !== undefined && (
          <span
            className="pointer-events-none absolute h-2.5 w-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full ring-4 ring-surface"
            style={{ left: `${(hx / W) * 100}%`, top: `${(hy / H) * 100}%`, background: stroke }}
            aria-hidden
          />
        )}
      </div>

      <div className="mt-3 flex gap-1" role="tablist" aria-label="Chart range">
        {RANGES.map((r) => (
          <button
            key={r.interval}
            role="tab"
            aria-selected={interval === r.interval}
            onClick={() => setRange(r.interval)}
            className={cn(
              'min-h-[32px] rounded-md px-3 text-xs font-semibold transition',
              interval === r.interval ? (up ? 'bg-emerald-50 text-emerald-700' : 'bg-rose-50 text-rose-700') : 'text-ink-muted hover:text-ink',
            )}
          >
            {r.label}
          </button>
        ))}
      </div>
    </div>
  );
}
