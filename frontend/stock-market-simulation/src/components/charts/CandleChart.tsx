'use client';

import {
  CandlestickSeries,
  ColorType,
  createChart,
  CrosshairMode,
  HistogramSeries,
  LineStyle,
  type IPriceLine,
  type MouseEventParams,
  type IChartApi,
  type ISeriesApi,
  type UTCTimestamp,
} from 'lightweight-charts';
import { useEffect, useRef } from 'react';
import { mergeTick } from '@/lib/candles';
import { chartPalette, type ChartPalette } from '@/lib/chartTheme';
import { useResolvedTheme } from '@/store/useThemeStore';
import type { Alert, Candle, CandleInterval } from '@/types/trading';

const toBar = (c: Candle) => ({ time: c.time as UTCTimestamp, open: c.open, high: c.high, low: c.low, close: c.close });
const toVol = (c: Candle, pal: ChartPalette) => ({ time: c.time as UTCTimestamp, value: c.volume, color: c.close >= c.open ? pal.upVolume : pal.downVolume });

function themeOptions(pal: ChartPalette) {
  return {
    layout: { background: { type: ColorType.Solid, color: pal.background }, textColor: pal.text },
    grid: { vertLines: { color: pal.grid }, horzLines: { color: pal.grid } },
    rightPriceScale: { borderColor: pal.border },
    timeScale: { borderColor: pal.border },
  } as const;
}

/**
 * Candlestick + volume chart (TradingView Lightweight Charts) for simulated SIM prices.
 * `candles` is the history from tradingService; `livePrice` ticks are folded into the last bar.
 */
export interface CandleChartProps {
  candles: Candle[];
  interval: CandleInterval;
  livePrice?: number;
  /** Price alerts for this symbol, drawn as horizontal lines. */
  alerts?: Alert[];
  /** When true, clicking the chart reports the clicked price via `onPickPrice`. */
  picking?: boolean;
  onPickPrice?: (price: number) => void;
}

export default function CandleChart({ candles, interval, livePrice, alerts = [], picking = false, onPickPrice }: CandleChartProps) {
  const hostRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const volRef = useRef<ISeriesApi<'Histogram'> | null>(null);
  const lastRef = useRef<Candle | undefined>(undefined);
  const theme = useResolvedTheme();
  const pal = chartPalette(theme);
  const palRef = useRef(pal);
  palRef.current = pal;
  const linesRef = useRef<IPriceLine[]>([]);
  const pickRef = useRef({ picking, onPickPrice });
  pickRef.current = { picking, onPickPrice };

  // Create the chart once.
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const chart = createChart(host, {
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: palRef.current.background },
        textColor: palRef.current.text,
        fontFamily: 'IBM Plex Sans, system-ui, Segoe UI, sans-serif',
        fontSize: 14,
        attributionLogo: true,
      },
      grid: { vertLines: { color: palRef.current.grid }, horzLines: { color: palRef.current.grid } },
      rightPriceScale: { borderColor: palRef.current.border },
      // Keep the candles filling the pane: no panning or zooming out past the
      // first/last bar (otherwise zooming out leaves large empty areas).
      timeScale: {
        borderColor: palRef.current.border,
        timeVisible: true,
        secondsVisible: false,
        fixLeftEdge: true,
        fixRightEdge: true,
        lockVisibleTimeRangeOnResize: true,
        minBarSpacing: 2,
      },
      crosshair: { mode: CrosshairMode.Normal },
      localization: { priceFormatter: (p: number) => p.toFixed(2) },
    });
    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: palRef.current.up,
      downColor: palRef.current.down,
      borderVisible: false,
      wickUpColor: palRef.current.up,
      wickDownColor: palRef.current.down,
      priceFormat: { type: 'price', precision: 2, minMove: 0.01 },
    });
    candleSeries.priceScale().applyOptions({ scaleMargins: { top: 0.08, bottom: 0.24 } });
    const volSeries = chart.addSeries(HistogramSeries, { priceFormat: { type: 'volume' }, priceScaleId: '', lastValueVisible: false, priceLineVisible: false });
    volSeries.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });

    // Click-to-pick a price (used to place alerts).
    const onClick = (param: MouseEventParams) => {
      const { picking: active, onPickPrice: cb } = pickRef.current;
      if (!active || !cb || !param.point) return;
      const price = candleSeries.coordinateToPrice(param.point.y);
      if (price !== null && Number.isFinite(price) && price > 0) cb(Math.round(price * 100) / 100);
    };
    chart.subscribeClick(onClick);

    chartRef.current = chart;
    candleRef.current = candleSeries;
    volRef.current = volSeries;
    return () => {
      chart.unsubscribeClick(onClick);
      linesRef.current = [];
      chart.remove();
      chartRef.current = null;
      candleRef.current = null;
      volRef.current = null;
    };
  }, []);

  // Load history when the symbol / interval data changes.
  useEffect(() => {
    candleRef.current?.setData(candles.map(toBar));
    volRef.current?.setData(candles.map((c) => toVol(c, palRef.current)));
    lastRef.current = candles[candles.length - 1];
    chartRef.current?.timeScale().fitContent();
  }, [candles]);

  // Restyle when the theme changes.
  useEffect(() => {
    chartRef.current?.applyOptions(themeOptions(pal));
    candleRef.current?.applyOptions({ upColor: pal.up, downColor: pal.down, wickUpColor: pal.up, wickDownColor: pal.down });
    volRef.current?.setData(candles.map((c) => toVol(c, pal)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [theme]);

  // Alert lines: redraw whenever the alert list or theme changes.
  useEffect(() => {
    const series = candleRef.current;
    if (!series) return;
    for (const l of linesRef.current) series.removePriceLine(l);
    linesRef.current = alerts
      .filter((a): a is Alert & { price: number } => a.price !== undefined)
      .map((a) =>
        series.createPriceLine({
          price: a.price,
          color: a.triggered ? palRef.current.text : palRef.current.alert,
          lineWidth: 1,
          lineStyle: a.triggered ? LineStyle.Dotted : LineStyle.Dashed,
          axisLabelVisible: true,
          title: a.triggered ? 'Alert hit' : a.direction === 'below' ? 'Alert below' : 'Alert above',
        }),
      );
  }, [alerts, theme]);

  // Fold live ticks into the current bar.
  useEffect(() => {
    if (livePrice === undefined || !candleRef.current || !lastRef.current) return;
    const bar = mergeTick(lastRef.current, livePrice, Date.now() / 1000, interval);
    if (bar.time < lastRef.current.time) return;
    lastRef.current = bar;
    candleRef.current.update(toBar(bar));
  }, [livePrice, interval]);

  return <div ref={hostRef} className={picking ? 'h-full w-full cursor-crosshair' : 'h-full w-full'} />;
}
