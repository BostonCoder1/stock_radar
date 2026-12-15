'use client';

import { useEffect, useMemo, useState } from 'react';
import { Button, Field, Input, Modal, Segmented, Select } from '@/components/ui/primitives';
import { FEE_RATE } from '@/config/env';
import { IconArrowRight } from '@/components/ui/icons';
import { cn, uid } from '@/lib/cn';
import { maxAffordableShares, previewTrade } from '@/lib/finance';
import { sim } from '@/lib/format';
import { useTradingStore } from '@/store/useTradingStore';
import { useUiStore } from '@/store/useUiStore';
import type { OrderType, Side } from '@/types/trading';

type InputMode = 'shares' | 'amount';

/** Global order-execution modal. Opened via useUiStore().openOrder(...) from anywhere. */
export function OrderModal() {
  const ticket = useUiStore((s) => s.orderTicket);
  if (!ticket) return null;
  // Remount per ticket so local form state + idempotency key reset.
  return <OrderForm key={`${ticket.symbol}-${ticket.side}-${ticket.qty ?? ''}`} />;
}

function OrderForm() {
  const ticket = useUiStore((s) => s.orderTicket)!;
  const close = useUiStore((s) => s.closeOrder);
  const notify = useUiStore((s) => s.notify);
  const quotes = useTradingStore((s) => s.quotes);
  const positions = useTradingStore((s) => s.positions);
  const cash = useTradingStore((s) => s.cash);
  const placeOrder = useTradingStore((s) => s.placeOrder);

  const [side, setSide] = useState<Side>(ticket.side);
  const [symbol, setSymbol] = useState(ticket.symbol);
  const [type, setType] = useState<OrderType>('MARKET');
  const [inputMode, setInputMode] = useState<InputMode>('shares');
  const [sharesText, setSharesText] = useState(String(ticket.qty ?? 5));
  const [amountText, setAmountText] = useState('1000');
  const [limitText, setLimitText] = useState('');
  const [submitting, setSubmitting] = useState(false);
  // One key per open ticket: double-clicks can never double-fill.
  const [idempotencyKey] = useState(() => uid('ord'));

  const quote = quotes[symbol];
  const market = quote?.price ?? 0;
  const position = positions.find((p) => p.symbol === symbol);

  useEffect(() => {
    if (type === 'LIMIT' && limitText === '' && market > 0) setLimitText(market.toFixed(2));
  }, [type, limitText, market]);

  const execPrice = type === 'LIMIT' ? Number(limitText) : market;
  const qty =
    inputMode === 'shares'
      ? Number(sharesText)
      : execPrice > 0
        ? Math.floor(Number(amountText) / (execPrice * (side === 'BUY' ? 1 + FEE_RATE : 1)))
        : 0;

  const preview = useMemo(
    () => previewTrade({ side, qty, price: execPrice, cash, position, feeRate: FEE_RATE }),
    [side, qty, execPrice, cash, position],
  );
  const maxBuy = maxAffordableShares(cash, execPrice, FEE_RATE);
  const limitInvalid = type === 'LIMIT' && !(Number(limitText) > 0);

  const submit = async () => {
    if (!preview.valid || limitInvalid || submitting) return;
    setSubmitting(true);
    try {
      const res = await placeOrder({
        symbol,
        side,
        type,
        qty,
        limitPrice: type === 'LIMIT' ? Number(limitText) : undefined,
        idempotencyKey,
      });
      if (res.ok) {
        notify(
          res.order.status === 'FILLED'
            ? `Filled: ${side} ${qty} ${symbol} @ ${sim(res.order.price)}`
            : `Limit order resting: ${side} ${qty} ${symbol} @ ${sim(res.order.price)}`,
        );
        close();
      } else {
        notify(res.error, true);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      title="Order execution"
      onClose={close}
      width={500}
      footer={
        <>
          <Button variant="alt" onClick={close}>
            Cancel
          </Button>
          <Button variant={side === 'BUY' ? 'buy' : 'sell'} disabled={!preview.valid || limitInvalid || submitting} onClick={() => void submit()}>
            {submitting ? 'Submitting…' : `Place ${side} · ${qty > 0 ? qty : 0} ${symbol}`}
          </Button>
        </>
      }
    >
      <Segmented<Side>
        value={side}
        onChange={setSide}
        className="mb-4 [&>button]:flex-1"
        options={[
          { value: 'BUY', label: 'Buy', activeClass: 'border-transparent bg-emerald-600 text-white' },
          { value: 'SELL', label: 'Sell', activeClass: 'border-transparent bg-rose-600 text-white' },
        ]}
      />

      <div className="grid grid-cols-2 gap-3">
        <Field label="Security" htmlFor="ord-symbol">
          <Select id="ord-symbol" value={symbol} onChange={(e) => setSymbol(e.target.value)}>
            {Object.values(quotes).map((q) => (
              <option key={q.symbol} value={q.symbol}>
                {q.symbol} · {q.name}
              </option>
            ))}
          </Select>
        </Field>
        <Field label="Order type" htmlFor="ord-type">
          <Select id="ord-type" value={type} onChange={(e) => setType(e.target.value as OrderType)}>
            <option value="MARKET">Market</option>
            <option value="LIMIT">Limit</option>
          </Select>
        </Field>
      </div>

      <div className="mb-3 flex items-center justify-between rounded-xl bg-blue-50 px-3 py-2.5">
        <span className="text-sm text-ink-muted">Live price</span>
        <b className="tabular-nums text-blue-700">{sim(market)}</b>
      </div>

      {type === 'LIMIT' && (
        <Field label="Limit price (SIM)" htmlFor="ord-limit">
          <Input id="ord-limit" type="number" min="0.01" step="0.01" value={limitText} onChange={(e) => setLimitText(e.target.value)} />
        </Field>
      )}

      <div className="mb-1.5 flex items-center justify-between">
        <span className="text-xs text-ink-muted">Size by</span>
        <div className="flex gap-1 text-sm">
          {(['shares', 'amount'] as const).map((m) => (
            <button
              key={m}
              onClick={() => setInputMode(m)}
              className={cn('rounded-md px-2 py-0.5', inputMode === m ? ' bg-brand text-brand-fg' : 'text-ink-muted hover:text-blue-700')}
            >
              {m === 'shares' ? 'Shares' : 'SIM amount'}
            </button>
          ))}
        </div>
      </div>
      {inputMode === 'shares' ? (
        <div className="mb-3.5 flex gap-2">
          <Input aria-label="Shares" type="number" min="1" step="1" value={sharesText} onChange={(e) => setSharesText(e.target.value)} />
          <Button
            variant="ghost"
            size="sm"
            onClick={() => setSharesText(String(side === 'BUY' ? maxBuy : (position?.shares ?? 0)))}
          >
            Max
          </Button>
        </div>
      ) : (
        <div className="mb-3.5">
          <Input aria-label="Amount in SIM" type="number" min="1" step="1" value={amountText} onChange={(e) => setAmountText(e.target.value)} />
          <div className="mt-1 text-sm text-ink-muted">= {Number.isFinite(qty) ? qty : 0} whole shares</div>
        </div>
      )}

      {/* Live post-trade preview */}
      <div className="rounded-xl border border-blue-100 bg-surface p-3.5 text-sm">
        <div className="mb-2 text-sm font-semibold uppercase tracking-[1.4px] text-ink-dim">Post-trade preview</div>
        <Row label="Notional" value={sim(preview.notional)} />
        <Row label={`Fee (τ = ${(FEE_RATE * 100).toFixed(2)}%)`} value={sim(preview.fee)} />
        <Row label="Cash" before={sim(cash)} after={sim(preview.cashAfter)} highlight={preview.cashAfter < 0 ? 'text-rose-600' : undefined} />
        <Row label="Shares held" before={String(position?.shares ?? 0)} after={String(preview.sharesAfter)} />
        <Row
          label="Weighted avg cost"
          before={position ? sim(position.avgCost) : '-'}
          after={preview.sharesAfter > 0 ? sim(preview.avgCostAfter) : '-'}
        />
      </div>

      {preview.error && <p className="mt-2 text-base text-rose-600">{preview.error}</p>}
      {limitInvalid && <p className="mt-2 text-base text-rose-600">Enter a valid limit price.</p>}
      <p className="mt-2 text-base text-ink-dim">Paper trading only. Fills use the simulated SIM ledger. No broker is contacted.</p>
    </Modal>
  );
}

function Row({ label, value, before, after, highlight }: { label: string; value?: string; before?: string; after?: string; highlight?: string }) {
  return (
    <div className="flex items-center justify-between gap-3 py-1">
      <span className="text-ink-muted">{label}</span>
      {value !== undefined ? (
        <b className={cn('tabular-nums', highlight)}>{value}</b>
      ) : (
        <span className="flex items-center gap-1.5 tabular-nums">
          <span className="text-ink-dim">{before}</span>
          <IconArrowRight size={13} className="text-blue-500" />
          <b className={cn('text-ink', highlight)}>{after}</b>
        </span>
      )}
    </div>
  );
}
