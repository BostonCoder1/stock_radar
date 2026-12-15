/**
 * Local simulation adapter (NEXT_PUBLIC_USE_MOCK_DATA=true).
 *
 * - Random-walk price ticks for every symbol
 * - A virtual SIM cash ledger enforcing the solvency check
 * - Resting limit orders and price alerts checked on every tick
 *
 * The account (cash, positions, orders, alerts and latest prices) is saved to localStorage,
 * so it survives reloads; see mockPersistence.ts.
 */
import { FEE_RATE, STARTING_BALANCES, STARTING_CASH } from '@/config/env';
import { buyCost, isSolvent, rsi, sellProceeds, weightedAvgCost } from '@/lib/finance';
import { bucketStart, INTERVAL_SECONDS, mergeTick } from '@/lib/candles';
import type {
  Alert,
  AlertRequest,
  Candle,
  CandleInterval,
  BacktestRequest,
  BacktestResult,
  Order,
  OrderRequest,
  OrderResult,
  PortfolioSnapshot,
  Position,
  Quote,
  StockResearch,
  TradingEvent,
  TrendingPick,
  Unsubscribe,
} from '@/types/trading';
import type { TradingAdapter } from './adapter';
import { loadState, MOCK_STORAGE_KEY, parseSavedState, saveState, type SavedMockState } from './mockPersistence';
import { BACKTEST_RETURNS, INITIAL_ALERTS, INITIAL_POSITIONS, INVESTOR_ACTIVITY, STOCK_FIXTURES } from './mockData';

const TICK_MS = 1500;
const HISTORY_LEN = 60;
/** Candlestick history length and per-bar volatility by interval (mock only). */
const CANDLE_BARS = 180;
const CANDLE_VOL: Record<CandleInterval, number> = { '5m': 0.0025, '1h': 0.006, '1D': 0.016, '1W': 0.035 };
/** How much order history is written to localStorage (keeps the saved value small). */
const SAVED_ORDERS = 200;
const SAVE_DEBOUNCE_MS = 400;
const SAVE_EVERY_N_TICKS = 4;

/** Local calendar day, YYYY-MM-DD. The simulated "previous close" rolls over when it changes. */
const localDay = (d = new Date()) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

const delay = (ms = 120) => new Promise<void>((r) => setTimeout(r, ms));
const now = () => new Date().toISOString();
let seq = 0;
const nextId = (p: string) => `${p}-${Date.now().toString(36)}-${(++seq).toString(36)}`;

/** Box–Muller standard normal. */
function gauss(): number {
  let u = 0;
  let v = 0;
  while (u === 0) u = Math.random();
  while (v === 0) v = Math.random();
  return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v);
}

interface SymbolState {
  name: string;
  price: number;
  prevClose: number;
  vol: number;
  history: number[];
}

class MockTradingAdapter implements TradingAdapter {
  readonly kind = 'mock' as const;

  private market = new Map<string, SymbolState>();
  private cash = STARTING_CASH;
  private positions = new Map<string, Position>();
  private orders: Order[] = [];
  private idempotency = new Map<string, OrderResult>();
  private alerts: Alert[] = INITIAL_ALERTS.map((a) => ({ ...a }));

  private quoteListeners = new Set<(q: Quote[]) => void>();
  private eventListeners = new Set<(e: TradingEvent) => void>();
  private timer: ReturnType<typeof setInterval> | null = null;
  private tickCount = 0;
  /** Generated candle series, keyed `${symbol}:${interval}`; kept live by tick(). */
  private candles = new Map<string, Candle[]>();
  private saveTimer: ReturnType<typeof setTimeout> | null = null;
  /** Trading day the current prevClose values belong to. */
  private day = localDay();

