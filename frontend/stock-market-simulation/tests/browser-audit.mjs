/** Optional real-browser audit. Requires local servers and a separately installed Playwright. */
import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
const output = path.resolve(process.env.FRONTEND_AUDIT_OUTPUT ?? '.audit-artifacts/browser');
await mkdir(output, { recursive: true });
let engines;
try { engines = await import('playwright'); }
catch {
  const report = { status: 'BLOCKED', reason: 'Playwright is not installed. See README browser-test setup.', viewportsTested: [], screenshots: [] };
  await writeFile(path.join(output, 'report.json'), JSON.stringify(report, null, 2));
  console.error('BLOCKED: Playwright is unavailable; no browser checks or screenshots were executed.');
  process.exit(2);
}
const origin = process.env.FRONTEND_AUDIT_URL ?? 'http://localhost:3000';
const pages = ['/', '/overview', '/research', '/agents', '/paper-trading', '/portfolios', '/backtesting', '/data-quality', '/activity', '/settings', '/privacy', '/terms', '/account', '/alerts', '/investors', '/wall-street'];
const sizes = [[320,568],[375,812],[390,844],[414,896],[768,1024],[1024,768],[1280,720],[1440,900],[1920,1080],[2560,1440]];
const redirects = { '/account': '/portfolios', '/alerts': '/overview', '/investors': '/research', '/wall-street': '/research' };
const results = []; let blocked = false; let failed = false;
for (const engine of (process.env.FRONTEND_AUDIT_BROWSERS ?? 'chromium,firefox,webkit').split(',')) {
  let browser;
  try { browser = await engines[engine].launch({ headless: true }); }
  catch (error) { blocked = true; results.push({ engine, status: 'BLOCKED', reason: error.message }); continue; }
  try {
    const context = await browser.newContext();
    const page = await context.newPage(); let exceptions = []; let apiFailures = []; let consoleErrors = [];
    page.on('pageerror', (error) => exceptions.push(error.message));
    page.on('console', (message) => { if (message.type() === 'error') consoleErrors.push(message.text()); });
    page.on('requestfailed', (request) => { if (request.url().includes('/v1/')) apiFailures.push({ url: request.url(), error: request.failure()?.errorText }); });
    page.on('response', (response) => { if (response.url().includes('/v1/') && response.status() >= 400) apiFailures.push({ url: response.url(), status: response.status() }); });
    for (const route of pages) for (const [width,height] of sizes) {
      exceptions = []; apiFailures = []; consoleErrors = []; await page.setViewportSize({ width,height });
      try {
        const response = await page.goto(origin + route, { waitUntil: 'domcontentloaded', timeout: 45000 });
        if (!response?.ok()) throw new Error(`Page HTTP status ${response?.status()}`);
        await page.locator('h1').first().waitFor(); await page.waitForTimeout(500); await page.locator('[aria-busy="true"]').first().waitFor({state:'hidden',timeout:45000}); await page.evaluate(() => document.fonts.ready);
        if (redirects[route] && new URL(page.url()).pathname !== redirects[route]) throw new Error('Redirect target mismatch');
        const overflow = await page.evaluate(() => ({ viewport: document.documentElement.clientWidth, content: document.documentElement.scrollWidth }));
        if (overflow.content > overflow.viewport + 1) throw new Error(`Page overflow: ${JSON.stringify(overflow)}`);
        if (exceptions.length) throw new Error(exceptions.join('; '));
        if (apiFailures.length) throw new Error('Backend request failure: ' + JSON.stringify(apiFailures));
        const screenshot = `${engine}-${route.slice(1) || 'home'}-${width}.png`;
        if ([390,768,1440,2560].includes(width)) await page.screenshot({ path: path.join(output, screenshot), fullPage: true });
        results.push({ engine, route, width, height, status: 'PASS', apiFailures, consoleErrors, screenshot: [390,768,1440,2560].includes(width) ? screenshot : null });
      } catch (error) { failed = true; results.push({ engine, route, width,height, status:'FAIL', reason:error.message, apiFailures }); }
    }
    // A zoom-equivalent narrow CSS viewport checks reflow; it is not native browser zoom validation.
    await page.setViewportSize({ width: 640, height: 450 }); await page.goto(origin + '/paper-trading');
    const reflow = await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1);
    results.push({ engine, case: '200-percent-equivalent-CSS-reflow', status: reflow ? 'PASS' : 'FAIL' }); failed ||= !reflow;
    await page.setViewportSize({ width:390,height:844 }); await page.goto(origin+'/overview');
    await page.getByRole('button',{name:'Open menu',exact:true}).click();
    await page.getByRole('dialog',{name:'Workspace navigation'}).waitFor(); await page.keyboard.press('Escape');
    if (await page.getByRole('dialog',{name:'Workspace navigation'}).count()) throw new Error('Mobile navigation did not close on Escape');
    results.push({ engine, case:'mobile-navigation',status:'PASS' });
    // Only free scripted/deterministic controls are exercised. Never select hosted or local providers.
    await page.goto(origin+'/agents');
    for (const arm of ['E1','E2','E3','E4']) {
      await page.getByLabel('Architecture',{exact:true}).selectOption(arm);
      await page.getByRole('button',{name:'Run analysis',exact:true}).click();
      await page.getByText('Backend decision and validation',{exact:true}).waitFor({timeout:210000});
      if (await page.getByRole('alert').count()) throw new Error(`Controlled ${arm} reported an error`);
      results.push({engine,case:`controlled-${arm}`,status:'PASS'});
    }
    await page.goto(origin+'/research?ticker=MSFT'); await page.getByRole('heading',{name:'MSFT research',exact:true}).waitFor();
    await page.getByLabel('Select security',{exact:true}).selectOption('AAPL'); await page.getByRole('heading',{name:'AAPL research',exact:true}).waitFor();
    results.push({engine,case:'ticker-selection-and-query-link',status:'PASS'});
    await page.goto(origin+'/agents');
    await page.getByLabel('Evidence workflow',{exact:true}).selectOption('historical');
    await page.getByLabel('Architecture',{exact:true}).selectOption('E4');
    await page.getByLabel('Evidence policy',{exact:true}).selectOption('research');
    await page.getByRole('checkbox').check();
    await page.getByRole('button',{name:'Run analysis',exact:true}).click();
    await page.getByText('Backend decision and validation',{exact:true}).waitFor({timeout:210000});
    if (await page.getByRole('alert').count()) throw new Error('Historical execution reported an error');
    results.push({engine,case:'assumed-PIT-historical-execution',status:'PASS'});
    await page.goto(origin+'/paper-trading');
    await page.waitForFunction(() => !!document.querySelector('#paper-price')?.value);
    await page.getByLabel('Shares',{exact:true}).fill('1');
    await page.getByLabel('Virtual fill price (USD)',{exact:true}).fill('100');
    await page.getByRole('button',{name:'Buy virtually',exact:true}).click();
    await page.getByText('BUY order recorded in the local virtual portfolio.',{exact:true}).waitFor();
    await page.goto(origin+'/portfolios'); await page.getByText('AAPL · 1 shares',{exact:true}).waitFor();
    page.once('dialog',(dialog) => dialog.accept());
    await page.getByRole('button',{name:'Reset virtual account',exact:true}).click();
    await page.getByText('No virtual positions yet.',{exact:true}).waitFor();
    results.push({engine,case:'browser-local-paper-order-persistence-and-reset',status:'PASS'});
    await page.route('**/v1/stocks',(route) => route.abort('failed'));
    await page.goto(origin+'/overview'); await page.getByRole('alert').waitFor();
    results.push({engine,case:'explicit-backend-error-state',status:'PASS'});
    await page.unroute('**/v1/stocks');
    await context.close();
  } catch (error) { failed=true; results.push({engine,case:'interactive-workflows',status:'FAIL',reason:error.message}); }
  finally { await browser.close(); }
}
await writeFile(path.join(output,'report.json'),JSON.stringify({status:failed?'FAIL':blocked?'BLOCKED':'PASS',results,nativeBrowserZoom:'NOT TESTED',externalWidgetContent:'Third-party content is not backend financial evidence'},null,2));
process.exitCode=failed?1:blocked?2:0;
