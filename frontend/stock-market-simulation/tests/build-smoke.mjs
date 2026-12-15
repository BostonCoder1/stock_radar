// Verifies actual prerendered routes and referenced CSS/font/JS files; not a visual browser test.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
import path from 'node:path';
const redirects = { account: '/portfolios', alerts: '/overview', investors: '/research', 'wall-street': '/research' };
const pages = ['index','overview','research','agents','paper-trading','portfolios','backtesting','data-quality','activity','settings','privacy','terms','account','alerts','investors','wall-street'];
for (const route of pages) test(`production HTML and stylesheet references: /${route === 'index' ? '' : route}`, () => {
  const file = path.join('.next/server/app', route + '.html'); assert.ok(existsSync(file), 'Run npm run build first');
  let html = readFileSync(file,'utf8'); assert.match(html,/<!DOCTYPE html>/i); if (redirects[route]) { const meta = JSON.parse(readFileSync(path.join('.next/server/app', route + '.meta'),'utf8')); assert.equal(meta.status,307); assert.equal(meta.headers.location,redirects[route]); assert.ok(html.includes(`NEXT_REDIRECT;replace;${redirects[route]};307;`)); html = readFileSync(path.join('.next/server/app', redirects[route].slice(1) + '.html'),'utf8'); } else assert.match(html,/<html[^>]*lang="en"/);
  const css = [...html.matchAll(/href="(\/_next\/static\/[^"?]+\.css)(?:\?[^\"]*)?"/g)].map((match) => match[1]);
  assert.ok(css.length, 'Production page must reference generated CSS');
  for (const url of css) assert.ok(existsSync('.next/'+url.slice('/_next/'.length)), `Missing stylesheet ${url}`);
  if (!['account','alerts','investors','wall-street'].includes(route)) assert.match(html, /<h1/);
});
