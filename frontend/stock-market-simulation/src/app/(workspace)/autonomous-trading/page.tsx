'use client';

import { hostedDemo } from '@/config/env';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { Button, Card, Field, Input, Section as SectionHeading, Select, Tag } from '@/components/ui/primitives';
import { tradingRequest, type Activity, type BotConfig, type BotStatus, type PaperOrder } from '@/services/tradingApi';

function Section({title, children}: {title: string; children: ReactNode}) { return <section className="grid min-w-0 gap-3"><SectionHeading title={title} />{children}</section>; }

const money = (value: string | number | undefined) => value === undefined || !Number.isFinite(Number(value)) ? 'Unavailable' : new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(Number(value));
const date = (value: string | null | undefined) => value ? new Date(value).toLocaleString() : 'Not scheduled';
const fields = [
  ['capital', 'Starting capital (USD)'], ['max_position', 'Maximum position exposure (fraction, 0–1)'],
  ['max_exposure', 'Maximum total exposure (fraction, 0–1)'], ['max_daily_loss', 'Maximum daily simulated loss (fraction, 0–1)'],
  ['max_order', 'Maximum transaction amount (USD)'], ['max_daily_trades', 'Maximum daily trades'],
  ['max_positions', 'Maximum open positions'], ['quantity', 'Authorized BUY quantity (whole shares)'],
  ['interval_seconds', 'Monitoring interval (seconds, minimum 5)'], ['max_cycles', 'Maximum evaluation cycles'],
  ['max_model_calls', 'Maximum model calls per authorization'], ['max_data_age_seconds', 'Maximum observation age (seconds, maximum 604800)'],
  ['fee', 'Fee per simulated transaction (USD)'], ['slippage', 'Simulated slippage (fraction, 0–1)'],
] as const;
const integerFields = new Set(['max_daily_trades', 'max_positions', 'quantity', 'interval_seconds', 'max_cycles', 'max_model_calls', 'max_data_age_seconds']);
const initial: Record<string, string> = { mode: 'historical', tickers: 'AAPL', architecture: 'E4', model_mode: 'scripted', decision_policy: 'historical-research-v1', session_start_utc: '', session_end_utc: '', weekdays: '' };

