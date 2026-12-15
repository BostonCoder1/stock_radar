'use client';
import { Suspense, useEffect, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import { ResearchFinancialFacts } from '@/components/research/ResearchFinancialFacts';
import { HistoricalPriceChart } from '@/components/charts/HistoricalPriceChart';
import { Card, Field, Input, Section, Select, StatCard, Tag, td, th } from '@/components/ui/primitives';
import { LoadingNotice, ErrorNotice } from '@/components/research/AsyncNotice';
import { useAsync } from '@/hooks/useAsync';
import { fraction, object, rows, text, utcCutoff } from '@/lib/researchPresentation';
import { stockRadarApi } from '@/services/stockRadarApi';

export default function ResearchPage() {
  return <Suspense fallback={<LoadingNotice />}><ResearchWorkspace /></Suspense>;
}
function ResearchWorkspace() {
  const search = useSearchParams(); const requested = search.get('ticker')?.toUpperCase();
  const universe = useAsync(() => stockRadarApi.stocks(), []);
  const [ticker, setTicker] = useState(requested ?? 'AAPL');
  const [assumed, setAssumed] = useState(false);
  const [cutoff, setCutoff] = useState('2026-12-01T21:30');
  useEffect(() => {
    if (!universe.data?.length) return;
    if (requested && universe.data.some((row) => row.ticker === requested)) setTicker(requested);
    else setTicker((current) => universe.data?.some((row) => row.ticker === current) ? current : universe.data?.[0]?.ticker ?? current);
  }, [universe.data, requested]);
  const state = useAsync(async () => {
    const [prices, technical, fundamentals] = await Promise.allSettled([stockRadarApi.prices(ticker), stockRadarApi.technical(ticker), stockRadarApi.fundamentals(ticker)]);
    if ([prices, technical, fundamentals].every((part) => part.status === 'rejected')) throw new Error(prices.status === 'rejected' && prices.reason instanceof Error ? prices.reason.message : 'Research data unavailable.');
    return { prices: prices.status === 'fulfilled' ? prices.value : null, technical: technical.status === 'fulfilled' ? technical.value : null, fundamentals: fundamentals.status === 'fulfilled' ? fundamentals.value : null,
      warnings: [prices, technical, fundamentals].flatMap((part, index) => part.status === 'rejected' ? [`${['Prices', 'Technical indicators', 'Fundamentals'][index]}: ${part.reason instanceof Error ? part.reason.message : 'Unavailable'}`] : []) };
  }, [ticker]);
  const research = useAsync((signal) => assumed ? stockRadarApi.historicalInputs(ticker, utcCutoff(cutoff), true, signal) : Promise.resolve(null), [ticker, cutoff, assumed]);
  const prices = state.data?.prices?.records ?? []; const facts = state.data?.fundamentals?.records ?? [];
  const latest = prices.at(-1); const technical = state.data?.technical;
  return <>
    <div className="flex flex-wrap items-end justify-between gap-4"><div><h2 className="text-2xl font-bold">{ticker} research</h2><p className="mt-1 text-base text-ink-muted">Stored market and SEC evidence. Descriptive views and cutoff-selected research are shown separately.</p></div>
      <Field label="Select security" htmlFor="ticker" className="!mb-0 w-full sm:w-48"><Select id="ticker" value={ticker} disabled={universe.loading || !universe.data?.length} onChange={(e) => setTicker(e.target.value)}>{!universe.data?.length && <option value={ticker}>{universe.loading ? 'Loading securities…' : 'No stored securities'}</option>}{universe.data?.map((item) => <option key={item.ticker}>{item.ticker}</option>)}</Select></Field>
    </div>
    {universe.error && <ErrorNotice message={universe.error} retry={universe.reload} />}
    {state.loading ? <LoadingNotice>Loading {ticker} observations…</LoadingNotice> : state.error ? <ErrorNotice message={state.error} retry={state.reload} /> : <>
      {state.data?.warnings.map((warning) => <p role="alert" className="my-3 text-base text-amber-700" key={warning}>{warning}</p>)}
      <Section title="Latest stored observation" action={<Tag>{state.data?.prices?.data_label ?? 'Descriptive history'}</Tag>} />
      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        <StatCard label="Close (USD)" value={latest ? `$${latest.close.toFixed(2)}` : 'Unavailable'} sub={latest?.session_date ?? 'No stored price'} />
        <StatCard label="Volume (shares)" value={latest ? latest.volume.toLocaleString() : 'Unavailable'} />
        <StatCard label="Stored observations returned" value={prices.length} sub="Not certified exchange-session coverage" />
        <StatCard label="Canonical PIT status" value={latest?.pit_status ?? 'Unavailable'} sub={latest?.available_at ? `Available ${latest.available_at}` : 'Availability unverified'} />
      </div>
      <Section title="Stored price history" /><HistoricalPriceChart records={prices} />{latest && <Card className="mt-4"><details><summary className="min-h-11 cursor-pointer font-semibold">Inspect latest stored price provenance</summary><pre className="max-h-96 overflow-auto rounded-lg bg-gray-50 p-3 text-xs">{JSON.stringify(latest, null, 2)}</pre></details></Card>}
      <Section title="Descriptive technical indicators" />
      <Card><Tag tone="info">{text(technical?.status)}</Tag><p className="mt-3 text-base text-ink-muted">{text(technical?.reason, `${text(technical?.observed_dates, String(prices.length))} stored observation dates. Unadjusted returns do not establish certified consecutive sessions.`)}</p><div className="mt-3 grid gap-2 sm:grid-cols-2"><p>5-observation return: <b>{fraction(technical?.five_observation_return)}</b></p><p>20-observation return: <b>{fraction(technical?.twenty_observation_return)}</b></p></div></Card>
      <Section title="Descriptive SEC financial observations" />
      {!facts.length ? <Card>{state.data?.fundamentals?.reason ?? 'No financial observations are returned for this security.'}</Card> : <Card className="overflow-x-auto"><table className="w-full border-collapse"><caption className="pb-2 text-left text-xs text-ink-muted">All returned facts retain their original reporting basis and source revision. This table is not a cutoff-selected snapshot.</caption><thead><tr>{['Metric', 'Value and unit', 'Basis', 'Reporting period', 'Filed', 'PIT status', 'Accession'].map((h) => <th scope="col" className={th} key={h}>{h}</th>)}</tr></thead><tbody>{facts.map((row, index) => <tr key={`${row.revision_id}-${row.metric}-${row.period_start}-${row.period_end}-${index}`}><td className={td}>{row.metric}</td><td className={td}>{row.value} {row.unit}</td><td className={td}>{row.period_kind} · {row.fiscal_period ?? '—'}</td><td className={td}>{row.period_start ? `${row.period_start} to ` : 'Instant: '}{row.period_end}</td><td className={td}>{row.filing_date}</td><td className={td}>{row.availability_classification ?? row.pit_status}</td><td className={`${td} font-mono text-xs`}>{row.accession_number}</td></tr>)}</tbody></table></Card>}
    </>}
    <Section title="Cutoff-selected historical research inputs" />
    <Card><label className="flex items-start gap-3 text-sm"><input type="checkbox" checked={assumed} onChange={(e) => setAssumed(e.target.checked)} /><span>Opt into research-assumed historical identity and availability. These annotations are not strict PIT certification.</span></label><Field label="Decision cutoff (UTC)" htmlFor="research-cutoff" className="mt-4 max-w-sm"><Input id="research-cutoff" type="datetime-local" value={cutoff} onChange={(e) => setCutoff(e.target.value)} /></Field>
      <p className="text-base text-ink-muted">The chart above always shows the full returned descriptive series. Only the inputs below are selected at this cutoff.</p>
      {assumed && (research.loading ? <LoadingNotice>Selecting eligible research inputs…</LoadingNotice> : research.error ? <ErrorNotice message={research.error} retry={research.reload} /> : research.data && <div className="mt-4"><Tag tone="warn">{text(research.data.mode, 'HISTORICAL_RESEARCH_ASSUMED_PIT')}</Tag><p className="mt-3 text-base">{text(object(research.data.technical).observations, '0')} eligible price observations · {rows(research.data.financial_facts).length} selected financial observations</p><p className="mt-2 text-base">5-observation return: {fraction(object(research.data.technical).five_observation_return)}</p><ResearchFinancialFacts inputs={research.data} /><details className="mt-3"><summary className="min-h-11 cursor-pointer font-semibold">Inspect source-linked research inputs</summary><pre className="max-h-96 overflow-auto rounded-lg bg-gray-50 p-3 text-xs">{JSON.stringify(research.data, null, 2)}</pre></details></div>)}
    </Card>
  </>;
}
