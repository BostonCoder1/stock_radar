import type { Candle, CandleInterval } from '@/types/trading';

/** Bar length in seconds for each supported interval. */
export const INTERVAL_SECONDS: Record<CandleInterval, number> = {
  '5m': 5 * 60,
  '1h': 60 * 60,
  '1D': 24 * 60 * 60,
  '1W': 7 * 24 * 60 * 60,
};

/** Open time (UNIX seconds, UTC) of the bar that contains `tsSec`. Weeks start Monday. */
export function bucketStart(tsSec: number, interval: CandleInterval): number {
  if (interval === '1W') {
    const day = 86_400;
    const dayStart = Math.floor(tsSec / day) * day;
    const weekday = (new Date(dayStart * 1000).getUTCDay() + 6) % 7; // Mon = 0
    return dayStart - weekday * day;
  }
  const size = INTERVAL_SECONDS[interval];
  return Math.floor(tsSec / size) * size;
}

/**
 * Fold a live price tick into a candle series' last bar.
 * Returns the bar to upsert: the updated last bar, or a new bar if the tick
 * falls into a later bucket.
 */
export function mergeTick(last: Candle | undefined, price: number, tsSec: number, interval: CandleInterval): Candle {
  const start = bucketStart(tsSec, interval);
  if (!last || start > last.time) {
    const open = last?.close ?? price;
    return { time: start, open, high: Math.max(open, price), low: Math.min(open, price), close: price, volume: 0 };
  }
  return { ...last, high: Math.max(last.high, price), low: Math.min(last.low, price), close: price };
}
