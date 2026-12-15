/**
 * Shared domain contract between the UI and any data adapter.
 * The FastAPI backend should return JSON that matches these shapes exactly.
 */

export type Side = 'BUY' | 'SELL';
export type OrderType = 'MARKET' | 'LIMIT';
export type OrderStatus = 'FILLED' | 'OPEN' | 'REJECTED' | 'CANCELLED';
export type Signal = 'BUY' | 'WATCH' | 'WAIT' | 'SELL';

export interface Quote {
  symbol: string;
  name: string;
  price: number;
  prevClose: number;
  /** ISO timestamp of the observation */
  asOf: string;
}

export interface AnalystRating {
  firm: string;
  rating: string;
  target: number;
  date: string;
}

export interface StockResearch {
  symbol: string;
  name: string;
  fundamentalScore: number;
  technicalScore: number;
  riskScore: number;
  signal: Signal;
  fundamentalEvidence: string[];
  technicalEvidence: string[];
  /** Counter-argument to the rating (the main risk to the thesis). */
  critic: string;
  analysts: AnalystRating[];
  asOf: string;
}

export interface InvestorActivity {
  investor: string;
  change: string;
  period: string;
  filed: string;
  interpretation: string;
}

export interface TrendingPick {
  symbol: string;
  reason: string;
  score: number;
}

export interface Position {
  symbol: string;
  shares: number;
  avgCost: number;
}

export interface PortfolioSnapshot {
  cash: number;
  positions: Position[];
  asOf: string;
}

export interface Order {
  id: string;
  symbol: string;
  side: Side;
  type: OrderType;
  qty: number;
  /** Fill price for FILLED orders, limit price for OPEN orders */
  price: number;
  fee: number;
  status: OrderStatus;
  /** Why an order was rejected, when it was. */
  reason?: string;
  createdAt: string;
}

export interface OrderRequest {
  symbol: string;
  side: Side;
  type: OrderType;
  qty: number;
  limitPrice?: number;
  /** Required so the backend can de-duplicate double submits */
  idempotencyKey: string;
}

export type OrderResult =
  | { ok: true; order: Order; portfolio: PortfolioSnapshot }
  | { ok: false; error: string };

/** Live account events pushed to the browser (mock engine or the backend's WebSocket). */
export type TradingEvent =
  | { type: 'order'; order: Order; portfolio: PortfolioSnapshot }
  /** An alert was created, triggered or otherwise changed. */
  | { type: 'alert'; alert: Alert }
  | { type: 'alert_removed'; id: string }
  /**
   * Account state was replaced as a whole (portfolio reset, or changed from another
   * tab / device). Clients should refetch portfolio, orders and alerts.
   */
  | { type: 'reset' };

export type AlertDirection = 'above' | 'below';

export interface Alert {
  id: string;
  symbol: string;
  condition: string;
  reason: string;
  date: string;
  triggered: boolean;
  /** Price alerts only: threshold in SIM. Rule alerts (scores, risk) omit it. */
  price?: number;
  /** Price alerts only: fire when the price crosses above / below `price`. */
  direction?: AlertDirection;
}

/** Create a price alert. */
export interface AlertRequest {
  symbol: string;
  price: number;
  direction: AlertDirection;
}

export type Strategy = 'Buy and hold' | 'Moving-average crossover' | 'RSI mean reversion' | 'Momentum';

export interface BacktestRequest {
  strategy: Strategy;
  from: string;
  to: string;
  capital: number;
}

export interface BacktestResult extends BacktestRequest {
  id: string;
  finalEquity: number;
  returnPct: number;
  synthetic: boolean;
}

export type Unsubscribe = () => void;

// ── Price history (candlesticks) ─────────────────────────
export type CandleInterval = '5m' | '1h' | '1D' | '1W';

/** OHLCV bar. `time` is the bar's open time in UNIX seconds (UTC). Prices in SIM. */
export interface Candle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}
