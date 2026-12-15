'use client';

import Link from 'next/link';
import { useEffect, useMemo, useRef, useState } from 'react';
import { motion, useReducedMotion } from 'motion/react';
import { FEE_RATE, STARTING_CASH } from '@/config/env';
import { buyCost, sellProceeds } from '@/lib/finance';
import { SIMX_PREV_CLOSE, createSimxWalk, simxChangePct, simxHistory, type SimxWalk } from '@/lib/simx';

/** Points across the chart; each new price pushes the oldest out, so the line scrolls left. */
const POINTS = 240;
/** A new price about every 1.5 s. */
const TICK_MS = 1500;
/** Shares in the one-tap demo order. */
const DEMO_QTY = 10;
/** How long the fill note and the balance change stay before resetting. */
const NOTE_MS = 3000;
const GOLD = '#D9B26A';
const TIME_LABELS: Array<[number, string]> = [
  [0.08, '09:00'],
  [0.36, '11:00'],
  [0.64, '13:00'],
  [0.92, '15:00'],
];

const num = (n: number) => n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

/** "▲ up 1.8%" / "▼ down 0.4%": direction as an arrow and a word, never colour alone. */
function Direction({ pct }: { pct: number }) {
  const up = pct >= 0;
  return (
    <span className={up ? 'text-emerald-600' : 'text-rose-600'}>
      <span aria-hidden>{up ? '▲' : '▼'}</span> {up ? 'up' : 'down'} {Math.abs(pct).toFixed(1)}%
    </span>
  );
}

/** Measures an element's content box. */
function useSize<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const [size, setSize] = useState({ w: 0, h: 0 });
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const ro = new ResizeObserver(([e]) => e && setSize({ w: Math.round(e.contentRect.width), h: Math.round(e.contentRect.height) }));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, size] as const;
}

/** A tidy grid step (1, 2, 2.5 or 5 × 10ⁿ) for about `count` lines across `span`. */
function niceStep(span: number, count: number): number {
  const raw = span / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const unit = raw / mag;
  return (unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 2.5 ? 2.5 : unit <= 5 ? 5 : 10) * mag;
}

/** Smooth path through points (Catmull-Rom converted to cubic Béziers), so the line has no steps. */
function smoothPath(pts: Array<[number, number]>): string {
  if (pts.length < 2) return '';
  let d = `M${pts[0]![0].toFixed(1)},${pts[0]![1].toFixed(1)}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[i - 1] ?? pts[i]!;
    const p1 = pts[i]!;
    const p2 = pts[i + 1]!;
    const p3 = pts[i + 2] ?? p2;
    const c1x = p1[0] + (p2[0] - p0[0]) / 6;
    const c1y = p1[1] + (p2[1] - p0[1]) / 6;
    const c2x = p2[0] - (p3[0] - p1[0]) / 6;
    const c2y = p2[1] - (p3[1] - p1[1]) / 6;
    d += ` C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
  }
  return d;
}

/**
 * Live SIMX chart filling its box: faint price grid with labels on the right, a dashed previous-close line,
 * time labels, a flat gold fill, and a pulsing dot at the tip. It draws itself in once on load.
 */
