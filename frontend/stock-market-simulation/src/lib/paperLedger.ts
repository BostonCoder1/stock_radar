/** Browser-local virtual ledger. No brokerage or backend order endpoint is called. */
import { buyCost, sellProceeds, weightedAvgCost } from './finance';
export type Position = { ticker: string; shares: number; average_cost: number };
export type PaperOrder = { id: string; ticker: string; side: 'BUY' | 'SELL'; shares: number; price: number; timestamp: string };
export type Ledger = { cash: number; positions: Position[]; orders: PaperOrder[] };
export const STORAGE_KEY = 'stock-radar-paper-portfolio-v1';
export const emptyLedger = (): Ledger => ({ cash: 50000, positions: [], orders: [] });
const validTicker = (ticker: unknown): ticker is string => typeof ticker === 'string' && /^[A-Z]{1,5}$/.test(ticker);
const positive = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value) && value > 0;
export function parseLedger(raw: string): Ledger {
  const ledger = JSON.parse(raw) as Ledger;
  if (!ledger || typeof ledger.cash !== 'number' || !Number.isFinite(ledger.cash) || ledger.cash < 0 || !Array.isArray(ledger.positions) || !Array.isArray(ledger.orders)
    || ledger.positions.some((p) => !p || !validTicker(p.ticker) || !Number.isSafeInteger(p.shares) || p.shares < 1 || !positive(p.average_cost))
    || new Set(ledger.positions.map((p) => p.ticker)).size !== ledger.positions.length
    || ledger.orders.some((o) => !o || !validTicker(o.ticker) || !['BUY', 'SELL'].includes(o.side) || !Number.isSafeInteger(o.shares) || o.shares < 1 || !positive(o.price) || typeof o.id !== 'string' || typeof o.timestamp !== 'string' || !Number.isFinite(Date.parse(o.timestamp)))) throw new Error('Stored paper portfolio is invalid. It has not been overwritten. Reset explicitly to start a new account.');
  return ledger;
}
export function applyOrder(ledger: Ledger, ticker: string, side: 'BUY' | 'SELL', shares: number, price: number, fee: number): Ledger {
  if (!validTicker(ticker) || !['BUY', 'SELL'].includes(side) || !Number.isSafeInteger(shares) || shares < 1 || !positive(price) || !Number.isFinite(fee) || fee < 0 || fee > 1) throw new Error('Enter a supported ticker, positive whole shares and a valid paper fill price.');
  const buyTotal = buyCost(shares, price, fee); const sellTotal = sellProceeds(shares, price, fee);
  if (!Number.isFinite(buyTotal) || !Number.isFinite(sellTotal)) throw new Error('The virtual order value is too large.');
  const current = ledger.positions.find((p) => p.ticker === ticker);
  if (side === 'BUY' && buyTotal > ledger.cash) throw new Error('Order exceeds available virtual cash.');
  if (side === 'SELL' && (!current || current.shares < shares)) throw new Error('You do not hold enough shares to sell.');
  const positions = ledger.positions.filter((p) => p.ticker !== ticker);
  if (side === 'BUY') {
    const nextShares = (current?.shares ?? 0) + shares;
    if (!Number.isSafeInteger(nextShares)) throw new Error('The resulting virtual position is too large.');
    positions.push({ ticker, shares: nextShares, average_cost: weightedAvgCost(current?.shares ?? 0, current?.average_cost ?? 0, shares, price) });
  } else if (current && current.shares > shares) positions.push({ ...current, shares: current.shares - shares });
  return { cash: ledger.cash + (side === 'SELL' ? sellTotal : -buyTotal), positions, orders: [{ id: crypto.randomUUID(), ticker, side, shares, price, timestamp: new Date().toISOString() }, ...ledger.orders].slice(0, 100) };
}
