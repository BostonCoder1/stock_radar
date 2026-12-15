'use client';

import { useEffect, useMemo, useState } from 'react';
import { TradingViewChart } from '@/components/charts/TradingViewChart';
import { HistoricalPriceChart } from '@/components/charts/HistoricalPriceChart';
import { FEE_RATE, hostedDemo } from '@/config/env';
import { applyOrder, emptyLedger, parseLedger, STORAGE_KEY, type Ledger } from '@/lib/paperLedger';
import { LoadingNotice } from '@/components/research/AsyncNotice';
import { Card, Field, Section, Select, Tag } from '@/components/ui/primitives';
import { stockRadarApi, type PriceRecord, type StockRecord } from '@/services/stockRadarApi';

export function PaperPortfolioWorkspace({ view }: { view: 'trade' | 'portfolio' }) {
  const [stocks, setStocks] = useState<StockRecord[]>([]);
  const [ticker, setTicker] = useState('AAPL');
  const [prices, setPrices] = useState<PriceRecord[]>([]);
  const [ledger, setLedger] = useState<Ledger>(emptyLedger);
  const [loaded, setLoaded] = useState(false);
  const [priceLoading, setPriceLoading] = useState(false);
  const [storageError, setStorageError] = useState<string | null>(null);
  const [shares, setShares] = useState('1');
  const [fillPrice, setFillPrice] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    try { const raw = localStorage.getItem(STORAGE_KEY); if (raw) setLedger(parseLedger(raw)); }
    catch (cause) { setStorageError(cause instanceof Error ? cause.message : "Browser storage is unavailable. Orders will not be recorded until storage is available."); }
    setLoaded(true);
    if (view !== 'trade') return;
    stockRadarApi.stocks().then((items) => {
      setStocks(items);
      const first = items[0];
      if (first) setTicker((current) => items.some((item) => item.ticker === current) ? current : first.ticker);
    }).catch((cause: unknown) => setError(cause instanceof Error ? cause.message : 'Could not load supported securities.'));
  }, [view]);

  useEffect(() => {
    let active = true;
    setPrices([]); setFillPrice(''); setError(null); setNotice(null); setPriceLoading(false);
    if (view !== 'trade' || !stocks.some((item) => item.ticker === ticker)) return;
    setPriceLoading(true);
    stockRadarApi.prices(ticker).then((result) => {
      if (!active) return;
      setPrices(result.records);
      const latest = result.records.at(-1);
      setFillPrice(latest ? Number(latest.close).toFixed(2) : '');
    }).catch((cause: unknown) => { if (active) setError(cause instanceof Error ? cause.message : 'Could not load stored prices.'); })
      .finally(() => { if (active) setPriceLoading(false); });
    return () => { active = false; };
  }, [ticker, stocks, view]);

  const persist = (next: Ledger) => {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(next)); setStorageError(null); return true; }
    catch { setStorageError('Browser storage is unavailable or full. No new paper order was saved.'); return false; }
  };

  const latest = prices[prices.length - 1];
  const symbols = hostedDemo && !stocks.length ? ['AAPL', 'MSFT', 'NVDA', 'AMZN'] : stocks.map((stock) => stock.ticker);
  const selectedPosition = ledger.positions.find((position) => position.ticker === ticker);
  const invested = useMemo(() => ledger.positions.reduce((total, position) => total + position.shares * position.average_cost, 0), [ledger.positions]);
  const transact = (side: 'BUY' | 'SELL') => {
    setError(null);
    setNotice(null);
    const quantity = Number(shares);
    const price = Number(fillPrice);
    if (!Number.isSafeInteger(quantity) || quantity < 1 || !Number.isFinite(price) || price <= 0) {
      setError('Enter a positive whole share quantity and a valid paper fill price.');
      return;
    }
    try {
      if (!loaded || priceLoading || storageError || !symbols.includes(ticker)) throw new Error('Wait for a supported security and valid browser storage before recording an order.');
      const next = applyOrder(ledger, ticker, side, quantity, price, FEE_RATE);
      if (!persist(next)) return;
      setLedger(next);
      setNotice(`${side} order recorded in the local virtual portfolio.`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Order could not be applied.');
    }
  };

  const reset = () => {
    if (window.confirm('Reset the local paper portfolio to $50,000 and clear its order history?')) {
      const next = emptyLedger();
      if (!persist(next)) return;
      setLedger(next);
      setNotice('Virtual portfolio reset.');
      setError(null);
    }
  };

  if (!loaded) return <LoadingNotice>Loading the browser-local virtual portfolio…</LoadingNotice>;
  if (view === 'portfolio') return <>{storageError && <p role="alert" className="mb-4 text-rose-600">{storageError}</p>}<PortfolioView ledger={ledger} invested={invested} reset={reset} /></>;

  return <>
    <Section title="Paper trading" action={<Tag>Virtual balance: ${ledger.cash.toLocaleString(undefined, { minimumFractionDigits: 2 })}</Tag>} />
    <p className="mb-4 text-base text-ink-muted">{hostedDemo ? 'Enter your own virtual fill price. Demo symbols have no stored prices. This browser keeps the simulated portfolio.' : 'Choose a security in the ingested database, review the TradingView chart, and record a virtual order. The editable fill price starts at the latest stored close when available; it is not a live quote. The embedded chart does not provide prices to the portfolio.'}</p>
    <Card className="mb-4">
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)_minmax(0,1fr)] xl:items-end">
        <Field label={hostedDemo ? 'Paper symbol' : 'Database security'} htmlFor="paper-ticker"><Select id="paper-ticker" value={ticker} disabled={!symbols.length} onChange={(event) => { setPrices([]); setFillPrice(''); setError(null); setNotice(null); setPriceLoading(stocks.length > 0); setTicker(event.target.value); }}>{!symbols.length && <option value={ticker}>No stored securities available</option>}{hostedDemo && !stocks.length && symbols.map((symbol) => <option key={symbol} value={symbol}>{symbol}</option>)}{stocks.map((stock) => <option key={stock.ticker} value={stock.ticker}>{stock.ticker} · {stock.price_rows} stored bars</option>)}</Select></Field>
        <Field label="Shares" htmlFor="paper-shares"><input className="w-full rounded-md border border-line-strong bg-surface px-3 py-2" id="paper-shares" inputMode="numeric" value={shares} onChange={(event) => setShares(event.target.value)} /></Field>
        <Field label="Virtual fill price (USD)" htmlFor="paper-price"><input className="w-full rounded-md border border-line-strong bg-surface px-3 py-2" id="paper-price" inputMode="decimal" value={fillPrice} onChange={(event) => setFillPrice(event.target.value)} /></Field>
        <button className="rounded-md bg-brand px-5 py-2.5 font-semibold text-brand-fg" disabled={!loaded || priceLoading || !symbols.length || !!storageError} onClick={() => transact('BUY')}>Buy virtually</button>
        <button className="rounded-md border border-line-strong px-5 py-2.5 font-semibold text-ink" onClick={() => transact('SELL')} disabled={!selectedPosition || priceLoading || !!storageError}>Sell virtually</button>
      </div>
      <p className="mt-3 text-xs text-ink-muted">{priceLoading ? 'Loading selected history… ' : ''}Latest stored close: {latest ? `$${Number(latest.close).toFixed(2)} on ${latest.session_date}` : 'unavailable'} · PIT status: {latest?.pit_status ?? 'unknown'}</p>
      {storageError && <p role="alert" className="mt-3 text-base text-rose-600">{storageError} Use Paper Portfolio to reset explicitly.</p>}
      {error && <p role="alert" className="mt-3 text-base text-rose-600">{error}</p>}
      {notice && <p role="status" className="mt-3 text-base text-emerald-700">{notice}</p>}
    </Card>
    <Card title={`${ticker} · TradingView market reference`} className="mb-4"><div className="h-[280px] sm:h-[360px] xl:h-[420px]"><TradingViewChart symbol={ticker} interval="1D" /></div><p className="mt-2 text-xs text-ink-muted">TradingView is an external chart. It is informational only and is not connected to order pricing or the stored historical close.</p></Card>
    <HistoricalPriceChart records={prices} />
  </>;
}

