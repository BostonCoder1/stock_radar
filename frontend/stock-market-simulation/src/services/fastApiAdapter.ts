/**
 * Python / FastAPI adapter (NEXT_PUBLIC_USE_MOCK_DATA=false).
 *
 * REST: `${NEXT_PUBLIC_API_BASE_URL}` (default http://localhost:8000/v1)
 * WS: `${NEXT_PUBLIC_WS_BASE_URL}/quotes` and `/events`
 *
 * The endpoint list below is a *proposed* contract for the backend engineer
 * (see README). Responses must match the shapes in `src/types/trading.ts`.
 */
import { env } from '@/config/env';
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
import type { TradingAdapter } from './adapter';

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

async function request<T>(path: string, init: RequestInit & { idempotencyKey?: string } = {}): Promise<T> {
  const { idempotencyKey, headers, ...rest } = init;
  const res = await fetch(`${env.apiBaseUrl}${path}`, {
    credentials: 'include',
    ...rest,
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/json',
      ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {}),
      ...headers,
    },
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body: unknown = await res.json();
      if (body && typeof body === 'object' && 'detail' in body) detail = String((body as { detail: unknown }).detail);
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(res.status, detail || `Request failed (${res.status})`);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

const post = <T>(path: string, body?: unknown, idempotencyKey?: string) =>
  request<T>(path, { method: 'POST', body: body === undefined ? undefined : JSON.stringify(body), idempotencyKey });

/**
 * Reconnecting WebSocket subscription. Messages must be JSON.
 * Retries with capped exponential back-off until unsubscribed.
 */
function subscribeWs<T>(path: string, onMessage: (msg: T) => void): Unsubscribe {
  let ws: WebSocket | null = null;
  let closed = false;
  let attempt = 0;
  let retry: ReturnType<typeof setTimeout> | null = null;

  const connect = () => {
    if (closed || typeof window === 'undefined') return;
    ws = new WebSocket(`${env.wsBaseUrl}${path}`);
    ws.onopen = () => {
      attempt = 0;
    };
    ws.onmessage = (ev: MessageEvent<string>) => {
      try {
        onMessage(JSON.parse(ev.data) as T);
      } catch (err) {
        console.error(`[fastApiAdapter] bad WS payload on ${path}`, err);
      }
    };
    ws.onclose = () => {
      if (closed) return;
      const wait = Math.min(15_000, 500 * 2 ** attempt++);
      retry = setTimeout(connect, wait);
    };
    ws.onerror = () => ws?.close();
  };
  connect();

  return () => {
    closed = true;
    if (retry) clearTimeout(retry);
    ws?.close();
  };
}

export const fastApiAdapter: TradingAdapter = {
  kind: 'fastapi',

  // There are no accounts: the app opens straight into the dashboard.

  // Market data
  getQuotes: () => request<Quote[]>('/quotes'),
  subscribeQuotes: (onQuotes) => subscribeWs<Quote[]>('/quotes', onQuotes),
  getResearch: (symbol) => request<StockResearch>(`/stocks/${encodeURIComponent(symbol)}/research`),
  getCandles: (symbol: string, interval: CandleInterval) =>
    request<Candle[]>(`/stocks/${encodeURIComponent(symbol)}/candles?interval=${encodeURIComponent(interval)}`),
  getInstitutionalActivity: () => request<InvestorActivity[]>('/institutional-activity'),
  getTrending: (limit?: number) => request<TrendingPick[]>(limit ? `/stocks/trending?limit=${limit}` : '/stocks/trending'),

  // Paper portfolio
  getPortfolio: () => request<PortfolioSnapshot>('/portfolios/primary'),
  getOrders: () => request<Order[]>('/paper/orders'),
  resetPortfolio: (startingCash?: number) =>
    request<void>('/paper/reset', { method: 'POST', body: JSON.stringify(startingCash ? { startingCash } : {}) }),
  placeOrder: async (req: OrderRequest): Promise<OrderResult> => {
    try {
      return await post<OrderResult>('/paper/orders', req, req.idempotencyKey);
    } catch (e) {
      return { ok: false, error: e instanceof Error ? e.message : 'Order failed.' };
    }
  },

  // Account events (fills, alerts, resets)
  subscribeEvents: (onEvent) => subscribeWs<TradingEvent>('/events', onEvent),

  // Research tooling
  runBacktest: (req: BacktestRequest) => post<BacktestResult>('/backtests', req),
  getAlerts: () => request<Alert[]>('/alerts'),
  createAlert: (req: AlertRequest) => post<Alert>('/alerts', req),
  deleteAlert: (id: string) => request<void>(`/alerts/${encodeURIComponent(id)}`, { method: 'DELETE' }),
};
