'use client';
import { Card, Section, Tag } from '@/components/ui/primitives';
import { LoadingNotice, ErrorNotice } from '@/components/research/AsyncNotice';
import { useAsync } from '@/hooks/useAsync';
import { env } from '@/config/env';
import { stockRadarApi } from '@/services/stockRadarApi';
export default function SettingsPage() {
  const state = useAsync(() => stockRadarApi.health(), []);
  return <>
    <Section title="Backend connection" action={<Tag tone={state.data?.status === 'ok' ? 'good' : state.error ? 'bad' : 'warn'}>{state.data?.status ?? (state.error ? 'Disconnected' : 'Checking')}</Tag>} />
    {state.loading && <LoadingNotice>Checking the configured backend…</LoadingNotice>}{state.error && <ErrorNotice message={state.error} retry={state.reload} />}
    <div className="mt-4 grid gap-4 lg:grid-cols-2"><Card title="API connection"><p className="text-base">Browser API URL: <code>{env.apiBaseUrl}</code></p><p className="mt-2 text-base">Database mode: {state.data?.database ?? 'Not reported'}</p><p className="mt-2 text-base text-ink-muted">The same-origin /api/stock-radar/v1 path is forwarded by Next.js to STOCK_RADAR_API_BASE_URL (default http://127.0.0.1:8000/v1). Restart Next.js after changing environment settings. A healthy API can still report an unavailable private database. Controlled fixtures do not require it.</p></Card>
      <Card title="Execution and evidence modes"><p className="text-base text-ink-muted">E1 is deterministic. Fixture mode is scripted and offline. Optional OpenAI and Ollama inference starts only after an explicit run request with a compatible model identifier. Credentials remain on the Python backend.</p><p className="mt-3 text-base text-ink-muted">Controlled synthetic scenarios use fixed AAPL inputs. Historical research uses stored observations with either strict verified-only selection or explicit research-assumed PIT. Missing or ineligible evidence may produce a valid abstention.</p></Card></div>
  </>;
}
