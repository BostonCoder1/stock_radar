/** Presentation only: financial computation and authorization stay in Python. */
export type JsonObject = Record<string, unknown>;
export const object = (value: unknown): JsonObject => value !== null && typeof value === 'object' && !Array.isArray(value) ? value as JsonObject : {};
export const rows = (value: unknown): unknown[] => Array.isArray(value) ? value : [];
export const text = (value: unknown, fallback = 'Unavailable'): string => typeof value === 'string' || typeof value === 'number' ? String(value) : fallback;
export function fraction(value: unknown): string {
  if ((typeof value !== 'string' && typeof value !== 'number') || typeof value === 'string' && !value.trim()) return 'Unavailable';
  const number = Number(value);
  return Number.isFinite(number) ? `${(number * 100).toFixed(2)}%` : 'Unavailable';
}
export function utcCutoff(value: string): string {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(value)) throw new Error('Choose a valid decision date and time in UTC.');
  const stamp = new Date(`${value}:00Z`);
  if (!Number.isFinite(stamp.getTime()) || stamp.toISOString().slice(0, 16) !== value) throw new Error('Choose a valid decision date and time in UTC.');
  return stamp.toISOString();
}
export function runView(result: unknown, historical = false) {
  const source = object(result);
  const execution = object(rows(source.executions)[0]);
  const decision = historical ? object(source.decision) : object(execution.decision);
  const explanation = object(decision.explanation);
  const gate = object(decision.gate);
  const score = historical ? object(source.evaluation) : object(object(rows(source.scores)[0]).summary);
  const risk = historical ? object(source.risk) : object(decision.risk);
  const critic = historical ? object(source.critic) : object(execution.revision ?? execution.critic);
  const criticReview = historical ? critic : object(object(object(critic.request).critique).review);
  const frozen = historical && rows(object(source.audit).events).some((value) => object(value).stage === 'final_validation_and_freeze');
  const evidence = historical ? rows(decision.findings) : rows(explanation.evidence);
  return {
    action: text(historical ? decision.action : explanation.action, 'No validated action'),
    reason: text(historical ? decision.reason : explanation.primary_reason),
    gate: historical ? frozen ? 'Backend final validation and freeze recorded' : 'No final validation event returned' : text(gate.status, 'Not reported'),
    stop: text(historical ? decision.reason : gate.stop_reason ?? decision.issue, 'Not reported'),
    risk, critic, criticReview, evidence, score,
    handoffs: rows(execution.handoffs), label: text(source.label, 'Unlabeled backend result'),
  };
}
