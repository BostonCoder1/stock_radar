import { env } from '@/config/env';

export interface StockRecord {
  ticker: string; security_id: string | null; price_rows: number;
  first_session: string | null; last_session: string | null;
  pit_eligible_rows: number; fundamental_rows: number; identity_status: string;
  data_label?: string | null;
}
export interface PriceRecord {
  ticker: string; session_date: string; open: number; high: number; low: number;
  close: number; volume: number; provider: string; pit_status: string;
  available_at: string | null;
  identity_status: string; availability_classification?: string | null;
  data_label?: string | null;
}
export interface FundamentalRecord {
  metric: string; value: string; unit: string; fiscal_year: number | null;
  fiscal_period: string | null; period_kind: string; period_start: string | null;
  period_end: string; filing_date: string; accession_number: string;
  revision_id: string; pit_status: string; available_at: string | null;
  accepted_at?: string | null; valid_from?: string | null; valid_to?: string | null;
  availability_classification?: string | null; data_label?: string | null;
}
export interface AsOfFundamentals {
  ticker: string; issuer_cik?: string; decision_timestamp: string;
  data_label: string; availability_policy?: string; status: string;
  reason?: string | null; period_history: FundamentalRecord[];
  latest_by_metric_and_basis: FundamentalRecord[];
}
export interface QualityReport {
  database_status: string; raw_payload_count: number; stored_price_count: number;
  canonical_price_count: number; unresolved_price_count: number;
  filing_count: number; financial_fact_count: number; pit_eligible_price_count: number;
  pit_unknown_price_count: number; limitations: string[];
  data_mode?: string; data_label?: string | null;
  simulated_pit_eligible_price_count?: number;
}
export interface ExperimentRecord {
  id: string; status: string; scenario?: string;
  source?: string;
  arms: Array<string | null>; actions: Array<string | null>;
  risks: Array<string | null>; gates: Array<string | null>;
  coverage: Array<string | null>; returns: Array<string | null>;
  critic_revisions: Array<number | null>;
}
export interface ResearchRun {
  run_id: string; status: string; ticker: string; experiment: string;
  mode: string; scenario: string; submitted_at: string;
  result?: Record<string, unknown> | null; error?: string | null;
}
export interface RunRequest {
  decision_policy?: 'original' | 'research-v1';
  ticker: string; experiment: 'E1' | 'E2' | 'E3' | 'E4';
  mode: 'fixture' | 'openai' | 'ollama';
  scenario: 'accept' | 'critic_inconclusive' | 'critic_challenge'; model?: string;
}

export interface RequestOptions { signal?: AbortSignal; timeoutMs?: number }

/** Never interpret a failed, non-JSON or timed-out response as empty success. */
export async function request<T>(path: string, body?: unknown, options: RequestOptions = {}): Promise<T> {
  const controller = new AbortController();
  let timedOut = false;
  const cancel = () => controller.abort();
  if (options.signal?.aborted) cancel();
  options.signal?.addEventListener('abort', cancel, { once: true });
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, options.timeoutMs ?? 45000);
  try {
    const response = await fetch(`${env.apiBaseUrl.replace(/\/$/, '')}${path}`, {
      method: body === undefined ? 'GET' : 'POST', cache: 'no-store', credentials: 'omit',
      headers: { Accept: 'application/json', ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }), signal: controller.signal,
    });
    const text = await response.text();
    let payload: unknown;
    try { payload = JSON.parse(text); }
    catch { throw new Error(response.status >= 500 ? `Backend connection unavailable (HTTP ${response.status}). Check the Python server and STOCK_RADAR_API_BASE_URL.` : `The API returned a non-JSON response (${response.status}).`); }
    if (!response.ok) {
      const detail = payload && typeof payload === 'object' && 'detail' in payload ? payload.detail : undefined;
      const message = typeof detail === 'string' ? detail : Array.isArray(detail)
        ? detail.map((item: unknown) => item && typeof item === 'object' && 'msg' in item && typeof item.msg === 'string' ? item.msg : 'Invalid request').join('; ')
        : `API request failed (${response.status}).`;
      throw new Error(message);
    }
    if (payload === null || typeof payload !== 'object') throw new Error('The API returned an unexpected response shape.');
    return payload as T;
  } catch (error) {
    if (timedOut) throw new Error('The API request timed out. Backend execution status may be unknown. Do not assume the run failed or resubmit automatically.');
    if (controller.signal.aborted) throw new Error('Request cancelled.');
    if (error instanceof TypeError) throw new Error('Backend connection unavailable. Start the Python backend and check the upstream API URL in Settings.');
    throw error instanceof Error ? error : new Error('The API is unavailable. Check the backend connection in Settings.');
  } finally {
    clearTimeout(timer); options.signal?.removeEventListener('abort', cancel);
  }
}