  constructor() {
    for (const [symbol, f] of Object.entries(STOCK_FIXTURES)) {
      const vol = 0.0012 + (f.riskScore / 100) * 0.0035;
      // Seed a short synthetic history so indicators work from the first tick.
      const history: number[] = [];
      let p = f.price * (1 + gauss() * 0.01);
      for (let i = 0; i < 30; i++) {
        p = p * (1 + gauss() * vol);
        history.push(p);
      }
      history.push(f.price);
      this.market.set(symbol, { name: f.name, price: f.price, prevClose: f.price * (1 - gauss() * 0.008), vol, history });
    }
    const saved = loadState();
    if (saved) {
      this.restore(saved);
    } else {
      for (const p of INITIAL_POSITIONS) this.positions.set(p.symbol, { ...p });
    }
    if (typeof window !== 'undefined') {
      window.addEventListener('pagehide', () => this.saveNow());
      window.addEventListener('storage', (e) => {
        if (e.key === MOCK_STORAGE_KEY) this.onExternalChange(e.newValue);
      });
    }
  }

  // ── persistence (localStorage) ──────────────────────────
  private restore(saved: SavedMockState) {
    this.cash = saved.cash;
    this.positions = new Map(saved.positions.map((p) => [p.symbol, { ...p }]));
    this.orders = saved.orders.map((o) => ({ ...o }));
    this.alerts = saved.alerts.map((a) => ({ ...a }));
    // A save from an earlier day (or an old save without a day) starts a new day: the last saved
    // price becomes the previous close, so "today" changes never accumulate across days.
    const today = localDay();
    const sameDay = saved.day === today;
    for (const [sym, m] of Object.entries(saved.market)) {
      const s = this.market.get(sym);
      if (!s) continue;
      s.price = m.price;
      s.prevClose = sameDay ? m.prevClose : m.price;
      if (m.history.length >= 15) s.history = m.history.slice(-HISTORY_LEN);
      else s.history.push(m.price);
    }
    this.day = today;
    this.candles.clear(); // regenerate so charts end at the restored prices
  }

  /** Cash, positions, orders and alerts: what another tab must not overwrite. */
  private ledgerSignature(s: Pick<SavedMockState, 'cash' | 'positions' | 'orders' | 'alerts'>): string {
    return JSON.stringify([s.cash, s.positions, s.orders, s.alerts]);
  }

  private currentState(): Omit<SavedMockState, 'v' | 'savedAt'> {
    const market: SavedMockState['market'] = {};
    this.market.forEach((s, sym) => (market[sym] = { price: s.price, prevClose: s.prevClose, history: s.history.slice(-HISTORY_LEN) }));
    return {
      day: this.day,
      cash: this.cash,
      positions: [...this.positions.values()].filter((p) => p.shares > 0),
      orders: this.orders.slice(0, SAVED_ORDERS),
      alerts: this.alerts,
      market,
    };
  }

  private saveNow() {
    if (this.saveTimer) {
      clearTimeout(this.saveTimer);
      this.saveTimer = null;
    }
    if (typeof window !== 'undefined') saveState(this.currentState());
  }

  private scheduleSave() {
    if (typeof window === 'undefined' || this.saveTimer) return;
    this.saveTimer = setTimeout(() => this.saveNow(), SAVE_DEBOUNCE_MS);
  }

  /** Another tab saved: adopt its account if it differs, so tabs never overwrite each other's trades. */
  private onExternalChange(raw: string | null) {
    const saved = parseSavedState(raw);
    if (!saved) return;
    const mine = this.currentState();
    if (this.ledgerSignature(saved) === this.ledgerSignature(mine)) return;
    if (this.saveTimer) {
      clearTimeout(this.saveTimer);
      this.saveTimer = null;
    }
    this.restore(saved);
    this.idempotency.clear();
    this.emitOnly({ type: 'reset' });
  }

  // ── helpers ─────────────────────────────────────────────
  private snapshot(): PortfolioSnapshot {
    return {
      cash: this.cash,
      positions: [...this.positions.values()].filter((p) => p.shares > 0).map((p) => ({ ...p })),
      asOf: now(),
    };
  }

  private quotes(): Quote[] {
    const asOf = now();
    return [...this.market.entries()].map(([symbol, s]) => ({
      symbol,
      name: s.name,
      price: s.price,
      prevClose: s.prevClose,
      asOf,
    }));
  }

  private emitOnly(e: TradingEvent) {
    this.eventListeners.forEach((l) => l(e));
  }

  /** Every state change goes through here, so it also schedules a save. */
  private emit(e: TradingEvent) {
    this.emitOnly(e);
    this.scheduleSave();
  }

