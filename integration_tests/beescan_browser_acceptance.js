const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require(process.argv[2]);
const [caseA, caseB, runB, resultPath] = process.argv.slice(3);
const base = 'http://127.0.0.1:18767';
const objective = 'This lab has a horizontal privilege escalation vulnerability on the user account page. To solve the lab, obtain the API key for the user 456.';

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.BEEAGENT_BROWSER_EXECUTABLE || '/usr/bin/google-chrome', args: ['--no-sandbox'] });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  const requests = [];
  const transitions = [];
  const responses = [];
  let releaseHeld;
  let staleOutcome;
  let settleHeld;
  const settled = new Promise(resolve => { settleHeld = resolve; });
  const started = Date.now();
  await page.addInitScript(() => {
    const original = window.fetch;
    window.fetch = function (input, init) {
      if (window.bs22DelayWithoutAbort && String(input).includes('canvas=network')) {
        init = { ...init };
        delete init.signal;
      }
      return original.call(this, input, init);
    };
  });
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    if (request.url().includes('/api/beescan/status')) requests.push({ url: request.url(), at: Date.now() - started });
  });
  page.on('response', async response => {
    if (response.url().includes('/api/beescan/status') && response.url().includes('canvas=controls')) {
      try { const data = await response.json(); responses.push({ at: Date.now() - started, case_id: data.data?.case_id, complete: data.data?.presentation?.complete, refresh: data.data?.presentation?.canvas_refresh ?? null }); } catch (_) {}
    }
  });
  const state = async () => { const response = await page.request.get(base + '/api/beescan/test-state'); const value = await response.json(); assert(response.ok() && Array.isArray(value.runs), 'test state: ' + response.status() + ' ' + JSON.stringify(value)); return value; };
  const snapshot = async () => ({
    nodes: await page.locator('[data-graph-node]').count(),
    node_ids: await page.locator('[data-graph-node]').evaluateAll(items => items.map(item => item.getAttribute('data-graph-node'))),
    inspectors: await page.locator('[data-node-inspect]').evaluateAll(items => items.map(item => item.getAttribute('data-node-inspect'))),
    rows: await page.locator('[data-workspace-panel="network"] tbody tr').allTextContents(),
    links: await page.locator('[data-workspace-panel="network"] tbody a').evaluateAll(items => items.map(item => item.getAttribute('href'))),
    url: page.url(),
  });
  const caseIdentity = async () => page.evaluate(() => {
    const canvas = document.querySelector('[data-canvas-workspace]');
    const chat = document.querySelector('[data-beeui-chat]');
    const composer = chat && JSON.parse(chat.getAttribute('data-composer') || 'null');
    return {
      outer: canvas?.dataset.workspaceCaseId || null,
      composer: composer?.args?.case_id || null,
      url: new URL(location.href).searchParams.get('run_id'),
    };
  });
  const counts = caseId => {
    const result = { graph: 0, network: 0, controls: 0 };
    for (const entry of requests) {
      const url = new URL(entry.url);
      if (url.searchParams.get('run_id') !== caseId) continue;
      const type = url.searchParams.get('canvas');
      if (Object.hasOwn(result, type)) result[type]++;
    }
    return result;
  };
  try {
    await page.goto(base + '/beescan?run_id=' + caseA);
    if (page.url().includes('/auth/login')) {
      await page.getByLabel('Username').fill('alice');
      await page.getByLabel('Password or legacy token').fill('test-token-alice');
      await page.getByRole('button', { name: 'Sign in' }).click();
      await page.goto(base + '/beescan?run_id=' + caseA);
    }
    const baseline = await state();
    assert.equal(baseline.runs.length, 0);
    await page.getByRole('button', { name: 'Add context' }).click();
    await page.getByRole('menuitem', { name: 'Credentials / Access' }).click();
    const access = page.getByRole('dialog', { name: 'Save access' });
    await access.getByLabel('Session', { exact: true }).selectOption('credentials');
    await access.getByLabel('Username').fill('lab-user');
    await access.getByLabel('Password', { exact: true }).fill('lab-password');
    await access.getByRole('button', { name: 'Save access' }).click();
    await access.waitFor({ state: 'hidden' });
    const staged = await state();
    assert.equal(staged.requests, baseline.requests);
    assert.deepEqual(staged.runs, []);
    assert.equal(staged.cookie, false);
    assert.equal(staged.processing, false);
    assert(!(await page.locator('body').innerText()).includes('lab-password'));
    const initialNodes = await page.locator('[data-graph-node]').count();
    await page.evaluate(() => {
      window.bs22DomEvents = [];
      const start = Date.now();
      const record = () => {
        const value = { nodes: [...document.querySelectorAll('[data-graph-node]')].map(node => node.getAttribute('data-graph-node')), rows: document.querySelectorAll('[data-workspace-panel=network] tbody tr').length };
        const last = window.bs22DomEvents.at(-1);
        if ((!last || JSON.stringify(last.value) !== JSON.stringify(value)) && window.bs22DomEvents.length < 150) window.bs22DomEvents.push({ at: Date.now() - start, value });
      };
      new MutationObserver(record).observe(document.documentElement, { childList: true, subtree: true });
      record();
    });
    await page.getByRole('textbox', { name: 'Message' }).fill(objective);
    const submitAt = Date.now() - started;
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await page.getByRole('button', { name: 'Network', exact: true }).click();
    const until = Date.now() + 55000;
    let childLive, final;
    while (Date.now() < until) {
      const current = await state();
      const entry = { at: Date.now() - started, runs: current.runs.length, cookie: current.cookie, status: current.status, form: current.login_form, posts: current.posts };
      if (!transitions.length || JSON.stringify({ ...entry, at: 0 }) !== JSON.stringify({ ...transitions.at(-1), at: 0 })) transitions.push(entry);
      if (!childLive && current.runs.length === 2 && current.status === 'RUNNING') {
        const childRun = current.runs[1];
        await page.waitForFunction(runId => Array.from(document.querySelectorAll('[data-graph-node]')).some(node => node.getAttribute('data-graph-node') === 'run:' + runId), childRun, { timeout: 12000 });
        childLive = { at: Date.now() - started, run_id: childRun, node_ids: await page.locator('[data-graph-node]').evaluateAll(items => items.map(item => item.getAttribute('data-graph-node'))) };
        await page.screenshot({ path: resultPath.replace(/\.json$/, '.child-running.png'), fullPage: true });
      }
      if (current.runs.length === 2 && current.cookie && !current.processing && current.status === 'CANDIDATE') { final = current; break; }
      await page.waitForTimeout(200);
    }
    assert(final, 'Login and authenticated child Run did not finish');
    assert(childLive, 'Child Run node was not rendered while RUNNING');
    assert.equal(final.posts, baseline.posts + 1);
    assert(transitions.some(item => item.form), 'Discovery did not expose a Login form');
    assert(transitions.some(item => item.runs === 1 && item.status === 'PARTIAL'), 'Discovery did not reach PARTIAL');
    const discoveryStart = transitions.find(item => item.runs === 1 && item.status === 'RUNNING');
    const childStart = transitions.find(item => item.runs === 2 && item.status === 'RUNNING');
    assert(discoveryStart && childStart, 'Run transitions were not observed');
    assert(requests.some(item => item.url.includes('canvas=graph') && item.at >= submitAt && item.at < childStart.at), 'Graph polling stopped during Login');
    assert(requests.some(item => item.url.includes('canvas=graph') && item.at >= childStart.at), 'Graph polling stopped during child Run');
    const firstRun = await page.request.get(base + '/api/beescan/status?run_id=' + final.runs[0]);
    const discovery = await firstRun.json();
    assert.equal(discovery.data.status, 'PARTIAL');
    await page.waitForFunction(count => document.querySelectorAll('[data-graph-node]').length > count, initialNodes, { timeout: 12000 });
    await page.waitForFunction(() => document.querySelectorAll('[data-workspace-panel="network"] tbody tr').length > 0, null, { timeout: 12000 });
    const domEvents = await page.evaluate(() => window.bs22DomEvents);
    assert(domEvents.some(item => item.value.nodes.some(id => id.includes(final.runs[0]))), 'Discovery node was not rendered');
    assert(domEvents.some(item => item.value.nodes.some(id => id.includes(final.runs[1]))), 'Child Run node was not rendered');
    assert(domEvents.some(item => item.value.rows > 0), 'Network rows did not update');
    const a = await snapshot();
    const identityA = await caseIdentity();
    assert.deepEqual(identityA, { outer: caseA, composer: caseA, url: caseA });
    assert(a.rows.length > 0 && a.nodes > initialNodes);
    assert(a.node_ids.some(id => id.startsWith('target:')));
    assert(a.inspectors.every(link => !link || link.includes(caseA)));
    assert(a.links.every(link => link && link.includes(caseA)));
    assert(!(await page.locator('body').innerText()).includes('lab-password'));
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.live.png'), fullPage: true });
    const beforeRead = await state();
    const controls = await (await page.request.get(base + '/api/beescan/status?run_id=' + caseA + '&canvas=controls')).json();
    assert(controls.ok && controls.data, "controls: " + JSON.stringify(controls));
    assert.equal(controls.data.presentation.complete, true);
    assert(!controls.data.presentation.canvas_refresh);
    await page.waitForFunction(() => {
      const node = document.querySelector('[data-chat-state]');
      return node && !['RUNNING', 'QUEUED'].includes(node.textContent.trim().toUpperCase());
    }, null, { timeout: 12000 });
    const syncDeadline = Date.now() + 12000;
    while (!responses.some(item => item.case_id === caseA && item.at >= transitions.at(-1).at && item.complete && !item.refresh) && Date.now() < syncDeadline) await page.waitForTimeout(100);
    assert(responses.some(item => item.case_id === caseA && item.at >= transitions.at(-1).at && item.complete && !item.refresh), 'terminal synchronization not observed');
    const openBefore = counts(caseA);
    await page.waitForTimeout(3500);
    const openAfter = counts(caseA);
    assert.equal(openAfter.graph, openBefore.graph, 'Graph polling continued after terminal synchronization');
    assert.equal(openAfter.controls, openBefore.controls, 'Controls synchronization repeated after terminal');
    assert(openAfter.network > openBefore.network, 'Network polling stopped while the panel was open');
    await page.getByRole('button', { name: 'Close panel' }).click();
    const closedBefore = counts(caseA);
    await page.waitForTimeout(3500);
    const closedAfter = counts(caseA);
    assert.equal(closedAfter.network, closedBefore.network, 'Network polling continued after panel closure');
    assert.equal(closedAfter.graph, closedBefore.graph, 'Graph polling resumed after panel closure');
    assert.equal(closedAfter.controls, closedBefore.controls, 'Controls synchronization repeated after panel closure');
    await page.getByRole('button', { name: 'Network', exact: true }).click();
    await page.evaluate(() => { window.bs22DelayWithoutAbort = true; });
    const gate = new Promise(resolve => { releaseHeld = resolve; });
    let heldResolve;
    const held = new Promise(resolve => { heldResolve = resolve; });
    await page.route('**/api/beescan/status?*', async (route, request) => {
      if (request.url().includes(caseA) && request.url().includes('canvas=network')) {
        const response = await route.fetch();
        heldResolve();
        await gate;
        try { await route.fulfill({ response }); staleOutcome = "fulfilled"; }
        catch (_) { staleOutcome = "cancelled"; }
        finally { settleHeld(); }
      } else await route.continue();
    });
    await Promise.race([held, page.waitForTimeout(10000).then(() => { throw new Error('No network request held'); })]);
    await page.getByRole('button', { name: 'Case actions', exact: true }).click();
    await page.locator('[data-workspace-cases-toggle]').hover();
    await page.locator('.beeui-workspace-cases-submenu.show').waitFor();
    await page.locator('[data-workspace-case-search]').fill(caseB);
    await page.locator('[data-workspace-case-menu] a[href*="' + caseB + '"]').first().click();
    await page.waitForURL('**/*run_id=' + caseB + '*');
    const previousCaseBefore = counts(caseA);
    const beforeStale = await page.evaluate(() => ({ nodes: [...document.querySelectorAll('[data-graph-node]')].map(item => item.getAttribute('data-graph-node')), messages: document.querySelector('[data-chat-messages]')?.innerText, chips: document.querySelector('[data-chat-chips]')?.innerText, actions: [...document.querySelectorAll('[data-chat-action]')].map(item => item.getAttribute('data-chat-action')) }));
    releaseHeld();
    releaseHeld = null;
    await settled;
    await page.unroute('**/api/beescan/status?*');
    await page.getByRole('button', { name: 'Network', exact: true }).click();
    await page.waitForFunction(() => document.querySelectorAll('[data-workspace-panel="network"] tbody tr').length > 0, null, { timeout: 12000 });
    assert.equal(staleOutcome, 'fulfilled', 'held response did not complete');
    const b = await snapshot();
    const identityB = await caseIdentity();
    assert.deepEqual(identityB, { outer: caseB, composer: caseB, url: caseB });
    const afterStale = await page.evaluate(() => ({ nodes: [...document.querySelectorAll('[data-graph-node]')].map(item => item.getAttribute('data-graph-node')), messages: document.querySelector('[data-chat-messages]')?.innerText, chips: document.querySelector('[data-chat-chips]')?.innerText, actions: [...document.querySelectorAll('[data-chat-action]')].map(item => item.getAttribute('data-chat-action')) }));
    assert.deepEqual(afterStale, beforeStale, 'stale response changed Case B graph, chat or controls');
    assert(b.node_ids.some(id => id.startsWith('target:')));
    assert(!b.node_ids.includes('case:' + caseA));
    assert(!b.node_ids.some(id => final.runs.some(run => id.includes(run))));
    assert(b.inspectors.every(link => !link || link.includes(caseB)));
    assert(b.links.every(link => link && link.includes(caseB)));
    const controlsB = await (await page.request.get(base + '/api/beescan/status?run_id=' + caseB + '&canvas=controls')).json();
    assert.equal(controlsB.data.case_id, caseB);
    assert.equal(controlsB.data.presentation.canvas_composer.args.case_id, caseB);
    assert(!(await page.locator('body').innerText()).includes(caseA));
    assert(b.rows.some(row => row.includes(runB.slice(0, 16))));
    assert(!b.rows.some(row => row.includes(final.runs[1].slice(0, 16))));
    await page.waitForTimeout(2500);
    const previousCaseAfter = counts(caseA);
    assert.deepEqual(previousCaseAfter, previousCaseBefore, 'Previous Case polling continued after navigation');
    await page.getByRole('button', { name: 'Case actions', exact: true }).click();
    await page.locator('[data-workspace-cases-toggle]').hover();
    await page.locator('.beeui-workspace-cases-submenu.show').waitFor();
    await page.locator('[data-workspace-case-search]').fill(caseA);
    await page.locator('[data-workspace-case-menu] a[href*="' + caseA + '"]').first().click();
    await page.waitForURL('**/*run_id=' + caseA + '*');
    await page.getByRole('button', { name: 'Network', exact: true }).click();
    await page.waitForFunction(() => document.querySelectorAll('[data-workspace-panel="network"] tbody tr').length > 0, null, { timeout: 12000 });
    const restored = await snapshot();
    const identityRestored = await caseIdentity();
    assert.deepEqual(identityRestored, { outer: caseA, composer: caseA, url: caseA });
    assert(restored.node_ids.some(id => id.startsWith('target:')));
    assert(!restored.node_ids.includes('case:' + caseB));
    assert(!restored.node_ids.some(id => id.includes(runB)));
    assert(restored.links.every(link => link && link.includes(caseA)));
    assert(!restored.rows.some(row => row.includes(runB.slice(0, 16))));
    await page.reload();
    if (!(await page.locator('[data-workspace-panel="network"]').isVisible())) {
      await page.getByRole('button', { name: 'Network', exact: true }).click();
    }
    await page.waitForFunction(() => document.querySelectorAll('[data-workspace-panel="network"] tbody tr').length > 0, null, { timeout: 12000 });
    const reloaded = await snapshot();
    assert.deepEqual((await caseIdentity()), { outer: caseA, composer: caseA, url: caseA });
    assert.deepEqual(reloaded.node_ids, restored.node_ids);
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.restored.png'), fullPage: true });
    await page.getByRole('button', { name: 'Close panel' }).click();
    const afterNavigationBefore = requests.length;
    await page.waitForTimeout(2500);
    const afterNavigationAfter = requests.length;
    assert.equal(afterNavigationAfter, afterNavigationBefore, 'polling survived navigation or panel closure');
    assert(!(await page.locator('body').innerText()).includes('sid=controlled'));
    assert(!(await page.locator('body').innerText()).includes('controlled-single-session-token'));
    const afterRead = await state();
    assert.equal(afterRead.requests, beforeRead.requests, 'UI reads caused target requests');
    assert.deepEqual(errors, []);
    fs.writeFileSync(resultPath, JSON.stringify({ case_a: caseA, case_b: caseB, run_a: final.runs[1], run_b: runB, initial_nodes: initialNodes, child_live: childLive, dom_events: domEvents, case_a_view: a, case_b_view: b, restored, reloaded, identities: { case_a: identityA, case_b: identityB, restored: identityRestored }, transitions, login_post_delta: final.posts - baseline.posts, polling: { open_before: openBefore, open_after: openAfter, closed_before: closedBefore, closed_after: closedAfter, previous_case_before: previousCaseBefore, previous_case_after: previousCaseAfter, navigation_before: afterNavigationBefore, navigation_after: afterNavigationAfter }, status_requests: requests, terminal_responses: responses, stale_response: staleOutcome, elapsed_ms: Date.now() - started, exceptions: errors }));
  } finally {
    if (releaseHeld) releaseHeld();
    await browser.close();
  }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