export interface HistoricalRunRequest {
  ticker: string; decision_timestamp: string; architecture: RunRequest['experiment'];
  eligibility_policy: 'research' | 'strict'; mode: 'scripted' | 'ollama'; model?: string;
}
export type JsonObject = Record<string, unknown>;

async function collection<T>(path: string): Promise<T[]> {
  const payload = await request<unknown>(path);
  if (!Array.isArray(payload)) throw new Error('The API returned an unexpected collection response.');
  return payload as T[];
}

export const stockRadarApi = {
  health: () => request<{ status: string; database: string }>('/health'),
  stocks: () => collection<StockRecord>('/stocks'),
  prices: (ticker: string) => request<{ ticker: string; source: string; records: PriceRecord[]; limitations: string[]; data_label?: string | null; data_mode?: string }>(`/stocks/${encodeURIComponent(ticker)}/prices`),
  fundamentals: (ticker: string) => request<{ ticker: string; status: string; records?: FundamentalRecord[]; reason?: string; limitations?: string[]; data_label?: string | null }>(`/stocks/${encodeURIComponent(ticker)}/fundamentals`),
  fundamentalsAsOf: (ticker: string, cutoff: string) => request<AsOfFundamentals>(`/stocks/${encodeURIComponent(ticker)}/fundamentals/as-of?decision_timestamp=${encodeURIComponent(cutoff)}`),
  technical: (ticker: string) => request<Record<string, unknown>>(`/stocks/${encodeURIComponent(ticker)}/technical`),
  quality: () => request<QualityReport>('/data-quality'),
  experiments: recordedExperiments,
  experiment: (id: string) => id.startsWith('recorded-openai-') ? recordedArtifact(id) : request<Record<string, unknown>>(`/experiments/${encodeURIComponent(id)}`),
  history: () => collection<ResearchRun>('/history'),
  startRun: (run: RunRequest) => request<{ run_id: string; status: string }>('/research/runs', run),
  historicalInputs: (ticker: string, cutoff: string, allowAssumed: boolean, signal?: AbortSignal) => request<JsonObject>(`/research/history/${encodeURIComponent(ticker)}?decision_timestamp=${encodeURIComponent(cutoff)}&allow_assumed=${allowAssumed}`, undefined, { signal }),
  historicalRun: (body: HistoricalRunRequest) => request<JsonObject>('/research/historical-runs', body, { timeoutMs: 210000 }),
  run: (id: string) => request<ResearchRun>(`/research/runs/${encodeURIComponent(id)}`),
};


async function bundledJson<T>(path: string): Promise<T> {
  const response = await fetch(path, { cache: 'no-store', credentials: 'omit', headers: { Accept: 'application/json' } });
  if (!response.ok) throw new Error(`Recorded evidence unavailable (${response.status}).`);
  return response.json() as Promise<T>;
}

async function recordedExperiments(): Promise<ExperimentRecord[]> {
  let backend: ExperimentRecord[] = [];
  let failure: unknown;
  try { backend = await collection<ExperimentRecord>('/experiments'); } catch (error) { failure = error; }
  try {
    const bundled = await bundledJson<ExperimentRecord[]>('/research-audits/index.json');
    if (!Array.isArray(bundled)) throw new Error('Recorded evidence index is invalid.');
    return [...backend, ...bundled.filter((row) => !backend.some((item) => item.id === row.id))];
  } catch (error) {
    if (failure) throw failure;
    if (backend.length) return backend;
    throw error;
  }
}

async function recordedArtifact(id: string): Promise<Record<string, unknown>> {
  const allowed = ['E1_baseline', 'E2_generalist', 'E3_multi_agent', 'E4_critic', 'E4_challenge', 'E4_portfolio_trim'];
  const stem = id.slice('recorded-openai-'.length);
  if (!allowed.includes(stem)) throw new Error('Unknown recorded artifact.');
  return bundledJson<Record<string, unknown>>(`/research-audits/${stem}.json`);
}