export default function AutonomousTradingPage() {
  const [token, setToken] = useState('');
  const [connected, setConnected] = useState(false);
  const [status, setStatus] = useState<BotStatus | null>(null);
  const [orders, setOrders] = useState<PaperOrder[]>([]);
  const [activity, setActivity] = useState<Activity[]>([]);
  const [form, setForm] = useState<Record<string, string>>(hostedDemo ? { ...initial, mode: 'controlled', tickers: 'DEMO' } : initial);
  const [review, setReview] = useState<{ configuration: BotConfig; review_nonce: string } | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [killing, setKilling] = useState(false);
  const [lastConfirmed, setLastConfirmed] = useState<string | null>(null);
  const requestId = useRef(0);
  const controlGeneration = useRef(0);
  const polling = useRef(false);

  const refresh = useCallback(async () => {
    if (!token || polling.current) return;
    polling.current = true;
    const id = ++requestId.current;
    try {
      if (hostedDemo) {
        const tick = await tradingRequest<{ status: BotStatus; orders: PaperOrder[]; activity: Activity[] }>(token, '/tick', 'POST');
        if (id !== requestId.current) return;
        setStatus(tick.status); setOrders(tick.orders); setActivity(tick.activity);
        setLastConfirmed(new Date().toISOString()); setError('');
        return;
      }
      const [next, history, events] = await Promise.all([
        tradingRequest<BotStatus>(token, '/status'),
        tradingRequest<{ orders: PaperOrder[] }>(token, '/orders'),
        tradingRequest<{ activity: Activity[] }>(token, '/activity'),
      ]);
      if (id !== requestId.current) return;
      setStatus(next); setOrders(history.orders); setActivity(events.activity);
      setLastConfirmed(new Date().toISOString()); setError('');
    } catch (cause) {
      if (id === requestId.current) setError(cause instanceof Error ? cause.message : 'Backend status unavailable.');
    } finally { polling.current = false; }
  }, [token]);

  useEffect(() => {
    if (!connected) return;
    void refresh(); const timer = setInterval(() => void refresh(), 2000);
    return () => { clearInterval(timer); requestId.current += 1; };
  }, [connected, refresh]);

  const connectDemo = async () => {
    setBusy(true);
    try {
      const session = await tradingRequest<{ token: string }>('', '/session', 'POST');
      setToken(session.token); setConnected(true); setReview(null); setConfirmed(false);
      setStatus(null); setOrders([]); setActivity([]); setMessage(''); setError('');
    } catch { setError('Could not create a temporary demo session.'); }
    finally { setBusy(false); }
  };

  const control = async (command: string) => {
    const emergency = command === 'kill';
    const generation = ++controlGeneration.current;
    requestId.current += 1;
    if (emergency) setKilling(true); else setBusy(true);
    setMessage(''); setError('');
    try {
      const next = await tradingRequest<BotStatus>(token, `/${command}`, 'POST', emergency ? { reason: 'Emergency kill switch activated in the application' } : undefined);
      if (generation !== controlGeneration.current) return;
      requestId.current += 1;
      setStatus(next); setLastConfirmed(new Date().toISOString());
      setMessage(emergency && next.state === 'KILLED' ? 'Backend confirmed KILLED. Authorization revoked; no new paper orders can execute. Existing positions were retained.' : `Backend confirmed ${next.state}.`);
      if (command === 'reset') { setReview(null); setConfirmed(false); }
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Control was not acknowledged. Status is unknown.'); }
    finally { if (emergency) setKilling(false); else setBusy(false); }
  };

  const update = (key: string, value: string) => { setForm(current => ({ ...current, [key]: value, ...(key === 'mode' ? { tickers: value === 'controlled' ? 'DEMO' : current.tickers === 'DEMO' || !current.tickers ? 'AAPL' : current.tickers } : {}), ...(key === 'model_mode' ? { model: '' } : {}), ...(key === 'architecture' && value === 'E1' ? { model_mode: 'scripted', model: '' } : {}) })); setReview(null); setConfirmed(false); };
  const loadDemo = () => {
    setForm({ mode: 'controlled', tickers: 'DEMO', portfolio: 'Public controlled demonstration', capital: '10000', max_position: '0.20', max_exposure: '0.50', max_daily_loss: '0.05', max_order: '500', max_daily_trades: '3', max_positions: '1', quantity: '1', interval_seconds: '5', max_cycles: '2', architecture: 'E4', decision_policy: 'historical-research-v1', model_mode: 'scripted', model: '', max_model_calls: '20', expires_at: new Date(Date.now() + 600000).toISOString(), max_data_age_seconds: '604800', session_start_utc: '00:00:00', session_end_utc: '23:59:59', weekdays: '0,1,2,3,4,5,6', fee: '1', slippage: '0.001' });
    setReview(null); setConfirmed(false);
  };
  const reviewConfiguration = async () => {
    setBusy(true); setError(''); setMessage(''); setConfirmed(false);
    try {
      const config: Record<string, unknown> = { ...form, tickers: (form.tickers ?? '').split(',').map(s => s.trim().toUpperCase()), weekdays: (form.weekdays ?? '').split(',').map(s => Number(s.trim())), model: form.model || null, replay_start: form.mode === 'historical' ? form.replay_start : null, replay_end: form.mode === 'historical' ? form.replay_end : null };
      for (const [key] of fields) {
        const value = form[key];
        if (!value || !Number.isFinite(Number(value)) || Number(value) < 0) throw new Error(`Enter a valid ${fields.find(([name]) => name === key)?.[1]}.`);
        config[key] = integerFields.has(key) ? Number(value) : value;
        if (integerFields.has(key) && !Number.isInteger(config[key])) throw new Error(`${key} requires a whole number.`);
      }
      if (!form.portfolio?.trim() || !form.tickers?.trim() || !form.weekdays?.trim()) throw new Error('Portfolio, tickers, and authorized weekdays are required.');
      if (!form.session_start_utc || !form.session_end_utc || !form.expires_at || !Number.isFinite(Date.parse(form.expires_at))) throw new Error('Enter the session window and a timezone-aware expiration timestamp.');
      const next = await tradingRequest<{ configuration: BotConfig; review_nonce: string }>(token, '/config', 'PUT', config);
      setReview(next); await refresh();
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Configuration rejected.'); }
    finally { setBusy(false); }
  };
  const start = async () => {
    if (!review || !confirmed) return;
    const generation = ++controlGeneration.current;
    setBusy(true); setError('');
    try {
      const next = await tradingRequest<BotStatus>(token, '/start', 'POST', { review_nonce: review.review_nonce, confirmed: true });
      if (generation === controlGeneration.current) { setStatus(next); setReview(null); setConfirmed(false); setMessage(`Backend confirmed ${next.state}: PAPER TRADING only.`); }
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Start was not acknowledged.'); }
    finally { setBusy(false); }
  };

  const book = status?.portfolio;
  const positionRows = Object.entries(book?.positions ?? {});
  const value = book ? Number(book.cash) + positionRows.reduce((sum, [, p]) => sum + Number(p.mark) * p.quantity, 0) : undefined;
  const unrealized = book ? positionRows.reduce((sum, [, p]) => sum + (Number(p.mark) - Number(p.average_cost)) * p.quantity, 0) : undefined;
  return <div className="grid min-w-0 gap-6">
    <div className="sticky top-0 z-30 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-red-500 bg-surface p-4" aria-label="Emergency controls">
      <div><h1 className="text-2xl font-semibold">Autonomous Trading</h1><p className="font-semibold text-red-500">PAPER TRADING · No real-money orders</p></div>
      <button type="button" onClick={() => void control('kill')} disabled={!token || killing} className="min-h-12 rounded-lg bg-red-700 px-5 py-3 font-semibold text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-500 disabled:opacity-60">
        {killing ? 'Awaiting backend shutdown…' : 'EMERGENCY KILL SWITCH'}
      </button>
    </div>
    {hostedDemo ? <Card className="grid gap-3 p-4">
      <p>Each demo uses synthetic data and virtual cash. Keep this page open for updates. The session ends after 30 minutes, on refresh, or when the server instance changes. Choose up to 10 cycles.</p>
      <Button disabled={busy || (connected && !error)} onClick={() => void connectDemo()}>{connected && !error ? 'Demo connected' : 'Connect to temporary demo'}</Button>
    </Card> : <><p className="text-ink-muted">Disabled until you review a configuration and authorize it. The backend retains the kill switch after refresh or restart. Killing stops future orders; it does not sell existing positions.</p>
    <Card className="p-4"><div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-end">
      <Field label="Local control token (not an OpenAI key)"><Input type="password" value={token} autoComplete="off" onChange={e => { requestId.current += 1; setToken(e.target.value); setConnected(false); setStatus(null); setLastConfirmed(null); }} /></Field>
      <Button onClick={() => { setConnected(true); void refresh(); }} disabled={!token}>Connect to bot controls</Button>
    </div><p className="mt-3 text-sm text-ink-muted">For local development, enter agentictrade. The generated token in .local-only/trading/control.token also works. The token stays in this page&apos;s memory. Keep the backend bound to loopback.</p></Card></>}
    {error && <div role="alert" className="rounded-lg border border-red-500 p-4 text-red-500">{error} Displayed values may be stale. A failed request does not confirm shutdown. {!hostedDemo && <>Local fallback: <code>make bot-kill</code>.</>}</div>}
    {message && <div role="status" className="rounded-lg border border-line p-4">{message}</div>}
    <Section title="Bot status"><Card className="grid gap-4 p-4 sm:grid-cols-2 xl:grid-cols-3">
      <div>State: <Tag>{status?.state ?? 'UNCONFIRMED'}</Tag></div><div>Mode: {status?.config?.mode ?? 'Not configured'}</div>
      <div>Strategy: {status?.config ? `${status.config.architecture} / ${status.config.decision_policy} / ${status.config.model_mode}` : 'None'}</div>
      <div>Last cycle: {date(status?.last_execution)}</div><div>Next evaluation: {date(status?.next_execution)}</div>
      <div>Session expires: {date(status?.config?.expires_at)}{status?.config && <span> · {Math.max(0, Math.ceil((Date.parse(status.config.expires_at) - Date.now()) / 1000))} seconds remaining</span>}</div><div>Analysis in progress: {status?.inflight ? 'Yes; revoked proposals cannot execute' : 'No'}</div><div>Monitoring: {status?.config?.tickers.join(', ') ?? 'None'}</div>
      <div>Last backend confirmation: {date(lastConfirmed)}</div><div className="break-words">Reason: {status?.reason ?? 'Connect to confirm state'}</div>
    </Card><div className="mt-3 flex flex-wrap gap-3">
      <Button disabled={busy || killing || status?.state !== 'RUNNING'} onClick={() => void control('pause')}>Pause Bot</Button>
      <Button disabled={busy || killing || status?.state !== 'PAUSED'} onClick={() => void control('resume')}>Resume Bot</Button>
      <Button disabled={busy || killing || !status || !['RUNNING', 'PAUSED', 'READY', 'ERROR'].includes(status.state)} onClick={() => void control('stop')}>Stop Bot</Button>
      <Button disabled={busy || killing || status?.state !== 'KILLED'} onClick={() => void control('reset')}>Acknowledge kill and reset</Button>
      <a href="#bot-activity" className="self-center underline">View Activity</a><a href="#bot-orders" className="self-center underline">View Trade History</a>
    </div></Section>
    <Section title="Review configuration"><p className="mb-3 text-ink-muted">Enter your own paper limits, or load the explicitly synthetic demo. Fractions use 0.20 for 20%. No production financial settings are preselected.</p>
      <Button onClick={loadDemo} disabled={busy}>Load public DEMO configuration</Button>
      <form className="mt-4 grid gap-4 sm:grid-cols-2 xl:grid-cols-3" onSubmit={event => { event.preventDefault(); void reviewConfiguration(); }}>
        <Field label="Data mode"><Select disabled={hostedDemo} value={form.mode} onChange={e => update('mode', e.target.value)}><option value="controlled">Controlled synthetic DEMO</option><option value="historical">Historical paper replay (assumed PIT)</option><option value="paper">Stored market observations (verified and fresh only)</option></Select></Field>
        <Field label="Selected tickers (comma separated)"><Input required value={form.tickers ?? ''} onChange={e => update('tickers', e.target.value)} /></Field>
        <Field label="Paper portfolio name"><Input required value={form.portfolio ?? ''} onChange={e => update('portfolio', e.target.value)} /></Field>
        {fields.map(([key, label]) => <Field key={key} label={label}><Input required type="number" min="0" step={integerFields.has(key) ? '1' : 'any'} value={form[key] ?? ''} onChange={e => update(key, e.target.value)} /></Field>)}
        <Field label="Agent architecture"><Select value={form.architecture} onChange={e => update('architecture', e.target.value)}>{['E1','E2','E3','E4'].map(a => <option key={a}>{a}</option>)}</Select></Field>
        <Field label="Decision policy"><Select value="historical-research-v1" onChange={e => update('decision_policy', e.target.value)}><option>historical-research-v1</option></Select></Field>
        <Field label="Model execution"><Select disabled={hostedDemo} value={form.model_mode} onChange={e => update('model_mode', e.target.value)}><option value="scripted">Offline scripted interpreter</option><option value="ollama">Local Ollama (explicit model required)</option></Select></Field>
        {form.model_mode === 'ollama' && <Field label="Local model identifier"><Input value={form.model ?? ''} onChange={e => update('model', e.target.value)} placeholder="model:tag" /></Field>}
        <Field label="Session expiration (ISO timestamp with Z or UTC offset)"><Input required value={form.expires_at ?? ''} onChange={e => update('expires_at', e.target.value)} placeholder="2026-12-16T18:00:00Z" /></Field>
        <Field label="Trading-session start (UTC)"><Input required type="time" step="1" value={form.session_start_utc} onChange={e => update('session_start_utc', e.target.value)} /></Field>
        <Field label="Trading-session end (UTC)"><Input required type="time" step="1" value={form.session_end_utc} onChange={e => update('session_end_utc', e.target.value)} /></Field>
        <Field label="Authorized weekdays (0=Mon … 6=Sun)"><Input required value={form.weekdays} onChange={e => update('weekdays', e.target.value)} /></Field>
        {form.mode === 'historical' && <><Field label="Replay start (ISO UTC)"><Input required value={form.replay_start ?? ''} onChange={e => update('replay_start', e.target.value)} /></Field><Field label="Replay end (ISO UTC)"><Input required value={form.replay_end ?? ''} onChange={e => update('replay_end', e.target.value)} /></Field></>}
        <div className="sm:col-span-2 xl:col-span-3"><Button type="submit" disabled={busy || !connected || !status || !['DISABLED','READY','STOPPED'].includes(status.state)}>Review Configuration</Button></div>
      </form>
      <p className="mt-4 text-sm text-ink-muted">The autonomous adapter uses the existing historical research workflow. Its actions are BUY, HOLD, AVOID, and ABSTAIN. The certified evidence-balanced research-v1 policy and autonomous TRIM/SELL generation are not connected here. Archived research experiments are unchanged. Historical replay advances one calendar day per cycle and never receives future evaluator outcomes. Paper mode blocks stale or assumed-availability observations.</p>
      {review && <Card className="mt-4 grid gap-4 p-4"><h2 className="font-semibold">Confirm this exact paper authorization</h2><pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words text-sm">{JSON.stringify(review.configuration, null, 2)}</pre><label className="flex items-start gap-3"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} className="mt-1 h-5 w-5 shrink-0" /><span>I authorize this bounded PAPER TRADING configuration. I understand its data mode, limits, and expiration.</span></label><Button onClick={() => void start()} disabled={!confirmed || busy || killing}>Start Bot</Button></Card>}
    </Section>
    <Section title="Portfolio summary"><Card className="grid gap-4 p-4 sm:grid-cols-2 xl:grid-cols-4"><div>Starting capital: {money(book?.starting_capital)}</div><div>Available cash: {money(book?.cash)}</div><div>Portfolio value: {money(value)}</div><div>Unrealized P&amp;L: {money(unrealized)}</div><div>Realized P&amp;L: {money(book?.realized_pnl)}</div><div>Daily simulated P&amp;L: {money(value !== undefined && book ? value - Number(book.day_start_nav) : undefined)}</div><div>Exposure: {value && book ? `${((value - Number(book.cash)) / value * 100).toFixed(2)}%` : 'Unavailable'}</div><div>Transaction fees: {money(book?.fees)}</div></Card><p className="mt-2 text-sm text-ink-muted">Valuation uses last stored marks, not live quotes. Unrealized P&amp;L includes acquisition fees in average cost.</p>
      <div className="mt-3 overflow-x-auto"><table className="w-full text-left"><thead><tr>{['Ticker','Quantity','Average cost','Last mark','Observation'].map(h => <th className="p-2" key={h}>{h}</th>)}</tr></thead><tbody>{positionRows.map(([ticker, p]) => <tr key={ticker}><td className="p-2">{ticker}</td><td className="p-2">{p.quantity}</td><td className="p-2">{money(p.average_cost)}</td><td className="p-2">{money(p.mark)}</td><td className="p-2">{date(p.mark_at)}</td></tr>)}</tbody></table>{!positionRows.length && <p className="p-3">No open paper positions.</p>}</div>
    </Section>
    <Section title="Risk monitor"><Card className="grid gap-4 p-4 sm:grid-cols-2"><div>Daily trades: {status?.daily_trades ?? 0} / {status?.config?.max_daily_trades ?? 'Not configured'}</div><div>Model calls: {status?.model_calls ?? 0} / {status?.config?.max_model_calls ?? 'Not configured'}</div><div>Cycles: {status?.cycles ?? 0} / {status?.config?.max_cycles ?? 'Not configured'}</div><div>Daily loss limit: {status?.config ? `${Number(status.config.max_daily_loss) * 100}%` : 'Not configured'} · Utilization: {status?.config && book && value !== undefined ? `${(Math.max(0, (Number(book.day_start_nav) - value) / Number(book.day_start_nav)) / Number(status.config.max_daily_loss) * 100).toFixed(1)}%` : 'Unavailable'}</div><div>Data freshness limit: {status?.config?.max_data_age_seconds ?? 'Not configured'} seconds</div><div>Gate status: {error ? 'UNCONFIRMED' : status?.reason ?? 'Not connected'}</div></Card></Section>
    <Section title="Agent activity"><div id="bot-activity" className="grid scroll-mt-40 gap-3">{activity.slice(0, 50).map((event, index) => <Card key={`${event.timestamp}-${index}`} className="min-w-0 p-4"><div className="flex flex-wrap justify-between gap-2"><strong>{event.proposal?.ticker ?? event.event} {event.proposal?.action ?? ''}</strong><span>{date(event.timestamp)}</span></div><p>{event.proposal?.reason ?? event.reason ?? event.event}</p>{event.proposal && <p>Risk: {event.proposal.risk_passed ? 'PASS' : 'REJECTED'} · Execution: {event.result?.status ?? 'Unavailable'}</p>}<details className="mt-2"><summary className="cursor-pointer underline">Agent findings, Critic, risk checks, and audit</summary><pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words text-sm">{JSON.stringify(event, null, 2)}</pre></details></Card>)}{!activity.length && <p>No bot activity recorded.</p>}</div></Section>
    <Section title="Order history"><div id="bot-orders" className="scroll-mt-40 overflow-x-auto"><table className="w-full text-left"><thead><tr>{['Time','Ticker','Action','Quantity','Paper price','Fee','Slippage cost','Status','Order / decision reference'].map(h => <th key={h} className="p-2">{h}</th>)}</tr></thead><tbody>{orders.map(order => <tr key={order.id}><td className="p-2">{date(order.timestamp)}</td><td className="p-2">{order.ticker}</td><td className="p-2">{order.action}</td><td className="p-2">{order.quantity}</td><td className="p-2">{money(order.price)}</td><td className="p-2">{money(order.fee)}</td><td className="p-2">{money(order.slippage_cost)}</td><td className="p-2">{order.status}</td><td className="max-w-64 break-all p-2 text-sm">{order.id}<br />{order.decision_reference}</td></tr>)}</tbody></table>{!orders.length && <p className="p-3">No simulated orders. This engine has no external pending orders.</p>}</div></Section>
  </div>;
}
