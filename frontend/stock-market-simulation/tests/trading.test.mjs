import test from 'node:test';
import assert from 'node:assert/strict';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { tradingRequest } from '../src/services/tradingApi.ts';
import AutonomousTradingPage from '../src/app/(workspace)/autonomous-trading/page.tsx';

test('bot controls use authenticated same-origin requests without cookie credentials', async t => {
  const calls=[];
  t.mock.method(globalThis,'fetch',async(url,options)=>{ calls.push({url,options});return new Response(JSON.stringify({state:'KILLED'})); });
  const result=await tradingRequest('local-test-capability','/kill','POST',{reason:'test'});
  assert.equal(result.state,'KILLED');
  assert.equal(calls[0].url,'/api/stock-radar/v1/trading/kill');
  assert.equal(calls[0].options.headers.Authorization,'Bearer local-test-capability');
  assert.equal(calls[0].options.credentials,'omit');
  assert.equal(calls[0].options.cache,'no-store');
});
test('backend rejection never becomes a successful shutdown',async t=>{
  t.mock.method(globalThis,'fetch',async()=>new Response(JSON.stringify({detail:'Invalid paper-trading control token'}),{status:403}));
  await assert.rejects(tradingRequest('invalid','/kill','POST',{}),/Invalid paper-trading/);
});
test('non-JSON backend outage leaves status unconfirmed',async t=>{
  t.mock.method(globalThis,'fetch',async()=>new Response('Unavailable',{status:502}));
  await assert.rejects(tradingRequest('test','/status'),/unconfirmed/);
});
test('initial page is disabled, paper-labeled, and exposes an accessible emergency control',()=>{
  const html=renderToStaticMarkup(React.createElement(AutonomousTradingPage));
  assert.match(html,/PAPER TRADING/);
  assert.match(html,/EMERGENCY KILL SWITCH/);
  assert.match(html,/UNCONFIRMED/);
  assert.match(html,/type="password"/);
  assert.match(html,/No simulated orders/);
  assert.doesNotMatch(html,/Backend confirmed KILLED/);
  assert.match(html,/No production financial settings are preselected/);
});
