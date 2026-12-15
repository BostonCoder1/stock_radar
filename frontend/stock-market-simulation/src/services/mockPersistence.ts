/**
 * Browser persistence for the mock engine (NEXT_PUBLIC_USE_MOCK_DATA=true only).
 *
 * The simulated account is saved to localStorage so it survives reloads and closed tabs.
 * It is per browser and per device, the user can clear or edit it, and it is never sent
 * anywhere. In connected mode the backend database is the source of truth instead.
 *
 * Everything read back is validated: a corrupt or foreign value is ignored, never trusted.
 */
import type { Alert, Order, Position } from '@/types/trading';

export const MOCK_STORAGE_KEY = 'stocksim-mock-v1';
const VERSION = 1;

export interface SavedMarketSymbol {
  price: number;
  prevClose: number;
  history: number[];
}

export interface SavedMockState {
  v: typeof VERSION;
  savedAt: string;
  /** Local trading day (YYYY-MM-DD) the saved prevClose values belong to. Missing in older saves. */
  day?: string;
  cash: number;
  positions: Position[];
  orders: Order[];
  alerts: Alert[];
  market: Record<string, SavedMarketSymbol>;
}

// ── guards ──────────────────────────────────────────────────
const isObj = (x: unknown): x is Record<string, unknown> => typeof x === 'object' && x !== null && !Array.isArray(x);
const isNum = (x: unknown): x is number => typeof x === 'number' && Number.isFinite(x);
const isPos = (x: unknown): x is number => isNum(x) && x > 0;
const isStr = (x: unknown): x is string => typeof x === 'string';
const oneOf = <T extends string>(x: unknown, values: readonly T[]): x is T => isStr(x) && (values as readonly string[]).includes(x);

const SIDES = ['BUY', 'SELL'] as const;
const ORDER_TYPES = ['MARKET', 'LIMIT'] as const;
const ORDER_STATUSES = ['FILLED', 'OPEN', 'REJECTED', 'CANCELLED'] as const;
const DIRECTIONS = ['above', 'below'] as const;

const validPosition = (x: unknown): x is Position =>
  isObj(x) && isStr(x.symbol) && Number.isInteger(x.shares) && (x.shares as number) > 0 && isPos(x.avgCost);

const validOrder = (x: unknown): x is Order =>
  isObj(x) &&
  isStr(x.id) &&
  isStr(x.symbol) &&
  oneOf(x.side, SIDES) &&
  oneOf(x.type, ORDER_TYPES) &&
  Number.isInteger(x.qty) &&
  isPos(x.price) &&
  isNum(x.fee) &&
  oneOf(x.status, ORDER_STATUSES) &&
  isStr(x.createdAt);

/** Keeps only the order fields the app uses (older saves also carried agent fields). */
const cleanOrder = (o: Order): Order => ({
  id: o.id,
  symbol: o.symbol,
  side: o.side,
  type: o.type,
  qty: o.qty,
  price: o.price,
  fee: o.fee,
  status: o.status,
  ...(isStr(o.reason) ? { reason: o.reason } : {}),
  createdAt: o.createdAt,
});

const validAlert = (x: unknown): x is Alert =>
  isObj(x) &&
  isStr(x.id) &&
  isStr(x.symbol) &&
  isStr(x.condition) &&
  isStr(x.reason) &&
  isStr(x.date) &&
  typeof x.triggered === 'boolean' &&
  (x.price === undefined || isPos(x.price)) &&
  (x.direction === undefined || oneOf(x.direction, DIRECTIONS));

const validMarket = (x: unknown): x is SavedMarketSymbol =>
  isObj(x) && isPos(x.price) && isPos(x.prevClose) && Array.isArray(x.history) && x.history.every(isPos);

/** Parse and validate a saved value. Returns null when it is missing, corrupt or from another version. */
export function parseSavedState(raw: string | null): SavedMockState | null {
  if (!raw) return null;
  let data: unknown;
  try {
    data = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isObj(data) || data.v !== VERSION || !isNum(data.cash) || data.cash < 0) return null;
  const arr = (v: unknown) => (Array.isArray(v) ? v : []);
  const market: Record<string, SavedMarketSymbol> = {};
  if (isObj(data.market)) {
    for (const [sym, m] of Object.entries(data.market)) if (validMarket(m)) market[sym] = m;
  }
  return {
    v: VERSION,
    savedAt: isStr(data.savedAt) ? data.savedAt : new Date().toISOString(),
    day: isStr(data.day) && /^\d{4}-\d{2}-\d{2}$/.test(data.day) ? data.day : undefined,
    cash: data.cash,
    positions: arr(data.positions).filter(validPosition),
    orders: arr(data.orders).filter(validOrder).map(cleanOrder),
    alerts: arr(data.alerts).filter(validAlert),
    market,
  };
}

// localStorage can be missing (server render) or throw (private mode, blocked storage, quota).
function storage(): Storage | null {
  try {
    return typeof window === 'undefined' ? null : window.localStorage;
  } catch {
    return null;
  }
}

export function loadState(): SavedMockState | null {
  try {
    return parseSavedState(storage()?.getItem(MOCK_STORAGE_KEY) ?? null);
  } catch {
    return null;
  }
}

export function saveState(state: Omit<SavedMockState, 'v' | 'savedAt'>): void {
  try {
    storage()?.setItem(MOCK_STORAGE_KEY, JSON.stringify({ v: VERSION, savedAt: new Date().toISOString(), ...state }));
  } catch {
    /* storage full or blocked: keep running in memory */
  }
}

export function clearState(): void {
  try {
    storage()?.removeItem(MOCK_STORAGE_KEY);
  } catch {
    /* ignore */
  }
}
