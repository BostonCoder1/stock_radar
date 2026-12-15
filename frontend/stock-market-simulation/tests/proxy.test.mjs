import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { stockRadarApi, request } from '../src/services/stockRadarApi.ts';

test('same-origin proxy preserves the backend v1 contract', async () => {
  const { default: config } = await import('../next.config.mjs');
  const rules = await config.rewrites();
  assert.equal(rules[0].source, '/api/stock-radar/v1/:path*');
  assert.equal(rules[0].destination, 'http://127.0.0.1:8000/v1/:path*');
});

test('connection failure gives an actionable error without mock data', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => { throw new TypeError('Failed to fetch'); });
  await assert.rejects(request('/health'), /Backend connection unavailable/);
});

test('recorded audits remain accessible when backend evidence list is empty', async (t) => {
  t.mock.method(globalThis, 'fetch', async (url) => {
    if (String(url).endsWith('/experiments')) return new Response('[]');
    return new Response(await readFile(new URL('../public' + url, import.meta.url), 'utf8'));
  });
  const records = await stockRadarApi.experiments();
  assert.equal(records.length, 6);
  assert.ok(records.every((row) => row.source === 'bundled_recorded_audit'));
  for (const record of records) {
    const artifact = await stockRadarApi.experiment(record.id);
    assert.equal(record.actions[0], artifact.execution.executions[0].decision.explanation.action);
    const stem = record.id.replace('recorded-openai-', '');
    const original = await readFile(new URL('../../../docs/final_project/openai/' + stem + '.json', import.meta.url));
    const bundled = await readFile(new URL('../public/research-audits/' + stem + '.json', import.meta.url));
    assert.deepEqual(bundled, original);
  }
});

test('recorded artifact identifiers cannot select arbitrary files', async () => {
  await assert.rejects(stockRadarApi.experiment('recorded-openai-../../.env'), /Unknown recorded artifact/);
});
