'use client';
import Link from 'next/link';
import { Card, Section, StatCard, Tag, td, th } from '@/components/ui/primitives';
import { LoadingNotice, ErrorNotice } from '@/components/research/AsyncNotice';
import { useAsync } from '@/hooks/useAsync';
import { stockRadarApi } from '@/services/stockRadarApi';

export default function OverviewPage() {
  const state = useAsync(async () => {
    const [stocks, quality] = await Promise.all([stockRadarApi.stocks(), stockRadarApi.quality()]);
    return { stocks, quality };
  }, []);
  if (state.loading) return <LoadingNotice>Loading research data coverage…</LoadingNotice>;
  if (state.error || !state.data) return <ErrorNotice message={state.error ?? 'Coverage unavailable.'} retry={state.reload} />;
  const { stocks, quality } = state.data;
  return <>
    <Section title="Research data overview" action={<Tag tone="info">{quality.data_label ?? 'Read-only stored observations'}</Tag>} />
    <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
      <StatCard label="Stored securities" value={stocks.length} />
      <StatCard label="Stored price rows" value={quality.stored_price_count} />
      <StatCard label="Financial facts" value={quality.financial_fact_count} />
      <StatCard label="Strict PIT-eligible prices" value={quality.pit_eligible_price_count} sub="Research assumptions do not certify evidence" />
    </div>
    <Section title="Available securities" />
    {!stocks.length ? <Card>No stored securities are available. Controlled agent scenarios remain independent of private data.</Card> : <Card className="overflow-x-auto" >
      <table className="w-full border-collapse"><caption className="sr-only">Stored securities, date coverage, identity and strict eligibility</caption><thead><tr>{['Ticker', 'Stored rows', 'Coverage dates', 'Strict PIT-eligible rows', 'Canonical identity', 'Research'].map((h) => <th scope="col" className={th} key={h}>{h}</th>)}</tr></thead>
        <tbody>{stocks.map((stock) => <tr key={stock.ticker}><td className={`${td} font-bold`}>{stock.ticker}</td><td className={td}>{stock.price_rows}</td><td className={td}>{stock.first_session ?? '—'} to {stock.last_session ?? '—'}</td><td className={td}>{stock.pit_eligible_rows}</td><td className={td}>{stock.identity_status}</td><td className={td}><Link className="inline-flex min-h-11 items-center font-semibold underline" href={`/research?ticker=${stock.ticker}`} aria-label={`Inspect ${stock.ticker} research`}>Inspect</Link></td></tr>)}</tbody>
      </table>
    </Card>}
    <Section title="Data limitations" />
    <Card><ul className="list-disc space-y-2 pl-5 text-sm text-ink-muted">{quality.limitations.map((item) => <li key={item}>{item}</li>)}</ul></Card>
  </>;
}
