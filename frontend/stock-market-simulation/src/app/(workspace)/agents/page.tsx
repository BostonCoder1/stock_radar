'use client';
import { hostedDemo } from '@/config/env';
import { useEffect, useState } from 'react';
import { Button, Card, Field, Input, Section, Select, Tag } from '@/components/ui/primitives';
import { ErrorNotice } from '@/components/research/AsyncNotice';
import { RunResultPanel } from '@/components/research/RunResultPanel';
import { useAsync } from '@/hooks/useAsync';
import { object, text, utcCutoff } from '@/lib/researchPresentation';
import { stockRadarApi, type JsonObject, type ResearchRun, type RunRequest } from '@/services/stockRadarApi';

export default function AgentAnalysisPage() {
  const [workflow, setWorkflow] = useState<'controlled' | 'historical'>('controlled');
  const [form, setForm] = useState<RunRequest>({ ticker: 'AAPL', experiment: 'E3', mode: 'fixture', scenario: 'accept' });
  const [ticker, setTicker] = useState('AAPL'); const [cutoff, setCutoff] = useState('2026-12-01T21:30');
  const [policy, setPolicy] = useState<'strict' | 'research'>('strict'); const [allowAssumed, setAllowAssumed] = useState(false);
  const [run, setRun] = useState<ResearchRun | null>(null); const [runId, setRunId] = useState<string | null>(null);
  const [historical, setHistorical] = useState<JsonObject | null>(null); const [busy, setBusy] = useState(false);
  const [polling, setPolling] = useState(false); const [error, setError] = useState<string | null>(null); const [retry, setRetry] = useState(0);
  const universe = useAsync(() => workflow === 'historical' ? stockRadarApi.stocks() : Promise.resolve([]), [workflow]);
  useEffect(() => {
    if (!runId) return;
    let active = true; let timer: ReturnType<typeof setTimeout>; const started = Date.now();
    setPolling(true);
    const poll = async () => {
      try {
        const next = await stockRadarApi.run(runId); if (!active) return;
        setRun(next);
        if (['queued', 'running'].includes(next.status)) {
          if (Date.now() - started > 210000) { setError('Status polling timed out. The backend run may still exist; retry its status or inspect Execution History before starting another run.'); setPolling(false); return; }
          timer = setTimeout(() => void poll(), 1000);
        } else setPolling(false);
      } catch (cause) { if (active) { setError(cause instanceof Error ? cause.message : 'Run status unavailable.'); setPolling(false); } }
    };
    void poll(); return () => { active = false; clearTimeout(timer); };
  }, [runId, retry]);
  const resetResult = () => { setRun(null); setHistorical(null); setRunId(null); setPolling(false); setError(null); };
  const update = (key: keyof RunRequest, value: string) => {
    resetResult(); setForm((current) => {
      if (key === 'experiment') return { ...current, experiment: value as RunRequest['experiment'], decision_policy: value === 'E1' || value === 'E2' ? 'original' : current.decision_policy, scenario: value === 'E4' ? current.scenario : 'accept', mode: value === 'E1' ? 'fixture' : current.mode, model: value === 'E1' ? undefined : current.model };
      if (key === 'mode') return { ...current, mode: value as RunRequest['mode'], model: undefined };
      return { ...current, [key]: value };
    });
  };
  const start = async () => {
    setBusy(true); resetResult();
    try {
      if (workflow === 'historical') {
        const response = await stockRadarApi.historicalRun({ ticker, decision_timestamp: utcCutoff(cutoff), architecture: form.experiment, eligibility_policy: policy, mode: form.mode === 'ollama' ? 'ollama' : 'scripted', ...(form.model ? { model: form.model } : {}) });
        setHistorical(response);
      } else {
        const accepted = await stockRadarApi.startRun({ ...form, ticker: 'AAPL' });
        if ('result' in accepted) setRun(accepted as ResearchRun);
        else setRunId(accepted.run_id);
      }
    } catch (cause) { setError(cause instanceof Error ? cause.message : 'Execution could not start.'); }
    finally { setBusy(false); }
  };
  const running = busy || polling || !!runId && !error && (!run || ['queued', 'running'].includes(run.status));
  const requiresModel = form.mode !== 'fixture';
  const unavailable = workflow === 'historical' && (universe.loading || !universe.data?.some((stock) => stock.ticker === ticker) || policy === 'research' && !allowAssumed);
  const result = workflow === 'historical' ? historical : run?.result;
  const status = workflow === 'historical' ? historical?.status : run?.status;
  return <>
    <Card title="Run a Stock Radar workflow"><fieldset disabled={running} className="min-w-0"><legend className="sr-only">Workflow configuration</legend>
      <Field label="Evidence workflow" htmlFor="workflow"><Select id="workflow" disabled={hostedDemo} value={workflow} onChange={(e) => { resetResult(); setWorkflow(e.target.value as typeof workflow); setForm((current) => ({ ...current, mode: 'fixture', model: undefined })); }}><option value="controlled">Controlled synthetic scenario</option><option value="historical">Historical research with stored observations</option></Select></Field>
      <p className="mb-4 text-base text-ink-muted">{workflow === 'controlled' ? 'These fixed AAPL fixture inputs are independent of the stock selected on the Research page. Fixture inference is scripted; E1 remains deterministic. No private database is required.' : 'The backend selects actual stored observations at the UTC cutoff. Strict mode may abstain. Research-assumed PIT requires explicit opt-in and never upgrades strict certification. Historical runs are returned directly and are not saved in process-local Execution History.'}</p>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <Field label={workflow === 'controlled' ? 'Fixed scenario security' : 'Stored security'} htmlFor="run-ticker"><Select id="run-ticker" disabled={workflow === 'controlled' || universe.loading || !universe.data?.length} value={workflow === 'controlled' ? 'AAPL' : ticker} onChange={(e) => { resetResult(); setTicker(e.target.value); }}>{workflow === 'controlled' ? <option>AAPL</option> : !universe.data?.length ? <option value={ticker}>{universe.loading ? 'Loading…' : 'No stored securities'}</option> : universe.data.map((stock) => <option key={stock.ticker}>{stock.ticker}</option>)}</Select></Field>
        <Field label="Architecture" htmlFor="run-arm"><Select id="run-arm" value={form.experiment} onChange={(e) => update('experiment', e.target.value)}>{['E1', 'E2', 'E3', 'E4'].map((arm) => <option key={arm}>{arm}</option>)}</Select></Field>
        {workflow === 'controlled' ? <Field label="Scenario" htmlFor="run-scenario"><Select id="run-scenario" value={form.scenario} onChange={(e) => update('scenario', e.target.value)}><option value="accept">Acceptance</option>{form.experiment === 'E4' && <>{form.decision_policy !== 'research-v1' && <option value="critic_inconclusive">Critic review: inconclusive</option>}<option value="critic_challenge">Critic challenge and revision</option></>}</Select></Field> : <Field label="Decision cutoff (UTC)" htmlFor="run-cutoff"><Input id="run-cutoff" type="datetime-local" value={cutoff} onChange={(e) => { resetResult(); setCutoff(e.target.value); }} /></Field>}
        {workflow === 'controlled' && ['E3', 'E4'].includes(form.experiment) && <Field label="Decision policy" htmlFor="decision-policy"><Select id="decision-policy" value={form.decision_policy ?? 'original'} onChange={(e) => { update('decision_policy', e.target.value); update('scenario', 'accept'); }}><option value="original">Original benchmark</option><option value="research-v1">Evidence-balanced research v1</option></Select></Field>}
        <Field label="Inference mode" htmlFor="run-mode"><Select id="run-mode" value={form.mode} disabled={hostedDemo || form.experiment === 'E1'} onChange={(e) => update('mode', e.target.value)}><option value="fixture">{form.experiment === 'E1' ? 'Deterministic Python' : workflow === 'historical' ? 'Scripted interpretation (offline)' : 'Scripted fixture (offline)'}</option>{form.experiment !== 'E1' && <><option value="ollama">Local Ollama model</option>{workflow === 'controlled' && <option value="openai">Hosted OpenAI model (may incur charges)</option>}</>}</Select></Field>
        {requiresModel && <Field label={form.mode === 'openai' ? 'Compatible GPT model identifier' : 'Installed Ollama model tag'} htmlFor="run-model"><Input id="run-model" value={form.model ?? ''} onChange={(e) => update('model', e.target.value)} autoComplete="off" /></Field>}
        {workflow === 'historical' && <Field label="Evidence policy" htmlFor="run-policy"><Select id="run-policy" value={policy} onChange={(e) => { resetResult(); setPolicy(e.target.value as typeof policy); }}><option value="strict">Strict verified evidence only</option><option value="research">Verified or research-assumed PIT</option></Select></Field>}
      </div>
      {workflow === 'historical' && policy === 'research' && <label className="my-4 flex items-start gap-3 text-sm"><input type="checkbox" checked={allowAssumed} onChange={(e) => { resetResult(); setAllowAssumed(e.target.checked); }} /><span>I understand this run uses declared historical identity and availability assumptions, labeled HISTORICAL_RESEARCH_ASSUMED_PIT.</span></label>}
      {form.mode === 'openai' && <p className="my-3 text-base text-amber-700">Starting this hosted-model run can incur provider charges. Credentials must be configured on the backend; never paste API keys here.</p>}
      <Button disabled={running || !!unavailable || requiresModel && !form.model?.trim()} onClick={() => void start()}>{running ? 'Execution in progress…' : 'Run analysis'}</Button>
    </fieldset></Card>
    {workflow === 'historical' && universe.error && <ErrorNotice message={universe.error} retry={universe.reload} />}
    {error && <ErrorNotice message={error} retry={runId ? () => { setError(null); setRetry((value) => value + 1); } : undefined} />}
    {(running || runId || historical) && <><Section title="Execution status" action={<Tag tone={status === 'complete' ? 'good' : status === 'failed' || status === 'incomplete' ? 'bad' : 'info'}>{text(status, running ? 'Awaiting backend status' : 'Status unknown')}</Tag>} /><Card><p role="status" aria-live="polite">{runId ? `Run ${runId}` : workflow === 'historical' ? `Historical ${ticker} · ${form.experiment}` : 'Submitting controlled run…'}</p>{run?.error && <p role="alert" className="mt-2 text-rose-600">{run.error}</p>}{historical && typeof object(historical.error).message === 'string' && <p role="alert">{text(object(historical.error).message)}</p>}</Card></>}
    {workflow === 'controlled' && form.decision_policy === 'research-v1' && <p className="my-3 text-base text-ink-muted">Policy: evidence-balanced-research-v1. Synthetic evidence; live models choose their own actions. A challenge scenario does not guarantee Critic intervention.</p>}
    {result && <RunResultPanel result={result} historical={workflow === 'historical'} architecture={form.experiment} />}
  </>;
}
