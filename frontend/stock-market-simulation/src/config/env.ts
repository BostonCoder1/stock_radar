/**
 * Central place for environment-driven settings.
 * NEXT_PUBLIC_* vars are inlined at build time by Next.js.
 */
export const env = {
  useMockData: (process.env.NEXT_PUBLIC_USE_MOCK_DATA ?? 'false') !== 'false',
  apiBaseUrl: process.env.NEXT_PUBLIC_API_BASE_URL ?? '/api/stock-radar/v1',
  wsBaseUrl: process.env.NEXT_PUBLIC_WS_BASE_URL ?? 'ws://localhost:8000/v1/ws',
  /** Show the embedded TradingView real-market chart (third-party script from s3.tradingview.com). */
  tradingViewWidget: (process.env.NEXT_PUBLIC_TRADINGVIEW_WIDGET ?? 'true') !== 'false',
} as const;

/** Transaction fee rate tau used in the solvency check. */
export const FEE_RATE: number = (() => {
  const raw = Number(process.env.NEXT_PUBLIC_FEE_RATE);
  return Number.isFinite(raw) && raw >= 0 ? raw : 0.001;
})();

/** Starting virtual cash for new paper accounts. */
export const STARTING_CASH = 50_000;

/** Starting balances a new user can pick on the landing page (default above). */
export const STARTING_BALANCES = [10_000, 50_000, 100_000] as const;

/** Exchange-qualified TradingView symbols for securities in the local project database. */
export const TRADINGVIEW_SYMBOLS: Record<string, string> = {
  AAPL: 'NASDAQ:AAPL',
  AMZN: 'NASDAQ:AMZN',
  CAT: 'NYSE:CAT',
  COST: 'NASDAQ:COST',
  JPM: 'NYSE:JPM',
  MSFT: 'NASDAQ:MSFT',
  NEE: 'NYSE:NEE',
  PG: 'NYSE:PG',
  SPY: 'AMEX:SPY',
  UNH: 'NYSE:UNH',
  XOM: 'NYSE:XOM',
};

export const hostedDemo = process.env.NEXT_PUBLIC_HOSTED_DEMO === 'true';
