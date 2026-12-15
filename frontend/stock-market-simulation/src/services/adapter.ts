import type {
  Alert,
  AlertRequest,
  Candle,
  CandleInterval,
  BacktestRequest,
  BacktestResult,
  InvestorActivity,
  Order,
  OrderRequest,
  OrderResult,
  PortfolioSnapshot,
  Quote,
  StockResearch,
  TradingEvent,
  TrendingPick,
  Unsubscribe,
} from '@/types/trading';

/**
 * The single contract every data source must implement.
 * UI code only ever talks to `tradingService` (which is one of these).
 * To connect a real backend, implement this interface: no component changes needed.
 */
export interface TradingAdapter {
  readonly kind: 'mock' | 'fastapi';

  // ── Market data ─────────────────────────────────────────
  getQuotes(): Promise<Quote[]>;
  /** Push stream of quote updates. Returns an unsubscribe function. */
  subscribeQuotes(onQuotes: (quotes: Quote[]) => void): Unsubscribe;
  getResearch(symbol: string): Promise<StockResearch>;
  /** OHLCV history ending at the current bar (oldest first). */
  getCandles(symbol: string, interval: CandleInterval): Promise<Candle[]>;
  getInstitutionalActivity(): Promise<InvestorActivity[]>;
  /** Stocks ranked by research score (fundamental, technical, risk); top 4 unless `limit` is given. */
  getTrending(limit?: number): Promise<TrendingPick[]>;

  // ── Paper portfolio ─────────────────────────────────────
  getPortfolio(): Promise<PortfolioSnapshot>;
  getOrders(): Promise<Order[]>;
  placeOrder(req: OrderRequest): Promise<OrderResult>;
  /**
   * Start over: cash set to `startingCash` (default STARTING_CASH); positions, orders and alerts cleared.
   * `startingCash` must be one of STARTING_BALANCES.
   */
  resetPortfolio(startingCash?: number): Promise<void>;

  /** Push stream of account events (fills, alerts, resets). Returns an unsubscribe function. */
  subscribeEvents(onEvent: (event: TradingEvent) => void): Unsubscribe;

  // ── Research tooling ────────────────────────────────────
  runBacktest(req: BacktestRequest): Promise<BacktestResult>;
  getAlerts(): Promise<Alert[]>;
  createAlert(req: AlertRequest): Promise<Alert>;
  deleteAlert(id: string): Promise<void>;
}
