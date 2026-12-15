/**
 * Pure portfolio math. Every number shown in the UI and every check in the
 * mock adapter goes through these functions, so the invariants live in one place.
 *
 * Total Equity E = C + Σ (s_i · P_i)
 * Unrealized P/L Δ_i = s_i · (P_i − P̄_i)
 * Unrealized P/L % %Δ_i = ((P_i − P̄_i) / P̄_i) × 100
 * Solvency (BUY) reject if C < k · P_j · (1 + τ)
 * Weighted avg cost P̄_j' = (s_j · P̄_j + k · P_j) / (s_j + k)
 */
import type { Position } from '@/types/trading';

export type PriceMap = Readonly<Record<string, number>>;

export function priceOf(prices: PriceMap, symbol: string, fallback = 0): number {
  const p = prices[symbol];
  return typeof p === 'number' && Number.isFinite(p) ? p : fallback;
}

/** Σ s_i · P_i (falls back to avg cost if a live price is missing) */
export function holdingsValue(positions: readonly Position[], prices: PriceMap): number {
  return positions.reduce((sum, p) => sum + p.shares * priceOf(prices, p.symbol, p.avgCost), 0);
}

/** E = C + Σ s_i · P_i */
export function totalEquity(cash: number, positions: readonly Position[], prices: PriceMap): number {
  return cash + holdingsValue(positions, prices);
}

/** Δ_i = s_i · (P_i − P̄_i) */
export function unrealizedPL(shares: number, price: number, avgCost: number): number {
  return shares * (price - avgCost);
}

/** %Δ_i = ((P_i − P̄_i) / P̄_i) × 100 */
export function unrealizedPLPct(price: number, avgCost: number): number {
  if (avgCost <= 0) return 0;
  return ((price - avgCost) / avgCost) * 100;
}

export interface PortfolioTotals {
  cash: number;
  holdings: number;
  equity: number;
  costBasis: number;
  unrealized: number;
  unrealizedPct: number;
}

export function portfolioTotals(cash: number, positions: readonly Position[], prices: PriceMap): PortfolioTotals {
  const holdings = holdingsValue(positions, prices);
  const costBasis = positions.reduce((s, p) => s + p.shares * p.avgCost, 0);
  const unrealized = positions.reduce(
    (s, p) => s + unrealizedPL(p.shares, priceOf(prices, p.symbol, p.avgCost), p.avgCost),
    0,
  );
  return {
    cash,
    holdings,
    equity: cash + holdings,
    costBasis,
    unrealized,
    unrealizedPct: costBasis > 0 ? (unrealized / costBasis) * 100 : 0,
  };
}

/** Cash required for a BUY: k · P_j · (1 + τ) */
export function buyCost(qty: number, price: number, feeRate: number): number {
  return qty * price * (1 + feeRate);
}

/** Net proceeds for a SELL: k · P_j · (1 − τ) */
export function sellProceeds(qty: number, price: number, feeRate: number): number {
  return qty * price * (1 - feeRate);
}

/** Solvency check: true when C ≥ k · P_j · (1 + τ) */
export function isSolvent(cash: number, qty: number, price: number, feeRate: number): boolean {
  return cash >= buyCost(qty, price, feeRate);
}

/** P̄_j' = (s_j · P̄_j + k · P_j) / (s_j + k) */
export function weightedAvgCost(shares: number, avgCost: number, qty: number, price: number): number {
  const total = shares + qty;
  if (total <= 0) return 0;
  return (shares * avgCost + qty * price) / total;
}

/** Largest whole-share BUY that passes the solvency check. */
export function maxAffordableShares(cash: number, price: number, feeRate: number): number {
  if (price <= 0) return 0;
  return Math.max(0, Math.floor(cash / (price * (1 + feeRate))));
}

export interface TradePreview {
  valid: boolean;
  error?: string;
  notional: number;
  fee: number;
  cashAfter: number;
  sharesAfter: number;
  avgCostAfter: number;
}

/** Live preview used by the Order Execution Modal. */
export function previewTrade(args: {
  side: 'BUY' | 'SELL';
  qty: number;
  price: number;
  cash: number;
  position?: Position;
  feeRate: number;
}): TradePreview {
  const { side, qty, price, cash, position, feeRate } = args;
  const shares = position?.shares ?? 0;
  const avg = position?.avgCost ?? 0;
  const notional = qty * price;
  const fee = notional * feeRate;
  const base: TradePreview = {
    valid: true,
    notional,
    fee,
    cashAfter: cash,
    sharesAfter: shares,
    avgCostAfter: avg,
  };
  if (!Number.isInteger(qty) || qty < 1) return { ...base, valid: false, error: 'Enter a whole number of shares (≥ 1).' };
  if (!Number.isFinite(price) || price <= 0) return { ...base, valid: false, error: 'Price is unavailable.' };

  if (side === 'BUY') {
    const cost = buyCost(qty, price, feeRate);
    return {
      ...base,
      valid: isSolvent(cash, qty, price, feeRate),
      error: isSolvent(cash, qty, price, feeRate) ? undefined : 'Insufficient SIM cash for this order (incl. fee).',
      cashAfter: cash - cost,
      sharesAfter: shares + qty,
      avgCostAfter: weightedAvgCost(shares, avg, qty, price),
    };
  }
  const ok = qty <= shares;
  return {
    ...base,
    valid: ok,
    error: ok ? undefined : `You only hold ${shares} shares.`,
    cashAfter: cash + sellProceeds(qty, price, feeRate),
    sharesAfter: shares - qty,
    // Selling does not change the average cost of the remaining shares.
    avgCostAfter: shares - qty > 0 ? avg : 0,
  };
}

/** Simple Wilder-style RSI over a list of prices (oldest → newest). */
export function rsi(prices: readonly number[], period = 14): number {
  if (prices.length < 2) return 50;
  const window = prices.slice(-(period + 1));
  let gains = 0;
  let losses = 0;
  for (let i = 1; i < window.length; i++) {
    const diff = (window[i] ?? 0) - (window[i - 1] ?? 0);
    if (diff >= 0) gains += diff;
    else losses -= diff;
  }
  if (losses === 0) return gains === 0 ? 50 : 100;
  const rs = gains / losses;
  return 100 - 100 / (1 + rs);
}

export function median(values: readonly number[]): number {
  if (values.length === 0) return 0;
  const s = [...values].sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 ? (s[mid] ?? 0) : ((s[mid - 1] ?? 0) + (s[mid] ?? 0)) / 2;
}

export function mean(values: readonly number[]): number {
  return values.length ? values.reduce((a, b) => a + b, 0) / values.length : 0;
}
