import { env } from '@/config/env';

export type BotState = 'DISABLED' | 'READY' | 'RUNNING' | 'PAUSED' | 'STOPPING' | 'STOPPED' | 'KILLED' | 'ERROR';
export interface BotConfig {
  tickers: string[]; portfolio: string; capital: string; max_position: string; max_exposure: string;
  max_daily_loss: string; max_order: string; max_daily_trades: number; max_positions: number;
  quantity: number; interval_seconds: number; max_cycles: number; architecture: 'E1' | 'E2' | 'E3' | 'E4';
  decision_policy: 'historical-research-v1'; model_mode: 'scripted' | 'ollama'; model: string | null;
  max_model_calls: number; mode: 'controlled' | 'historical' | 'paper'; expires_at: string;
  max_data_age_seconds: number; session_start_utc: string; session_end_utc: string; weekdays: number[];
  replay_start: string | null; replay_end: string | null; fee: string; slippage: string;
}
export interface Position { quantity: number; average_cost: string; mark: string; mark_at: string }
export interface PaperPortfolio {
  name: string; starting_capital: string; cash: string; positions: Record<string, Position>;
  realized_pnl: string; fees: string; day_start_nav: string; day: string;
}
export interface BotStatus {
  state: BotState; authorized: boolean; config: BotConfig | null; portfolio: PaperPortfolio | null;
  cycles: number; model_calls: number; daily_trades: number; reason: string;
  last_execution: string | null; next_execution: string | null;
  kill: { timestamp: string; reason: string } | null; inflight: string | null;
}
export interface PaperOrder {
  id: string; timestamp: string; ticker: string; action: string; quantity: number; price: string;
  fee: string; slippage_cost: string; status: string; decision_reference: string; mode: string;
}
export interface Activity {
  event: string; timestamp: string; reason?: string;
  proposal?: { ticker: string; action: string; reason: string; risk_passed: boolean; audit: Record<string, unknown> };
  result?: { status: string; action?: string; id?: string };
}

/** Capability stays in component memory. No localStorage, URL, or provider API key. */
export async function tradingRequest<T>(token: string, path: string, method = 'GET', body?: unknown): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 12000);
  try {
    const response = await fetch(`${env.apiBaseUrl.replace(/\/$/, '')}/trading${path}`, {
      method, cache: 'no-store', credentials: 'omit', signal: controller.signal,
      headers: { Accept: 'application/json', Authorization: `Bearer ${token}`, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    let value: unknown;
    try { value = await response.json(); }
    catch { throw new Error(`Trading backend returned HTTP ${response.status}; status is unconfirmed.`); }
    if (!response.ok) {
      const detail = value && typeof value === 'object' && 'detail' in value ? (value as { detail: unknown }).detail : null;
      throw new Error(typeof detail === 'string' ? detail : `Configuration or request rejected (HTTP ${response.status}).`);
    }
    return value as T;
  } catch (error) {
    if (error instanceof Error && error.name === 'AbortError') throw new Error('Backend acknowledgement timed out. Execution status is UNKNOWN. Use make bot-kill locally if needed.');
    throw error;
  } finally { clearTimeout(timer); }
}