  private ensureTicking() {
    const needed = this.quoteListeners.size + this.eventListeners.size > 0;
    if (needed && !this.timer) this.timer = setInterval(() => this.tick(), TICK_MS);
    if (!needed && this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
  }

  // ── market simulation ───────────────────────────────────
  /** At midnight (local) the current prices become the new previous close. */
  private rollDayIfNeeded() {
    const today = localDay();
    if (today === this.day) return;
    this.day = today;
    this.market.forEach((s) => (s.prevClose = s.price));
    this.scheduleSave();
  }

  private tick() {
    this.tickCount++;
    this.rollDayIfNeeded();
    this.market.forEach((s, sym) => {
      const drift = 0.00004;
      s.price = Math.max(1, s.price * (1 + drift + gauss() * s.vol));
      s.history.push(s.price);
      if (s.history.length > HISTORY_LEN) s.history.shift();
      this.updateCandles(sym, s.price);
    });
    const q = this.quotes();
    this.quoteListeners.forEach((l) => l(q));

    // Alerts only fire in the tab the user is looking at, so the toast shows where the user can see it.
    const visible = typeof document === 'undefined' || document.visibilityState === 'visible';
    this.fillOpenLimitOrders();
    if (visible) this.evaluateAlerts();
    if (this.tickCount % SAVE_EVERY_N_TICKS === 0) this.scheduleSave();
  }

  private fillOpenLimitOrders() {
    for (const o of this.orders) {
      if (o.status !== 'OPEN') continue;
      const s = this.market.get(o.symbol);
      if (!s) continue;
      const marketable = o.side === 'BUY' ? s.price <= o.price : s.price >= o.price;
      if (!marketable) continue;
      const result = this.applyFill(o.symbol, o.side, o.qty, s.price);
      if (result.ok) {
        o.status = 'FILLED';
        o.fee = result.fee;
        o.price = s.price;
      } else {
        o.status = 'REJECTED';
        o.reason = result.error;
      }
      this.emit({ type: 'order', order: { ...o }, portfolio: this.snapshot() });
    }
  }

  private evaluateAlerts() {
    for (const a of this.alerts) {
      if (a.triggered || a.price === undefined || !a.direction) continue;
      const s = this.market.get(a.symbol);
      if (!s) continue;
      const crossed = a.direction === 'above' ? s.price >= a.price : s.price <= a.price;
      if (!crossed) continue;
      a.triggered = true;
      a.date = new Date().toLocaleString('en-US');
      a.reason = `Price ${s.price.toFixed(2)} crossed ${a.direction} ${a.price.toFixed(2)} (mock engine).`;
      this.emit({ type: 'alert', alert: { ...a } });
    }
  }

  // ── ledger ──────────────────────────────────────────────
  private applyFill(
    symbol: string,
    side: 'BUY' | 'SELL',
    qty: number,
    price: number,
  ): { ok: true; fee: number } | { ok: false; error: string } {
    const pos = this.positions.get(symbol) ?? { symbol, shares: 0, avgCost: 0 };
    const fee = qty * price * FEE_RATE;
    if (side === 'BUY') {
      if (!isSolvent(this.cash, qty, price, FEE_RATE)) return { ok: false, error: 'Insufficient SIM cash (solvency check).' };
      pos.avgCost = weightedAvgCost(pos.shares, pos.avgCost, qty, price);
      pos.shares += qty;
      this.cash -= buyCost(qty, price, FEE_RATE);
      this.positions.set(symbol, pos);
    } else {
      if (qty > pos.shares) return { ok: false, error: `Insufficient shares: holding ${pos.shares}.` };
      pos.shares -= qty;
      this.cash += sellProceeds(qty, price, FEE_RATE);
      if (pos.shares === 0) this.positions.delete(symbol);
      else this.positions.set(symbol, pos);
    }
    return { ok: true, fee };
  }

  private execute(req: OrderRequest): OrderResult {
    const cached = this.idempotency.get(req.idempotencyKey);
    if (cached) return cached;

    const s = this.market.get(req.symbol);
    let result: OrderResult;
    if (!s) result = { ok: false, error: `Unknown symbol ${req.symbol}.` };
    else if (!Number.isInteger(req.qty) || req.qty < 1) result = { ok: false, error: 'Quantity must be a whole number ≥ 1.' };
    else if (req.type === 'LIMIT' && !(req.limitPrice && req.limitPrice > 0)) result = { ok: false, error: 'Limit price required.' };
    else {
      const marketable =
        req.type === 'MARKET' ||
        (req.side === 'BUY' ? s.price <= (req.limitPrice ?? 0) : s.price >= (req.limitPrice ?? Infinity));
      const order: Order = {
        id: `SIM-${String(this.orders.length + 1).padStart(4, '0')}`,
        symbol: req.symbol,
        side: req.side,
        type: req.type,
        qty: req.qty,
        price: marketable ? s.price : (req.limitPrice ?? s.price),
        fee: 0,
        status: 'OPEN',
        createdAt: now(),
      };

      if (marketable) {
        const fill = this.applyFill(req.symbol, req.side, req.qty, s.price);
        if (fill.ok) {
          order.status = 'FILLED';
          order.fee = fill.fee;
          result = { ok: true, order, portfolio: this.snapshot() };
        } else {
          result = { ok: false, error: fill.error };
        }
      } else {
        // Resting limit order: validate it could be honoured at the limit price.
        const held = this.positions.get(req.symbol)?.shares ?? 0;
        if (req.side === 'BUY' && !isSolvent(this.cash, req.qty, order.price, FEE_RATE))
          result = { ok: false, error: 'Insufficient SIM cash for this limit order.' };
        else if (req.side === 'SELL' && req.qty > held) result = { ok: false, error: `Insufficient shares: holding ${held}.` };
        else result = { ok: true, order, portfolio: this.snapshot() };
      }
      if (result.ok) {
        this.orders.unshift(order);
        this.emit({ type: 'order', order: { ...order }, portfolio: this.snapshot() });
      }
    }
    this.idempotency.set(req.idempotencyKey, result);
    return result;
  }

  // ── candles ─────────────────────────────────────────────
  /** Synthetic OHLCV history that ends exactly at the current simulated price. */
  private generateCandles(symbol: string, interval: CandleInterval): Candle[] {
    const s = this.market.get(symbol);
    if (!s) return [];
    const bars = CANDLE_BARS;
    const barVol = CANDLE_VOL[interval] * (s.vol / 0.003);
    const size = INTERVAL_SECONDS[interval];
    const lastStart = bucketStart(Date.now() / 1000, interval);
    const out: Candle[] = [];
    let close = s.price;
    for (let i = 0; i < bars; i++) {
      const open = close / (1 + gauss() * barVol + 0.0004);
      const wick = () => Math.abs(gauss()) * barVol * 0.45;
      out.push({
        time: lastStart - i * size,
        open,
        high: Math.max(open, close) * (1 + wick()),
        low: Math.min(open, close) * (1 - wick()),
        close,
        volume: Math.round((0.6 + Math.random()) * 1_000_000 * (size / 86_400) ** 0.5),
      });
      close = open;
    }
    return out.reverse();
  }

  private updateCandles(symbol: string, price: number) {
    const nowSec = Date.now() / 1000;
    this.candles.forEach((series, key) => {
      const [sym, interval] = key.split(':') as [string, CandleInterval];
      if (sym !== symbol) return;
      const bar = mergeTick(series[series.length - 1], price, nowSec, interval);
      if (series.length && series[series.length - 1]!.time === bar.time) series[series.length - 1] = bar;
      else {
        series.push(bar);
        if (series.length > CANDLE_BARS) series.shift();
      }
    });
  }

  // ── TradingAdapter: market ──────────────────────────────
  async getQuotes(): Promise<Quote[]> {
    await delay(60);
    return this.quotes();
  }
  subscribeQuotes(onQuotes: (q: Quote[]) => void): Unsubscribe {
    this.quoteListeners.add(onQuotes);
    onQuotes(this.quotes());
    this.ensureTicking();
    return () => {
      this.quoteListeners.delete(onQuotes);
      this.ensureTicking();
    };
  }
  async getCandles(symbol: string, interval: CandleInterval): Promise<Candle[]> {
    await delay(120);
    const key = `${symbol}:${interval}`;
    let series = this.candles.get(key);
    if (!series) {
      series = this.generateCandles(symbol, interval);
      this.candles.set(key, series);
    }
    return series.map((c) => ({ ...c }));
  }
  async getResearch(symbol: string): Promise<StockResearch> {
    await delay(150);
    const f = STOCK_FIXTURES[symbol];
    if (!f) throw new Error(`No research coverage for ${symbol}.`);
    const { price: _price, ...rest } = f;
    return { ...rest, asOf: now() };
  }
  async getInstitutionalActivity() {
    await delay(120);
    return INVESTOR_ACTIVITY.map((r) => ({ ...r }));
  }
  async getTrending(limit = 4): Promise<TrendingPick[]> {
    await delay(100);
    return Object.values(STOCK_FIXTURES)
      .map((f) => {
        const hist = this.market.get(f.symbol)?.history ?? [];
        const r = rsi(hist);
        const score = Math.round(f.fundamentalScore * 0.5 + f.technicalScore * 0.3 + (100 - f.riskScore) * 0.2);
        return { symbol: f.symbol, score, reason: `${f.signal} · F${f.fundamentalScore} T${f.technicalScore} · RSI ${r.toFixed(0)}` };
      })
      .sort((a, b) => b.score - a.score)
      .slice(0, limit);
  }

  // ── TradingAdapter: portfolio ───────────────────────────
  async getPortfolio(): Promise<PortfolioSnapshot> {
    await delay(80);
    return this.snapshot();
  }
  async getOrders(): Promise<Order[]> {
    await delay(80);
    return this.orders.map((o) => ({ ...o }));
  }
  async placeOrder(req: OrderRequest): Promise<OrderResult> {
    await delay(200);
    return this.execute(req);
  }
  async resetPortfolio(startingCash: number = STARTING_CASH): Promise<void> {
    await delay(150);
    if (!(STARTING_BALANCES as readonly number[]).includes(startingCash)) throw new Error('Unsupported starting balance.');
    this.cash = startingCash;
    this.positions.clear();
    this.orders = [];
    this.alerts = [];
    this.idempotency.clear();
    this.emit({ type: 'reset' });
    this.saveNow();
  }

  // ── TradingAdapter: account events ─────────────────────
  subscribeEvents(onEvent: (e: TradingEvent) => void): Unsubscribe {
    this.eventListeners.add(onEvent);
    this.ensureTicking();
    return () => {
      this.eventListeners.delete(onEvent);
      this.ensureTicking();
    };
  }

  // ── TradingAdapter: research tooling ────────────────────
  async runBacktest(req: BacktestRequest): Promise<BacktestResult> {
    await delay(700);
    const r = BACKTEST_RETURNS[req.strategy] ?? 10;
    return { ...req, id: nextId('bt'), returnPct: r, finalEquity: req.capital * (1 + r / 100), synthetic: true };
  }
  async getAlerts(): Promise<Alert[]> {
    return this.alerts.map((a) => ({ ...a }));
  }
  async createAlert(req: AlertRequest): Promise<Alert> {
    await delay(120);
    if (!this.market.has(req.symbol)) throw new Error(`Unknown symbol ${req.symbol}.`);
    if (!(Number.isFinite(req.price) && req.price > 0)) throw new Error('Alert price must be a positive number.');
    const price = Math.round(req.price * 100) / 100;
    const alert: Alert = {
      id: nextId('al'),
      symbol: req.symbol,
      condition: `Price ${req.direction} SIM ${price.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`,
      reason: 'User-configured threshold; evaluated by the mock engine on every tick.',
      date: 'Not triggered',
      triggered: false,
      price,
      direction: req.direction,
    };
    this.alerts.unshift(alert);
    this.scheduleSave();
    return { ...alert };
  }
  async deleteAlert(id: string): Promise<void> {
    await delay(80);
    this.alerts = this.alerts.filter((a) => a.id !== id);
    this.scheduleSave();
  }
}

export const mockAdapter: TradingAdapter = new MockTradingAdapter();
