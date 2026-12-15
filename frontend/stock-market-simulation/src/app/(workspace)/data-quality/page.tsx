'use client';
import { Card, Section, StatCard, Tag } from '@/components/ui/primitives';
import { LoadingNotice, ErrorNotice } from '@/components/research/AsyncNotice';
import { useAsync } from '@/hooks/useAsync';
import { stockRadarApi } from '@/services/stockRadarApi';
export default function DataQualityPage() {
  const state = useAsync(() => stockRadarApi.quality(), []);
  if (state.loading) return <LoadingNotice>Loading read-only database quality summary…</LoadingNotice>;
  if (state.error || !state.data) return <ErrorNotice message={state.error ?? 'Quality report unavailable.'} retry={state.reload} />;
  const report = state.data;
  return <>
    <Section title="Stored data quality" action={<Tag tone="info">{report.database_status}</Tag>} />
    <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
      <StatCard label="Stored price observations" value={report.stored_price_count} /><StatCard label="Immutable raw payloads" value={report.raw_payload_count} />
      <StatCard label="Canonical price rows" value={report.canonical_price_count} /><StatCard label="Stored rows with unresolved identity" value={report.unresolved_price_count} />
      <StatCard label="SEC filings" value={report.filing_count} /><StatCard label="Financial facts" value={report.financial_fact_count} />
      <StatCard label="Strict PIT-eligible prices" value={report.pit_eligible_price_count} /><StatCard label="Canonical PIT-unknown prices" value={report.pit_unknown_price_count} />
    </div><Card className="mt-4 text-sm text-ink-muted">These are the backend&apos;s canonical classifications. Research-assumed identity and availability are separate metadata; they do not increase the strict eligibility count. Inspect cutoff-selected inputs on Stock Research or select an explicit historical policy in Agent Analysis.</Card>
    <Section title="Backend-reported limitations" /><Card><ul className="list-disc space-y-2 pl-5 text-sm text-ink-muted">{report.limitations.map((item) => <li key={item}>{item}</li>)}</ul></Card>
  </>;
}
