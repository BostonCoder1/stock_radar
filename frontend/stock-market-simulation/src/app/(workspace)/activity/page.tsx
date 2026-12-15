'use client';
import { useState } from 'react';
import { Card, Section, Tag, td, th } from '@/components/ui/primitives';
import { ErrorNotice, LoadingNotice } from '@/components/research/AsyncNotice';
import { RunResultPanel } from '@/components/research/RunResultPanel';
import { useAsync } from '@/hooks/useAsync';
import { stockRadarApi } from '@/services/stockRadarApi';
export default function ExecutionHistoryPage() {
  const state = useAsync(() => stockRadarApi.history(), []); const [selected, setSelected] = useState('');
  const detail = useAsync(() => selected ? stockRadarApi.run(selected) : Promise.resolve(null), [selected]);
  return <>
    <Section title="Execution history" action={<button type="button" className="min-h-11 underline" onClick={state.reload}>Refresh history</button>} />
    <p className="mb-4 text-base text-ink-muted">Controlled API runs remain in memory for the backend process lifetime. Historical research returns its result directly and is not stored here. The Experiments page shows separately recorded artifacts.</p>
    {state.loading ? <LoadingNotice>Loading process-local execution history…</LoadingNotice> : state.error ? <ErrorNotice message={state.error} retry={state.reload} /> : !state.data?.length ? <Card>No controlled runs are retained in this backend process.</Card> : <Card className="overflow-x-auto"><table className="w-full border-collapse"><caption className="sr-only">Controlled runs retained by the current backend process</caption><thead><tr>{['Run ID', 'Ticker', 'Arm', 'Mode', 'Scenario', 'Status', 'Submitted'].map((h) => <th scope="col" className={th} key={h}>{h}</th>)}</tr></thead><tbody>{state.data.map((run) => <tr key={run.run_id}><td className={`${td} font-mono text-xs`}><button className="min-h-11 underline" onClick={() => setSelected(run.run_id)} aria-label={`Inspect run ${run.run_id}`}>{run.run_id}</button></td><td className={td}>{run.ticker}</td><td className={td}>{run.experiment}</td><td className={td}>{run.mode}</td><td className={td}>{run.scenario}</td><td className={td}><Tag tone={run.status === 'complete' ? 'good' : ['failed', 'incomplete'].includes(run.status) ? 'bad' : 'info'}>{run.status}</Tag></td><td className={td}>{new Date(run.submitted_at).toLocaleString()}</td></tr>)}</tbody></table></Card>}
    {selected && <><Section title="Selected execution" action={<button className="min-h-11 underline" onClick={() => setSelected('')}>Close execution</button>} />{detail.loading ? <LoadingNotice /> : detail.error ? <ErrorNotice message={detail.error} retry={detail.reload} /> : detail.data && <><Card><p>Status: {detail.data.status}</p>{detail.data.error && <p role="alert" className="mt-3 text-rose-600">{detail.data.error}</p>}</Card>{detail.data.result && <RunResultPanel result={detail.data.result} historical={false} architecture={detail.data.experiment} />}</>}</>}
  </>;
}