function SimxChart({ series, reduceMotion }: { series: number[]; reduceMotion: boolean }) {
  const [ref, { w, h }] = useSize<HTMLDivElement>();
  const LABEL_W = 64; // price labels column on the right
  const TOP = 30; // room for the "Simulated prices" label
  const BOTTOM = 26; // room for the time labels
  const plotW = Math.max(0, w - LABEL_W);
  const plotH = Math.max(0, h - TOP - BOTTOM);

  const chart = useMemo(() => {
    if (series.length < 2 || plotW <= 0 || plotH <= 0) return null;
    const lo0 = Math.min(...series, SIMX_PREV_CLOSE);
    const hi0 = Math.max(...series, SIMX_PREV_CLOSE);
    const margin = (hi0 - lo0) * 0.08 || 1;
    const lo = lo0 - margin;
    const hi = hi0 + margin;
    const y = (v: number) => TOP + (1 - (v - lo) / (hi - lo)) * plotH;
    const pts = series.map((v, i) => [(i / (series.length - 1)) * plotW, y(v)] as [number, number]);
    const line = smoothPath(pts);
    const step = niceStep(hi - lo, 4);
    const grid: number[] = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) grid.push(v);
    const tip = pts[pts.length - 1]!;
    return { line, area: `${line} L${tip[0].toFixed(1)},${TOP + plotH} L0,${TOP + plotH} Z`, grid, y, tip, prevY: y(SIMX_PREV_CLOSE) };
  }, [series, plotW, plotH]);

  return (
    <div ref={ref} className="relative h-full w-full">
      <div className="absolute left-0 top-0 flex items-center gap-2 text-sm text-ink-muted">
        <span className="h-1.5 w-1.5 rounded-full bg-accent" aria-hidden />
        Simulated prices
      </div>
      {chart && (
        <motion.svg
          aria-hidden
          width={w}
          height={h}
          className="absolute inset-0 overflow-visible"
          initial={reduceMotion ? false : { clipPath: 'inset(0 100% 0 0)' }}
          animate={{ clipPath: 'inset(0 0% 0 0)' }}
          transition={{ duration: 2, ease: [0.4, 0, 0.2, 1] }}
        >
          {chart.grid.map((v) => (
            <g key={v}>
              <line x1={0} x2={plotW} y1={chart.y(v)} y2={chart.y(v)} stroke="rgb(var(--line))" strokeWidth={1} />
              <text x={plotW + 10} y={chart.y(v) + 4} className="fill-ink-dim font-mono text-sm">
                {num(v)}
              </text>
            </g>
          ))}
          <line x1={0} x2={plotW} y1={chart.prevY} y2={chart.prevY} stroke="rgb(var(--ink-dim))" strokeOpacity={0.7} strokeDasharray="4 5" strokeWidth={1} />
          <text x={4} y={chart.prevY - 6} className="fill-ink-dim text-sm">
            Prev close
          </text>
          {TIME_LABELS.map(([at, label]) => (
            <text key={label} x={at * plotW} y={h - 6} textAnchor="middle" className="fill-ink-dim font-mono text-sm">
              {label}
            </text>
          ))}
          <path d={chart.area} fill={GOLD} fillOpacity={0.06} />
          <path d={chart.line} fill="none" stroke={GOLD} strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />
          {!reduceMotion && (
            <motion.circle
              cx={chart.tip[0]}
              cy={chart.tip[1]}
              fill={GOLD}
              initial={{ r: 4, opacity: 0.45 }}
              animate={{ r: [4, 13], opacity: [0.45, 0] }}
              transition={{ duration: 2.4, repeat: Infinity, ease: 'easeOut' }}
            />
          )}
          <circle cx={chart.tip[0]} cy={chart.tip[1]} r={3.5} fill={GOLD} />
        </motion.svg>
      )}
    </div>
  );
}

/**
 * Landing hero. Laptop and up: "Risk nothing." across the top; below it the bottom block (left), the live SIMX chart
 * rising from beside that block towards the upper right (middle) and a fixed price panel with Buy / Sell (right),
 * each in its own column so nothing overlaps. Phones: headline, chart, panel, bottom block.
 */
