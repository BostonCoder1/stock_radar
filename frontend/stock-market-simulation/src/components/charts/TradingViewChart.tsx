'use client';
import { useEffect, useRef, useState } from 'react';
import { env, TRADINGVIEW_SYMBOLS } from '@/config/env';
import { chartPalette } from '@/lib/chartTheme';
import { useResolvedTheme } from '@/store/useThemeStore';
import type { CandleInterval } from '@/types/trading';
const TV_INTERVAL: Record<CandleInterval, string> = { '5m': '5', '1h': '60', '1D': 'D', '1W': 'W' };
const WIDGET_SRC = 'https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js';

/** External reference only; it never supplies fills, agent evidence or local prices. */
export function TradingViewChart({ symbol, interval = '1D' }: { symbol: string; interval?: CandleInterval }) {
  const ref = useRef<HTMLDivElement>(null); const theme = useResolvedTheme();
  const [state, setState] = useState<'loading' | 'ready' | 'unavailable'>('loading');
  useEffect(() => {
    const host = ref.current; if (!host || !env.tradingViewWidget) return;
    host.replaceChildren(); setState('loading');
    const target = document.createElement('div'); target.className = 'tradingview-widget-container__widget'; target.style.height = '100%'; target.style.width = '100%';
    const script = document.createElement('script'); script.src = WIDGET_SRC; script.type = 'text/javascript'; script.async = true;
    script.onerror = () => setState('unavailable');
    script.textContent = JSON.stringify({ autosize: true, symbol: TRADINGVIEW_SYMBOLS[symbol] ?? symbol, interval: TV_INTERVAL[interval], timezone: 'Etc/UTC', theme, style: '1', locale: 'en', backgroundColor: chartPalette(theme).background, gridColor: chartPalette(theme).grid, allow_symbol_change: false, hide_side_toolbar: true, hide_top_toolbar: false, save_image: false, calendar: false, support_host: 'https://www.tradingview.com' });
    const timer = setTimeout(() => setState('unavailable'), 15000);
    let frame: HTMLIFrameElement | null = null;
    const ready = () => { clearTimeout(timer); setState('ready'); };
    const observer = new MutationObserver(() => {
      const next = host.querySelector('iframe');
      if (next && next !== frame) { frame = next; frame.title = `${symbol} external market-reference chart`; frame.addEventListener('load', ready, { once: true }); }
    });
    observer.observe(host, { childList: true, subtree: true }); host.append(target, script);
    return () => { clearTimeout(timer); observer.disconnect(); frame?.removeEventListener('load', ready); script.onerror = null; host.replaceChildren(); };
  }, [symbol, interval, theme]);
  return <div className="relative h-full w-full min-w-0"><div ref={ref} className="tradingview-widget-container h-full w-full" />
    {(!env.tradingViewWidget || state !== 'ready') && <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-surface p-5 text-center text-sm text-ink-muted" role="status"><p>{!env.tradingViewWidget ? 'External charts are disabled in this frontend configuration.' : state === 'loading' ? 'Loading external market reference…' : 'The external chart could not load. Stored historical data remains available below or on Stock Research.'}</p>{env.tradingViewWidget && state === 'unavailable' && <a className="min-h-11 underline" href={`https://www.tradingview.com/chart/?symbol=${encodeURIComponent(TRADINGVIEW_SYMBOLS[symbol] ?? symbol)}`} target="_blank" rel="noopener noreferrer">Open the external reference in a new tab</a>}</div>}
  </div>;
}
