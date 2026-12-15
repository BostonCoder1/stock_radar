'use client';

import { useMemo } from 'react';
import { create } from 'zustand';
import { portfolioTotals, type PortfolioTotals } from '@/lib/finance';
import { uid } from '@/lib/cn';
import { tradingService } from '@/services/tradingService';
import { useUiStore } from '@/store/useUiStore';
import type {
  Alert,
  AlertRequest,
  Order,
  OrderRequest,
  OrderResult,
  PortfolioSnapshot,
  Position,
  Quote,
  TradingEvent,
  TrendingPick,
} from '@/types/trading';

const MAX_EQUITY_POINTS = 240;

export interface EquityPoint {
  t: number;
  equity: number;
}

interface TradingState {
  ready: boolean;
  error: string | null;
  quotes: Record<string, Quote>;
  prices: Record<string, number>;
  /** Previous tick prices, used for up/down flash animations */
  prevPrices: Record<string, number>;
  cash: number;
  positions: Position[];
  orders: Order[];
  trending: TrendingPick[];
  equityHistory: EquityPoint[];
  alerts: Alert[];

  /** Connect to the active adapter. Returns a cleanup function. */
  connect: () => () => void;
  placeOrder: (req: Omit<OrderRequest, 'idempotencyKey'> & { idempotencyKey?: string }) => Promise<OrderResult>;
  refreshTrending: () => Promise<void>;
  refreshAlerts: () => Promise<void>;
  createAlert: (req: AlertRequest) => Promise<Alert>;
  deleteAlert: (id: string) => Promise<void>;
  /** Start over from the starting cash balance (clears positions, orders and alerts). */
  resetPortfolio: (startingCash?: number) => Promise<void>;
}

function applyPortfolio(p: PortfolioSnapshot) {
  return { cash: p.cash, positions: p.positions };
}

/** Replace by id, or prepend when new. */
function upsertById<T extends { id: string }>(list: T[], item: T): T[] {
  const i = list.findIndex((x) => x.id === item.id);
  if (i === -1) return [item, ...list];
  const next = list.slice();
  next[i] = item;
  return next;
}

function upsertOrder(list: Order[], o: Order): Order[] {
  const i = list.findIndex((x) => x.id === o.id);
  if (i === -1) return [o, ...list];
  const next = list.slice();
  next[i] = o;
  return next;
}

export const useTradingStore = create<TradingState>((set, get) => ({
  ready: false,
  error: null,
  quotes: {},
  prices: {},
  prevPrices: {},
  cash: 0,
  positions: [],
  orders: [],
  trending: [],
  equityHistory: [],
  alerts: [],

  connect: () => {
    let alive = true;

    const loadAll = () =>
      Promise.all([
        tradingService.getPortfolio(),
        tradingService.getOrders(),
        tradingService.getTrending(),
        tradingService.getAlerts(),
      ])
        .then(([portfolio, orders, trending, alerts]) => {
          if (!alive) return;
          set({ ...applyPortfolio(portfolio), orders, trending, alerts, ready: true, error: null });
        })
        .catch((e: unknown) => alive && set({ error: e instanceof Error ? e.message : 'Failed to load portfolio.' }));
    void loadAll();

    const offQuotes = tradingService.subscribeQuotes((list) => {
      const quotes: Record<string, Quote> = {};
      const prices: Record<string, number> = {};
      for (const q of list) {
        quotes[q.symbol] = q;
        prices[q.symbol] = q.price;
      }
      const { cash, positions, equityHistory, prices: prev, ready } = get();
      const next: Partial<TradingState> = { quotes, prices, prevPrices: prev };
      if (ready) {
        const equity = portfolioTotals(cash, positions, prices).equity;
        next.equityHistory = [...equityHistory, { t: Date.now(), equity }].slice(-MAX_EQUITY_POINTS);
      }
      set(next);
    });

    const offEvents = tradingService.subscribeEvents((e: TradingEvent) => {
      switch (e.type) {
        case 'order':
          set((s) => ({ orders: upsertOrder(s.orders, e.order), ...applyPortfolio(e.portfolio) }));
          break;
        case 'alert': {
          const wasTriggered = get().alerts.find((a) => a.id === e.alert.id)?.triggered;
          set((s) => ({ alerts: upsertById(s.alerts, e.alert) }));
          if (e.alert.triggered && !wasTriggered) useUiStore.getState().notify(`Alert: ${e.alert.symbol} ${e.alert.condition.toLowerCase()}.`);
          break;
        }
        case 'alert_removed':
          set((s) => ({ alerts: s.alerts.filter((a) => a.id !== e.id) }));
          break;
        case 'reset':
          // Account replaced as a whole: start a fresh equity curve and refetch everything.
          set({ equityHistory: [] });
          void loadAll();
          break;
      }
    });

    const trendTimer = setInterval(() => void get().refreshTrending(), 15_000);

    return () => {
      alive = false;
      offQuotes();
      offEvents();
      clearInterval(trendTimer);
    };
  },

  placeOrder: async (req) => {
    const res = await tradingService.placeOrder({
      ...req,
      idempotencyKey: req.idempotencyKey ?? uid('ord'),
    });
    if (res.ok) set((s) => ({ orders: upsertOrder(s.orders, res.order), ...applyPortfolio(res.portfolio) }));
    return res;
  },

  refreshAlerts: async () => {
    set({ alerts: await tradingService.getAlerts() });
  },

  createAlert: async (req) => {
    const alert = await tradingService.createAlert(req);
    set((s) => ({ alerts: upsertById(s.alerts, alert) }));
    return alert;
  },

  deleteAlert: async (id) => {
    const prev = get().alerts;
    set({ alerts: prev.filter((a) => a.id !== id) }); // optimistic
    try {
      await tradingService.deleteAlert(id);
    } catch (e) {
      set({ alerts: prev });
      throw e;
    }
  },
  resetPortfolio: async (startingCash) => {
    await tradingService.resetPortfolio(startingCash);
    // Don't rely on the 'reset' event alone (a backend may not push one): refetch now.
    const [portfolio, orders, alerts] = await Promise.all([tradingService.getPortfolio(), tradingService.getOrders(), tradingService.getAlerts()]);
    set({ ...applyPortfolio(portfolio), orders, alerts, equityHistory: [] });
  },

  refreshTrending: async () => {
    try {
      set({ trending: await tradingService.getTrending() });
    } catch {
      /* keep previous list */
    }
  },
}));

/** Derived portfolio numbers (E, ΣΔ, %Δ). Recomputed only when inputs change. */
export function usePortfolioTotals(): PortfolioTotals {
  const cash = useTradingStore((s) => s.cash);
  const positions = useTradingStore((s) => s.positions);
  const prices = useTradingStore((s) => s.prices);
  return useMemo(() => portfolioTotals(cash, positions, prices), [cash, positions, prices]);
}

/** Price alerts for one symbol (rule alerts without a price are excluded). */
export function useSymbolPriceAlerts(symbol: string): Alert[] {
  const alerts = useTradingStore((s) => s.alerts);
  return useMemo(() => alerts.filter((a) => a.symbol === symbol && a.price !== undefined), [alerts, symbol]);
}