export function LiveLineHero() {
  const reduceMotion = useReducedMotion() ?? false;

  // Deterministic first screen (same seed every time), then a new price every 1.5 s; the oldest point drops off.
  const walk = useRef<SimxWalk | null>(null);
  const [series, setSeries] = useState<number[]>(() => {
    walk.current = createSimxWalk();
    return simxHistory(walk.current, POINTS);
  });
  useEffect(() => {
    if (reduceMotion) return;
    const id = setInterval(() => {
      const next = walk.current?.next();
      if (next !== undefined) setSeries((prev) => [...prev.slice(1), next]);
    }, TICK_MS);
    return () => clearInterval(id);
  }, [reduceMotion]);

  const price = series[series.length - 1] ?? SIMX_PREV_CLOSE;
  const pct = simxChangePct(price);

  // One-tap demo order: a note for 3 s and a change to the virtual balance, then both reset. Nothing is saved.
  const [fill, setFill] = useState<{ side: 'BUY' | 'SELL'; price: number; balance: number } | null>(null);
  useEffect(() => {
    if (!fill) return;
    const id = setTimeout(() => setFill(null), NOTE_MS);
    return () => clearTimeout(id);
  }, [fill]);
  const trade = (side: 'BUY' | 'SELL') =>
    setFill({ side, price, balance: side === 'BUY' ? STARTING_CASH - buyCost(DEMO_QTY, price, FEE_RATE) : STARTING_CASH + sellProceeds(DEMO_QTY, price, FEE_RATE) });

  const panel = (
    <div className="flex flex-col gap-4">
      <div className="whitespace-nowrap rounded-md border border-line-strong px-4 py-3 text-base tabular-nums text-ink">
        SIMX {num(price)} <Direction pct={pct} />
      </div>
      <div className="grid grid-cols-2 gap-4">
        <button
          type="button"
          onClick={() => trade('BUY')}
          className="min-h-[48px] rounded-md bg-[#8DB39A] text-base font-semibold text-[#14110F] transition-colors hover:bg-[#9DC1AA]"
        >
          Buy
        </button>
        <button
          type="button"
          onClick={() => trade('SELL')}
          className="min-h-[48px] rounded-md bg-[#CC8B79] text-base font-semibold text-[#14110F] transition-colors hover:bg-[#D69B8A]"
        >
          Sell
        </button>
      </div>
      {/* Fill note, announced to screen readers. */}
      <p aria-live="polite" className="min-h-[20px] text-base tabular-nums text-ink-muted">
        {fill && `Order filled · ${DEMO_QTY} shares at ${num(fill.price)} (simulated)`}
      </p>
    </div>
  );

  const bottomBlock = (
    <div className="flex flex-col gap-4">
      <p className="text-[clamp(20px,1.7vw,30px)] font-medium leading-snug text-ink">Practice trading with virtual cash.</p>
      <Link
        href="/overview"
        className="inline-flex min-h-[52px] w-fit items-center justify-center rounded-md bg-brand px-7 text-base font-semibold text-brand-fg no-underline transition-colors hover:bg-brand-hover"
      >
        Get started
      </Link>
      <p className="text-base text-ink-muted">No card. No real money. Every order is simulated.</p>
    </div>
  );

  const balance = (
    <div className="text-sm text-ink-muted">
      Virtual balance
      <span className="ml-2 text-sm tabular-nums text-ink">{num(fill?.balance ?? STARTING_CASH)}</span>
    </div>
  );

  return (
    <section aria-label="Live simulated market">
      {/* Laptop and up: one screen, three columns below the headline. */}
      <div className="hidden h-[calc(100svh-77px)] min-h-[620px] grid-cols-[minmax(0,24fr)_minmax(0,50fr)_minmax(0,26fr)] grid-rows-[auto_minmax(0,1fr)] gap-x-10 px-10 pb-10 pt-8 lg:grid">
        {/* Bottom padding keeps the descender of "g" clear of the chart below. */}
        <h1 className="col-span-2 whitespace-nowrap pb-[0.2em] text-[clamp(56px,11vw,230px)] font-semibold leading-[0.9] tracking-[-0.045em] text-ink">Risk nothing.</h1>
        <div className="justify-self-end">{balance}</div>
        <div className="self-end">{bottomBlock}</div>
        <div className="min-h-0 pt-4">
          <SimxChart series={series} reduceMotion={reduceMotion} />
        </div>
        <div className="pt-4">{panel}</div>
      </div>

      {/* Phones and tablets: headline, chart, panel, bottom block. */}
      <div className="flex flex-col gap-6 px-5 pb-12 pt-6 lg:hidden">
        <div className="self-end">{balance}</div>
        <h1 className="pb-[0.2em] text-[clamp(56px,13vw,120px)] font-semibold leading-[0.9] tracking-[-0.045em] text-ink">Risk nothing.</h1>
        <div className="h-[260px]">
          <SimxChart series={series} reduceMotion={reduceMotion} />
        </div>
        {panel}
        <div className="pt-2">{bottomBlock}</div>
      </div>
    </section>
  );
}