function PortfolioView({ ledger, invested, reset }: { ledger: Ledger; invested: number; reset: () => void }) {
  return <>
    <Section title="Paper portfolio" action={<button className="rounded-md border border-line-strong px-3 py-2 text-sm" onClick={reset}>Reset virtual account</button>} />
    <p className="mb-4 text-base text-ink-muted">This $50,000 starting balance and its orders are stored in this browser only. Position value is shown at average paper cost, not marked to live prices.</p>
    <div className="mb-4 grid gap-3 sm:grid-cols-3">
      <Card><p className="text-base text-ink-muted">Available virtual cash</p><p className="mt-2 text-2xl font-semibold">${ledger.cash.toFixed(2)}</p></Card>
      <Card><p className="text-base text-ink-muted">Position cost basis</p><p className="mt-2 text-2xl font-semibold">${invested.toFixed(2)}</p></Card>
      <Card><p className="text-base text-ink-muted">Virtual equity at cost</p><p className="mt-2 text-2xl font-semibold">${(ledger.cash + invested).toFixed(2)}</p></Card>
    </div>
    <Card title="Positions" className="mb-4">{ledger.positions.length ? <div className="grid gap-2">{ledger.positions.map((position) => <p key={position.ticker} className="flex flex-wrap justify-between gap-2 border-b border-line py-2"><span>{position.ticker} · {position.shares} shares</span><span>${position.average_cost.toFixed(2)} average cost</span></p>)}</div> : <p className="text-base text-ink-muted">No virtual positions yet.</p>}</Card>
    <Card title="Virtual order history">{ledger.orders.length ? <div className="overflow-x-auto" tabIndex={0} role="region" aria-label="Virtual order history"><table className="w-full min-w-[560px] text-left text-sm"><thead><tr><th className="p-2">Time</th><th className="p-2">Ticker</th><th className="p-2">Side</th><th className="p-2">Shares</th><th className="p-2">Paper fill</th></tr></thead><tbody>{ledger.orders.map((order) => <tr key={order.id} className="border-t border-line"><td className="p-2">{new Date(order.timestamp).toLocaleString()}</td><td className="p-2">{order.ticker}</td><td className="p-2">{order.side}</td><td className="p-2">{order.shares}</td><td className="p-2">${order.price.toFixed(2)}</td></tr>)}</tbody></table></div> : <p className="text-base text-ink-muted">No virtual orders recorded.</p>}</Card>
  </>;
}
