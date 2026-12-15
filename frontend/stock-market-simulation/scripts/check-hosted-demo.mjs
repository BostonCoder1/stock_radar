// Run only against the project's public synthetic demo. No provider keys.
import assert from 'node:assert/strict';

const base = process.env.STOCK_RADAR_API_BASE_URL;
assert.equal(base, 'https://stock-radar-api-one.vercel.app/v1');
let token;
async function send(path, body, method = 'POST') {
  const response = await fetch(base + path, {
    method, redirect: 'error', signal: AbortSignal.timeout(40000),
    headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: 'Bearer ' + token } : {}) },
    body: JSON.stringify(body),
  });
  assert.ok(response.ok, path + ' HTTP ' + response.status);
  return response.json();
}

const run = await send('/research/runs', { ticker: 'AAPL', experiment: 'E3', mode: 'fixture' });
assert.equal(run.status, 'complete');
assert.ok(run.result);
console.log('Offline E3 workflow completed');
token = (await send('/trading/session')).token;
assert.ok(token);
const review = await send('/trading/config', {
  mode: 'controlled', tickers: ['DEMO'], portfolio: 'Temporary smoke test', capital: '10000',
  max_position: '0.20', max_exposure: '0.50', max_daily_loss: '0.05', max_order: '500',
  max_daily_trades: 3, max_positions: 1, quantity: 1, interval_seconds: 5, max_cycles: 2,
  architecture: 'E4', decision_policy: 'historical-research-v1', model_mode: 'scripted',
  max_model_calls: 20, expires_at: new Date(Date.now() + 600000).toISOString(),
  max_data_age_seconds: 604800, session_start_utc: '00:00:00', session_end_utc: '23:59:59',
  weekdays: [0,1,2,3,4,5,6], fee: '1', slippage: '0.001',
}, 'PUT');
await send('/trading/start', { review_nonce: review.review_nonce, confirmed: true });
try {
  const tick = await send('/trading/tick');
  assert.equal(tick.status.cycles, 1);
  assert.equal(tick.orders.length, 1);
} finally {
  assert.equal((await send('/trading/kill')).state, 'KILLED');
}
console.log('Synthetic session, virtual order and kill switch passed');
