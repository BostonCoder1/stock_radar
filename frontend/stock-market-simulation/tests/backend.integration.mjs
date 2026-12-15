// Actual unmodified FastAPI responses over a test-only stdio bridge. No TCP server or paid inference.
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import path from 'node:path';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { stockRadarApi } from '../src/services/stockRadarApi.ts';
import { runView, object, rows } from '../src/lib/researchPresentation.ts';
import { ResearchFinancialFacts } from '../src/components/research/ResearchFinancialFacts.tsx';
import { RunResultPanel } from '../src/components/research/RunResultPanel.tsx';
let child; let serial = 0; const pending = new Map(); const originalFetch = globalThis.fetch;
function rpc(message) { return new Promise((resolve, reject) => { const id = ++serial; const timer = setTimeout(() => { pending.delete(id); reject(new Error('Backend verification bridge timed out')); }, 210000); pending.set(id, { resolve, reject, timer }); child.stdin.write(JSON.stringify({ ...message, id }) + '\n'); }); }
before(() => {
  child = spawn(process.env.STOCK_RADAR_TEST_PYTHON ?? 'python3', [path.resolve('tests/api_bridge.py')], { env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' }, stdio: ['pipe', 'pipe', 'pipe'] });
  child.stderr.on('data', (chunk) => process.stderr.write(chunk));
  child.on('error', (error) => { for (const item of pending.values()) { clearTimeout(item.timer); item.reject(error); } pending.clear(); });
  child.on('exit', () => { for (const item of pending.values()) { clearTimeout(item.timer); item.reject(new Error('Backend bridge exited')); } pending.clear(); });
  createInterface({ input: child.stdout }).on('line', (line) => { let message; try { message = JSON.parse(line); } catch { return; } const item = pending.get(message.id); if (item) { clearTimeout(item.timer); pending.delete(message.id); item.resolve(message); } });
  globalThis.fetch = async (url, options) => { if (String(url).startsWith('/research-audits/')) { const { readFile } = await import('node:fs/promises'); return new Response(await readFile(path.resolve('public' + url), 'utf8'), { status: 200 }); } const parsed = new URL(url, 'http://localhost:3000'); const response = await rpc({ method: options.method, path: parsed.pathname.replace(/^\/api\/stock-radar/, '') + parsed.search, ...(options.body ? { json: JSON.parse(options.body) } : {}) }); return new Response(JSON.stringify(response.body), { status: response.status }); };
});
after(() => { globalThis.fetch = originalFetch; child.stdin.end(); child.kill(); });
test('overview, quality and stock readers agree on actual persisted coverage', async () => { const health = await stockRadarApi.health(); assert.equal(health.status, 'ok'); assert.equal(health.database, 'read_only'); const stocks = await stockRadarApi.stocks(); const quality = await stockRadarApi.quality(); assert.equal(stocks.reduce((total, row) => total + row.price_rows, 0), quality.stored_price_count); assert.ok(stocks.some((row) => row.ticker === 'AAPL')); const prices = await stockRadarApi.prices('AAPL'); assert.equal(prices.records.length, stocks.find((row) => row.ticker === 'AAPL').price_rows); assert.ok(prices.records.every((row) => typeof row.close === 'number')); const technical = await stockRadarApi.technical('AAPL'); assert.ok(typeof technical.five_observation_return === 'number'); });
test('fundamental readers retain units and unsupported issuer joins remain explicit', async () => { const aapl = await stockRadarApi.fundamentals('AAPL'); assert.ok(aapl.records.length); assert.ok(aapl.records.every((row) => row.metric && row.unit && row.filing_date)); const missing = await stockRadarApi.fundamentals('AMZN'); assert.equal(missing.status, 'unavailable'); assert.ok(missing.reason); });
for (const arm of ['E1', 'E2', 'E3', 'E4']) test(`controlled ${arm} frontend parsing matches the actual backend result`, async () => { const accepted = await stockRadarApi.startRun({ ticker: 'AAPL', experiment: arm, scenario: 'accept', mode: 'fixture' }); const run = await stockRadarApi.run(accepted.run_id); assert.equal(run.status, 'complete'); const first = object(rows(run.result.executions)[0]); const explanation = object(object(first.decision).explanation); const view = runView(run.result); assert.equal(view.action, explanation.action); const html = renderToStaticMarkup(React.createElement(RunResultPanel, { result: run.result, historical: false, architecture: arm })); assert.ok(html.includes(view.action)); assert.ok(html.includes(view.reason)); assert.equal(view.risk.status, object(object(first.decision).risk).status); });
test('actual Critic challenge is displayed without inventing the feedback', async () => { const accepted = await stockRadarApi.startRun({ ticker: 'AAPL', experiment: 'E4', scenario: 'critic_challenge', mode: 'fixture' }); const run = await stockRadarApi.run(accepted.run_id); const view = runView(run.result); assert.equal(view.action, object(object(rows(run.result.executions)[0]).decision).explanation.action); assert.ok(Object.keys(view.critic).length); assert.equal(view.criticReview.outcome, run.result.executions[0].revision.request.critique.review.outcome); });
test('actual research cutoff excludes future price-source availability', async () => { const cutoff = '2026-12-01T21:30:00Z'; const research = await stockRadarApi.historicalInputs('AAPL', cutoff, true); assert.ok(research.price_sources.length > 20); assert.ok(research.price_sources.every((row) => Date.parse(row.available_at) <= Date.parse(cutoff))); const strict = await stockRadarApi.historicalInputs('AAPL', cutoff, false); assert.equal(strict.price_sources.length, 0); });
test('historical agent result, freeze, risk and scoring map to actual backend fields', async () => { const result = await stockRadarApi.historicalRun({ ticker: 'AAPL', architecture: 'E4', decision_timestamp: '2026-12-01T21:30:00Z', eligibility_policy: 'research', mode: 'scripted' }); const view = runView(result, true); assert.equal(result.status, 'complete'); assert.equal(view.action, result.decision.action); assert.equal(view.risk.status, result.risk.status); assert.equal(view.critic.verdict, result.critic.verdict); assert.equal(view.score.covered, true); assert.match(view.gate, /freeze recorded/); assert.equal(result.evaluation.outcomes_accessed_after_freeze, true); });
test('strict historical evidence produces an actual abstention', async () => { const result = await stockRadarApi.historicalRun({ ticker: 'AAPL', architecture: 'E4', decision_timestamp: '2026-12-01T21:30:00Z', eligibility_policy: 'strict', mode: 'scripted' }); assert.equal(runView(result, true).action, 'ABSTAIN'); assert.equal(result.decision.reason, 'no_eligible_historical_prices'); });
test('empty recorded artifacts remain empty and process-local history returns real runs', async () => { const experiments = await stockRadarApi.experiments(); assert.ok(Array.isArray(experiments)); const history = await stockRadarApi.history(); assert.ok(history.length >= 4); assert.ok(history.every((run) => run.run_id && run.status)); });

test('backend risk veto is displayed as ABSTAIN, never success BUY', async () => {
  const response = await rpc({ method: 'POST', path: '/v1/research/historical-runs', json: { ticker: 'AAPL', architecture: 'E4', decision_timestamp: '2026-12-01T21:30:00Z', eligibility_policy: 'research', mode: 'scripted', quantity: 100000 } });
  assert.equal(response.status, 200); const view = runView(response.body, true);
  assert.equal(view.action, 'ABSTAIN'); assert.equal(response.body.decision.reason, 'risk_veto');
  assert.equal(view.risk.status, 'veto');
});

test('every stored ticker has consistent frontend price, technical and fundamental responses', async () => {
  const stocks = await stockRadarApi.stocks();
  for (const stock of stocks) {
    const price = await stockRadarApi.prices(stock.ticker);
    assert.equal(price.ticker,stock.ticker); assert.equal(price.records.length,stock.price_rows);
    assert.ok(price.records.every((row,index) => row.ticker === stock.ticker && Number.isFinite(row.close) && (index === 0 || row.session_date >= price.records[index-1].session_date)));
    const technical = await stockRadarApi.technical(stock.ticker); assert.equal(technical.ticker,stock.ticker);
    const financial = await stockRadarApi.fundamentals(stock.ticker); assert.equal(financial.ticker,stock.ticker);
    const research = await stockRadarApi.historicalInputs(stock.ticker,'2026-12-01T21:30:00Z',true);
    assert.equal(research.technical.observations,research.price_sources.length);
    assert.ok(research.price_sources.every((source) => Date.parse(source.available_at) <= Date.parse('2026-12-01T21:30:00Z')));
    if (financial.status === 'unavailable') assert.ok(financial.reason); else assert.ok(Array.isArray(financial.records));
  }
});

for (const [ticker,reason] of [['AMZN','missing_eligible_fundamentals'],['SPY','benchmark_not_corporate_decision'],['XOM','no_eligible_historical_prices']]) test(`actual ${ticker} unavailable evidence remains a valid abstention`, async () => {
  const result = await stockRadarApi.historicalRun({ ticker, architecture:'E4', decision_timestamp:'2026-12-01T21:30:00Z', eligibility_policy:'research', mode:'scripted' });
  const view=runView(result,true); assert.equal(result.status,'complete'); assert.equal(view.action,'ABSTAIN'); assert.equal(result.decision.reason,reason); assert.equal(view.score.covered,false); assert.equal(view.score.net_return,null);
});

for (const ticker of ['AAPL','COST','MSFT']) test(`actual ${ticker} cutoff-selected financial values reach rendered table`, async () => {
  const inputs = await stockRadarApi.historicalInputs(ticker,'2026-12-01T21:30:00Z',true);
  assert.ok(inputs.financial_facts.length > 0);
  const html = renderToStaticMarkup(React.createElement(ResearchFinancialFacts,{inputs}));
  const fact = inputs.financial_facts[0];
  assert.ok(html.includes(String(fact.value)));
  assert.ok(html.includes(fact.concept));
  assert.ok(html.includes(fact.period_end));
  assert.ok(html.includes('not certified PIT evidence'));
});
