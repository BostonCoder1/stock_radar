'use client';
import { useState } from 'react';
import { Card, Input, Section, Tag, td, th } from '@/components/ui/primitives';
import { LoadingNotice, ErrorNotice } from '@/components/research/AsyncNotice';
import { useAsync } from '@/hooks/useAsync';
import { fraction } from '@/lib/researchPresentation';
import { stockRadarApi } from '@/services/stockRadarApi';

export default function ExperimentsPage() {
  const state = useAsync(() => stockRadarApi.experiments(), []);
  const [query, setQuery] = useState(''); const [selected, setSelected] = useState('');
  const artifact = useAsync(() => selected ? stockRadarApi.experiment(selected) : Promise.resolve(null), [selected]);
  const records = state.data?.filter((row) => `${row.id} ${row.scenario ?? ''} ${row.status}`.toLowerCase().includes(query.toLowerCase())) ?? [];
  return <>
    <Section title="Recorded experiments" action={<Tag>Recorded synthetic evaluations</Tag>} />
    <p className="mb-4 text-base text-ink-muted">These are recorded evaluations, not historical investment performance. Entries prefixed recorded-openai are bundled authentic audits: E1 is deterministic; E2–E4 contain recorded hosted inference. Other entries come from the backend. New runs are started separately in Agent Analysis.</p>
    <label htmlFor="artifact-search" className="mb-2 block text-sm font-medium">Filter recorded artifacts</label><Input id="artifact-search" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Artifact, scenario or status" className="mb-4 max-w-lg" />
    {state.loading ? <LoadingNotice>Loading recorded experiments…</LoadingNotice> : state.error ? <ErrorNotice message={state.error} retry={state.reload} /> : !records.length ? <Card>{state.data?.length ? 'No recorded artifacts match this filter.' : 'No recorded evaluation artifacts are available from this backend. Run a controlled scenario in Agent Analysis; newly executed runs appear in Execution History.'}</Card> : <Card className="overflow-x-auto"><table className="w-full border-collapse"><caption className="sr-only">Recorded artifacts and backend-reported evaluation results, labeled by experiment arm</caption><thead><tr>{['Artifact', 'Status', 'Scenario', 'Actions', 'Risk', 'Gate', 'Coverage', 'Simulated return', 'Critic revisions'].map((h) => <th scope="col" className={th} key={h}>{h}</th>)}</tr></thead><tbody>{records.map((row) => <tr key={row.id}><td className={td}><button type="button" className="min-h-11 font-semibold underline" onClick={() => setSelected(row.id)}>{row.id}</button></td><td className={td}>{row.status}</td><td className={td}>{row.scenario ?? 'Not specified'}</td>{[row.actions, row.risks, row.gates].map((values, i) => <td className={td} key={i}>{row.arms.map((arm, index) => `${arm ?? 'Unspecified arm'}: ${values[index] ?? 'Unavailable'}`).join(' · ') || 'Unavailable'}</td>)}<td className={td}>{row.arms.map((arm, index) => `${arm ?? 'Unspecified arm'}: ${fraction(row.coverage[index])}`).join(' · ')}</td><td className={td}>{row.arms.map((arm, index) => `${arm ?? 'Unspecified arm'}: ${fraction(row.returns[index])}`).join(' · ')}</td><td className={td}>{row.arms.map((arm, index) => `${arm ?? 'Unspecified arm'}: ${row.critic_revisions[index] ?? 'Unavailable'}`).join(' · ')}</td></tr>)}</tbody></table></Card>}
    {selected && <><Section title={`Recorded artifact: ${selected}`} action={<button className="min-h-11 underline" onClick={() => setSelected('')}>Close artifact</button>} />{artifact.loading ? <LoadingNotice /> : artifact.error ? <ErrorNotice message={artifact.error} retry={artifact.reload} /> : <Card><pre className="max-h-[520px] overflow-auto text-xs">{JSON.stringify(artifact.data, null, 2)}</pre></Card>}</>}
  </>;
}
