const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require(process.argv[2]);
const [caseA, caseB, runB, resultPath] = process.argv.slice(3);
const base = 'http://127.0.0.1:18767';
const discoveryTask = process.env.BEEAGENT_LIFECYCLE_HISTORY_ONLY === '1' || process.env.BEEAGENT_DISCOVERY_ONLY === '1'
  ? "Run Discovery within this Case's approved Scope."
  : 'This synthetic fixture models horizontal privilege escalation on the user account page.\nAssess whether the resource for user 456 can be read under single-session authorization.';
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.BEEAGENT_BROWSER_EXECUTABLE || '/usr/bin/google-chrome', chromiumSandbox: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  const consoleErrors = [];
  const requests = [];
  const actionPosts = [];
  let accessPosts = 0;
  const chatPosts = [];
  const inspectorRequests = [];
  const transitions = [];
  const responses = [];
  let mainFrameNavigations = 0;
  let releaseHeld;
  let completionGateArmed = false;
  let staleOutcome;
  let expectedConflictMessage = null;
  let expectedAccessConflict = false;
  let accessConflictInjected = false;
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
  page.on('framenavigated', frame => { if (frame === page.mainFrame()) mainFrameNavigations++; });
  page.on('console', message => {
    if (message.type() === 'error') consoleErrors.push({ type: 'console', message: message.text() });
  });
  page.on('response', response => {
    const url = new URL(response.url());
    if (response.status() >= 400) {
      let expectedRevisionConflict = false;
      try {
        const action = response.request().postDataJSON();
        expectedRevisionConflict = response.status() === 409 && action.action_id === 'beescan_send' && action.payload?.message === expectedConflictMessage;
        expectedAccessConflict = response.status() === 409 && action.action_id === 'beescan_access' && expectedAccessConflict;
      } catch (_) {}
      if (expectedRevisionConflict || expectedAccessConflict) return;
      consoleErrors.push({
        type: 'response',
        status: response.status(),
        hostname: url.hostname,
        path: url.pathname,
        query_keys: Array.from(new Set(url.searchParams.keys())).sort(),
      });
    }
  });
  page.on('request', request => {
    if (request.url().includes('/api/beescan/status')) requests.push({ url: request.url(), at: Date.now() - started });
    if (request.method() === 'POST' && request.url().includes('/api/actions/execute')) {
      actionPosts.push(request.url());
      try {
        const body = request.postDataJSON();
        if (body.action_id === 'beescan_send') chatPosts.push(body.payload.message);
        if (body.action_id === 'beescan_access') accessPosts += 1;
      } catch (_) {}
    }
    if (request.url().includes('/api/beescan/execution?')) inspectorRequests.push(request.url());
  });
  page.on('response', async response => {
    if (response.url().includes('/api/beescan/status') && response.url().includes('canvas=controls')) {
      try { const data = await response.json(); responses.push({ at: Date.now() - started, case_id: data.data?.case_id, complete: data.data?.presentation?.complete, refresh: data.data?.presentation?.canvas_refresh ?? null }); } catch (_) {}
    }
  });
  const state = async () => { const response = await page.request.get(base + '/api/beescan/test-state'); const value = await response.json(); assert(response.ok() && Array.isArray(value.runs), 'test state: ' + response.status() + ' ' + JSON.stringify(value)); return value; };
  const waitForRenderedGraphProjection = async () => {
    const handle = await page.waitForFunction(async () => {
      const section = document.querySelector('[data-beeui-research]');
      const response = await fetch('/api/beescan/status?run_id=' + encodeURIComponent(new URL(location.href).searchParams.get('run_id')) + '&canvas=graph');
      if (!response.ok) return false;
      const envelope = await response.json();
      const projection = envelope.data?.presentation?.canvas_graph;
      if (!projection || !Array.isArray(projection.nodes) || !projection.nodes.length) return false;
      const fingerprint = JSON.stringify(projection);
      const nodeIds = [...document.querySelectorAll('[data-graph-node]')].map(node => node.dataset.graphNode);
      const expectedIds = projection.nodes.map(node => node.id);
      const rendererReady = Boolean(section?.beeuiUpdateGraph && !section.querySelector('[data-graph-canvas]')?.hidden && window.cytoscape);
      if (!rendererReady || section.beeuiGraphFingerprint !== fingerprint || JSON.stringify(nodeIds) !== JSON.stringify(expectedIds)) return false;
      return { projection, fingerprint, renderer_ready: rendererReady, node_ids: nodeIds };
    }, null, { timeout: 12000 });
    return handle.jsonValue();
  };
  const snapshot = async () => ({
    nodes: await page.locator('[data-graph-node]').count(),
    node_ids: await page.locator('[data-graph-node]').evaluateAll(items => items.map(item => item.getAttribute('data-graph-node'))),
    inspectors: await page.locator('[data-chat-inspect]:enabled').evaluateAll(items => items.map(item => item.getAttribute('data-chat-inspect'))),
    labels: await page.locator('[data-graph-node] [data-node-label]').allTextContents(),
    edges: await page.locator('[data-graph-data]').first().evaluate(node => JSON.parse(node.textContent).edges.length),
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
    const chat = page.locator('[data-canvas-chat]');
    const composer = page.locator('[data-chat-composer]');
    const hints = page.locator('[data-canvas-chat-hints]');
    const historyHandlerReady = await page.evaluate(() => ({
      handler: typeof document.querySelector('[data-beeui-chat]')?.beeuiHandleHistoryPageClick,
      script: Array.from(document.scripts).find(script => script.src.includes('beeui.js'))?.src,
    }));
    assert.equal(historyHandlerReady.handler, 'function', 'BeeUI history handler was not initialized: ' + JSON.stringify(historyHandlerReady));
    assert.equal(await chat.getAttribute('data-mode'), 'compact');
    const desktopCompact = await page.evaluate(() => {
      const root = document.querySelector('[data-canvas-workspace]');
      const chat = document.querySelector('[data-canvas-chat]');
      const composer = chat.querySelector('[data-chat-composer]');
      return { viewport: innerWidth, rootWidth: root.clientWidth, chatWidth: chat.getBoundingClientRect().width,
        composerWidth: composer.getBoundingClientRect().width, overflow: composer.scrollWidth > composer.clientWidth,
        hintsHidden: getComputedStyle(chat.querySelector('[data-canvas-chat-hints]')).display === 'none' };
    });
    assert.equal(desktopCompact.hintsHidden, true, JSON.stringify(desktopCompact));
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.desktop-compact.png'), fullPage: true });
    assert.equal(desktopCompact.overflow, false, JSON.stringify(desktopCompact));
    await page.getByRole('textbox', { name: 'Message' }).focus();
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    await page.getByRole('button', { name: 'Dock on the left' }).click();
    assert.equal(await chat.getAttribute('data-mode'), 'docked');
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.desktop-docked.png'), fullPage: true });
    await page.getByRole('button', { name: 'Return to center' }).click();
    assert.equal(await chat.getAttribute('data-mode'), 'expanded');
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.desktop-expanded.png'), fullPage: true });
    assert.equal(await hints.locator(':scope > *').count(), 2);
    const expandedHints = await hints.evaluate(node => {
      const children = Array.from(node.children).map(item => item.getBoundingClientRect());
      return { overflowX: getComputedStyle(node).overflowX, sameRow: children.every(item => Math.abs(item.top - children[0].top) < 2) };
    });
    assert.equal(expandedHints.sameRow, true, JSON.stringify(expandedHints));
    await page.locator('[data-canvas-workspace]').click({ position: { x: 20, y: 300 } });
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'compact');
    await page.setViewportSize({ width: 390, height: 844 });
    const mobileCompact = await page.evaluate(() => {
      const chat = document.querySelector('[data-canvas-chat]');
      const composer = chat.querySelector('[data-chat-composer]');
      return { viewport: innerWidth, pageOverflow: document.documentElement.scrollWidth > innerWidth,
        composerOverflow: composer.scrollWidth > composer.clientWidth,
        hintsHidden: getComputedStyle(chat.querySelector('[data-canvas-chat-hints]')).display === 'none' };
    });
    assert.equal(mobileCompact.pageOverflow, false, JSON.stringify(mobileCompact));
    assert.equal(mobileCompact.composerOverflow, false, JSON.stringify(mobileCompact));
    assert.equal(mobileCompact.hintsHidden, true, JSON.stringify(mobileCompact));
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.mobile-compact.png'), fullPage: true });
    await page.getByRole('textbox', { name: 'Message' }).focus();
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    const mobileExpanded = await page.evaluate(() => {
      const chat = document.querySelector('[data-canvas-chat]');
      const hints = chat.querySelector('[data-canvas-chat-hints]');
      return { viewport: innerWidth, pageOverflow: document.documentElement.scrollWidth > innerWidth,
        composerOverflow: chat.querySelector('[data-chat-composer]').scrollWidth > chat.querySelector('[data-chat-composer]').clientWidth,
        hintsOverflowX: getComputedStyle(hints).overflowX, hintsScrollWidth: hints.scrollWidth, hintsClientWidth: hints.clientWidth };
    });
    assert.equal(mobileExpanded.viewport, 390, JSON.stringify(mobileExpanded));
    assert.equal(mobileExpanded.pageOverflow, false, JSON.stringify(mobileExpanded));
    assert.equal(mobileExpanded.composerOverflow, false, JSON.stringify(mobileExpanded));
    assert.equal(mobileExpanded.hintsOverflowX, 'auto', JSON.stringify(mobileExpanded));
    assert(mobileExpanded.hintsScrollWidth >= mobileExpanded.hintsClientWidth, JSON.stringify(mobileExpanded));
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.mobile-expanded.png'), fullPage: true });
    await page.getByRole('button', { name: /Dock on the left|Закрепить слева/ }).click();
    assert.equal(await chat.getAttribute('data-mode'), 'docked');
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.mobile-docked.png'), fullPage: true });
    const mobileDocked = await page.evaluate(() => ({
      viewport: innerWidth,
      height: innerHeight,
      pageOverflow: document.documentElement.scrollWidth > innerWidth,
      mode: document.querySelector('[data-canvas-chat]')?.dataset.mode,
    }));
    assert.equal(mobileDocked.viewport, 390, JSON.stringify(mobileDocked));
    assert.equal(mobileDocked.height, 844, JSON.stringify(mobileDocked));
    assert.equal(mobileDocked.pageOverflow, false, JSON.stringify(mobileDocked));
    assert.equal(mobileDocked.mode, 'docked', JSON.stringify(mobileDocked));
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.getByRole('button', { name: 'Return to center' }).click();
    await page.locator('[data-canvas-workspace]').click({ position: { x: 20, y: 300 } });
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'compact');
    const baseline = await state();
    assert.equal(baseline.runs.length, 0);
    const initialNodes = await page.locator('[data-graph-node]').count();
    const initialGraph = JSON.parse(await page.locator('[data-graph-data]').first().textContent());
    assert.equal(initialNodes, 0, 'New Case rendered graph nodes');
    assert.deepEqual(initialGraph, { nodes: [], edges: [] }, 'New Case graph was not empty');
    const emptyCanvasMessagePresent = async () => page.evaluate(() =>
      document.body.innerText.includes('Наблюдений пока нет') || document.body.innerText.includes('No observations yet'));
    assert.equal(await emptyCanvasMessagePresent(), false, 'Empty full-screen Canvas showed the empty label');
    assert.equal(await hints.getAttribute('data-hint-state'), 'empty');
    assert.equal(await hints.locator(':scope > *').count(), 2);
    await page.locator('[data-canvas-workspace]').click({ position: { x: 20, y: 300 } });
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'compact');
    await page.reload();
    await page.waitForFunction(() => document.querySelector('[data-graph-data]'));
    assert.equal(await emptyCanvasMessagePresent(), false, 'Reloaded empty full-screen Canvas showed the empty label');
    assert.deepEqual(JSON.parse(await page.locator('[data-graph-data]').first().textContent()), { nodes: [], edges: [] });
    const postsBeforeResults = actionPosts.length;
    await page.getByRole('textbox', { name: 'Message' }).focus();
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    await page.getByRole('button', { name: 'Open Network' }).click();
    await page.waitForFunction(() => {
      const panel = document.querySelector('[data-workspace-panel="network"]');
      return panel && !panel.hidden;
    });
    assert.equal(actionPosts.length, postsBeforeResults, 'Results action submitted a Chat or Run POST');
    assert.equal((await state()).runs.length, 0, 'Results action started a Run');
    await page.getByRole('button', { name: 'Overview', exact: true }).click();
    await page.waitForFunction(() => {
      const panel = document.querySelector('[data-workspace-panel="overview"]');
      const content = panel && panel.innerText.toLocaleLowerCase();
      return panel && !panel.hidden && content.includes('runs') && content.includes('0');
    });
    await page.getByRole('button', { name: 'Close panel' }).click();
    await page.getByRole('textbox', { name: 'Message' }).focus();
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    await page.waitForFunction(() => {
      const form = document.querySelector('[data-chat-composer]');
      const submit = form && form.querySelector('button[type=submit]');
      return submit && !submit.disabled;
    });
    const discoveryPostsBefore = actionPosts.length;
    const discoveryMessagesBefore = chatPosts.length;
    const submitAt = Date.now() - started;
    const discoveryResponsePromise = page.waitForResponse(response =>
      response.url().includes('/api/actions/execute') && response.request().method() === 'POST');
    await page.getByRole('textbox', { name: 'Message' }).fill(discoveryTask);
    await page.locator('[data-chat-composer] button[type="submit"]').click();
    const discoveryResponse = await discoveryResponsePromise;
    const discoveryEnvelope = await discoveryResponse.json();
    assert(discoveryResponse.ok() && discoveryEnvelope.ok, 'Initial Discovery beescan_send was refused: ' + JSON.stringify({ status: discoveryResponse.status(), code: discoveryEnvelope.error?.code }));
    assert.equal(actionPosts.length, discoveryPostsBefore + 1, 'Initial Discovery did not submit exactly one action');
    assert.deepEqual(chatPosts.slice(discoveryMessagesBefore), [discoveryTask], 'Initial Discovery task changed or was duplicated');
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
    await page.getByRole('button', { name: 'Network', exact: true }).click();
    const until = Date.now() + 55000;
    let authenticatedGraph, childGraphSyncFailure, final;
    let discoveryPartial;
    while (Date.now() < until) {
      const current = await state();
      const entry = { at: Date.now() - started, runs: current.runs.length, cookie: current.cookie, status: current.status, form: current.login_form, posts: current.posts };
      if (!transitions.length || JSON.stringify({ ...entry, at: 0 }) !== JSON.stringify({ ...transitions.at(-1), at: 0 })) transitions.push(entry);
      if (current.runs.length === 1 && current.status === 'PARTIAL' && current.login_form && !current.processing) {
        discoveryPartial = current;
        break;
      }
      await page.waitForTimeout(200);
    }
    assert(discoveryPartial, 'Anonymous Discovery did not expose a supported Login form: ' + JSON.stringify({ transitions, latest: await state() }));
    assert.equal(discoveryPartial.posts, baseline.posts);
    assert.equal(discoveryPartial.cookie, false);
    assert(!(await page.locator('body').innerText()).includes('lab-password'));
    if (process.env.BEEAGENT_DISCOVERY_ONLY === '1') {
      const discoveryRun = discoveryPartial.runs[0];
      assert.equal(discoveryPartial.runs.length, 1);
      await page.waitForFunction(() => document.querySelectorAll('[data-workspace-panel="network"] tbody tr').length > 0, null, { timeout: 12000 });
      const graphResponse = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&canvas=graph');
      const graphEnvelope = await graphResponse.json();
      assert(graphResponse.ok() && graphEnvelope.read_only && graphEnvelope.data.case_id === caseA, 'Discovery graph refresh was not a same-Case read');
      const liveNodeIds = graphEnvelope.data.presentation.canvas_graph.nodes.map(item => item.id);
      await page.waitForFunction(ids => JSON.stringify([...document.querySelectorAll('[data-graph-node]')].map(item => item.getAttribute('data-graph-node'))) === JSON.stringify(ids), liveNodeIds, { timeout: 12000 });
      const liveRows = await page.locator('[data-workspace-panel="network"] tbody tr').allTextContents();
      assert(liveRows.length > 0, 'Discovery Network results did not refresh live');
      await page.screenshot({ path: resultPath.replace(/\.json$/, '.discovery.png'), fullPage: true });
      await page.reload();
      await page.waitForFunction(() => document.querySelector('[data-graph-data]'));
      await page.waitForFunction(ids => JSON.stringify([...document.querySelectorAll('[data-graph-node]')].map(item => item.getAttribute('data-graph-node'))) === JSON.stringify(ids), liveNodeIds, { timeout: 12000 });
      if (await page.locator('[data-workspace-panel="network"]').evaluate(node => node.hidden)) await page.getByRole('button', { name: 'Network', exact: true }).click();
      await page.waitForFunction(() => document.querySelectorAll('[data-workspace-panel="network"] tbody tr').length > 0, null, { timeout: 12000 });
      assert.deepEqual(await page.locator('[data-graph-node]').evaluateAll(items => items.map(item => item.getAttribute('data-graph-node'))), liveNodeIds, 'Discovery graph changed after reload');
      assert.deepEqual((await state()).runs, [discoveryRun]);
      assert.equal((await state()).status, 'PARTIAL');
      const reviewBefore = await state();
      const reviewPostsBefore = chatPosts.length;
      const reviewTask = 'Check finding';
      await page.getByRole('textbox', { name: 'Message' }).fill(reviewTask);
      await page.getByRole('textbox', { name: 'Message' }).press('Enter');
      await page.waitForFunction(() => /Review of the latest saved evidence|Обзор последних сохранённых доказательств/.test(document.body.innerText));
      const reviewAfter = await state();
      assert.deepEqual(reviewAfter.runs, reviewBefore.runs, 'Evidence review created a Run');
      assert.equal(reviewAfter.requests, reviewBefore.requests, 'Evidence review made target requests');
      assert.deepEqual(chatPosts.slice(reviewPostsBefore), [reviewTask], 'Evidence review Chat action was duplicated or changed');
      assert.equal(actionPosts.length, discoveryPostsBefore + 2, 'Initial Discovery task and evidence review were not each submitted exactly once');
      assert.deepEqual((await caseIdentity()), { outer: caseA, composer: caseA, url: caseA });
      const reviewText = await page.locator('[data-chat-messages]').innerText();
      const chatHintPosts = chatPosts.slice();
      assert(reviewText.includes('Review of the latest saved evidence:'), 'Discovery review ignored the selected English UI locale');
      assert(!reviewText.includes('Обзор последних сохранённых доказательств:'), 'Discovery review followed the Russian task text instead of the UI locale');
      assert(reviewText.includes('Confirmed HTTP requests:'), 'Discovery review omitted confirmed HTTP facts');
      assert(reviewText.includes('Next:'), 'Discovery review omitted the next step');
      assert(!(await page.locator('body').innerText()).includes('lab-password'));
      const uncertainBefore = await state();
      const uncertainPostsBefore = actionPosts.length;
      const uncertainTask = 'Check finding';
      await page.route('**/api/actions/execute**', async route => {
        let body;
        try { body = route.request().postDataJSON(); } catch (_) { body = null; }
        if (route.request().method() === 'POST' && body?.action_id === 'beescan_send' && body.payload?.message === uncertainTask) {
          await route.fetch();
          await route.abort();
        } else await route.continue();
      });
      await page.getByRole('textbox', { name: 'Message' }).fill(uncertainTask);
      await page.getByRole('textbox', { name: 'Message' }).press('Enter');
      await page.waitForFunction(() => (document.querySelector('[data-chat-notice]')?.textContent || '').includes('message is in history'));
      await page.unroute('**/api/actions/execute**');
      const uncertainAfter = await state();
      assert.deepEqual(uncertainAfter.runs, uncertainBefore.runs, 'Uncertain read-only Check finding started a Run');
      assert.equal(uncertainAfter.requests, uncertainBefore.requests, 'Uncertain read-only Check finding made target requests');
      assert.equal(actionPosts.length, uncertainPostsBefore + 1, 'Uncertain Chat result was POST-retried');
      assert.equal(await page.locator('[data-chat-messages] [data-chat-pending]').count(), 0, 'Uncertain optimistic bubble remained after saved history reconciliation');
      assert.equal(await page.getByRole('textbox', { name: 'Message' }).inputValue(), '', 'Confirmed saved Check finding stayed in the composer');
      const reconciledText = await page.locator('[data-chat-messages]').innerText();
      assert.equal((reconciledText.match(/Review of the latest saved evidence:/g) || []).length, 2, 'Saved Check finding result was missing or duplicated');
      const paginationRequestsBefore = reviewAfter.requests;
      const paginationRunsBefore = reviewAfter.runs;
      assert(reviewAfter.message_count > 100, 'Synthetic Case history did not exceed 100 signed ledger records');
      await page.getByRole('textbox', { name: 'Message' }).evaluate(node => node.blur());
      await page.getByRole('textbox', { name: 'Message' }).focus();
      await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
      const activeChat = page.locator('[data-beeui-chat]').last();
      const historyNav = activeChat.locator('[data-chat-history-pagination]');
      assert.equal(await historyNav.evaluate(node => node.hidden), false, 'History controls are not visible to the operator');
      assert.notEqual(await historyNav.evaluate(node => getComputedStyle(node).display), 'none', 'History controls are not rendered');
      assert(await historyNav.locator('a[href*="message_page="]').count() > 0, 'Earlier history navigation is unavailable');
      const historyLink = historyNav.locator('a[href*="message_page="]').first();
      const historyTargetPage = await historyLink.evaluate(link => new URL(link.href).searchParams.get('message_page'));
      assert(historyTargetPage !== null, 'Canvas history control omitted its target page');
      const historyNavigationBefore = transitions.length;
      const historyResponse = page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname.endsWith('/api/beescan/status') && url.searchParams.get('message_page') === historyTargetPage;
      }, { timeout: 5000 }).catch(error => error);
      const beforeHistoryIds = await page.locator('[data-chat-messages] > [data-message-id]').evaluateAll(items => items.map(item => item.dataset.messageId));
      const anchorMessageId = beforeHistoryIds[0];
      await page.locator('.beeui-chat-messages').evaluate(node => { node.scrollTop = 0; node.dispatchEvent(new Event('scroll')); });
      const historyResult = await historyResponse;
      assert(!(historyResult instanceof Error), 'Scroll-up did not request earlier history: ' + (historyResult.message || 'unknown response'));
      assert(historyResult.ok(), 'History page request failed: ' + historyResult.status() + ' ' + (await historyResult.text()).slice(0, 300));
      const clickedHistoryEnvelope = await historyResult.json();
      assert(clickedHistoryEnvelope.ok === true, 'History response envelope was refused: ' + JSON.stringify(clickedHistoryEnvelope.error || clickedHistoryEnvelope).slice(0, 500));
      await page.waitForFunction(target => new URL(location.href).searchParams.get('message_page') === target, historyTargetPage);
      const afterHistoryIds = await page.locator('[data-chat-messages] > [data-message-id]').evaluateAll(items => items.map(item => item.dataset.messageId));
      assert.equal(new Set(afterHistoryIds).size, afterHistoryIds.length, 'Background history loading duplicated message IDs');
      assert.deepEqual(afterHistoryIds.slice(-beforeHistoryIds.length), beforeHistoryIds, 'Background history loading changed message order or dropped existing messages');
      assert(await page.locator('[data-chat-messages]').getByText('Archived synthetic conversation message').count() > 0, 'Scroll-up did not prepend the earlier history page');
      assert.equal(await page.locator('[data-chat-history-pagination]').evaluate(node => node.hidden), false, 'History pagination disappeared after loading an earlier page');
      assert.equal(await page.locator('#chat-message-' + anchorMessageId).count(), 1, 'History loading changed the stable message ID');
      assert.equal(new URL(page.url()).searchParams.get('message_page'), historyTargetPage, 'History navigation did not update the URL in place');
      assert.equal(await page.evaluate(() => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId), caseA, 'History navigation changed the active Case');
      assert.equal(transitions.length, historyNavigationBefore, 'History navigation caused a page transition');
      const historyPage = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&lang=en&message_page=' + encodeURIComponent(historyTargetPage));
      const historyEnvelope = await historyPage.json();
      assert(historyPage.ok() && historyEnvelope.ok, 'Case history read failed');
      assert(historyEnvelope.data.presentation.messages.some(item => /Archived synthetic conversation message/.test(item.text)), 'Case history page is unavailable');
      assert.deepEqual((await caseIdentity()), { outer: caseA, composer: caseA, url: caseA });
      await page.reload();
      await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId === id, caseA);
      assert.equal(new URL(page.url()).searchParams.get('message_page'), historyTargetPage, 'Reload lost the selected history page');
      assert.equal(await page.locator('[data-chat-history-pagination]').evaluate(node => node.hidden), false, 'Reload hid the history navigation');
      const reloadedHistoryPage = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&lang=en&message_page=' + encodeURIComponent(historyTargetPage));
      const reloadedHistoryEnvelope = await reloadedHistoryPage.json();
      assert(reloadedHistoryPage.ok() && reloadedHistoryEnvelope.data.presentation.messages.some(item => /Archived synthetic conversation message/.test(item.text)), 'Reload lost the selected history page');
      const restoredHistory = [];
      for (let pageIndex = 0; pageIndex < 20; pageIndex += 1) {
        const pageItems = await page.locator('[data-chat-messages] > [data-message-id]').evaluateAll(items => items.map(item => ({ id: item.dataset.messageId, text: item.innerText })));
        restoredHistory.push(...pageItems);
        const later = page.getByRole('link', { name: 'Later', exact: true });
        if (!(await later.count())) break;
        const previousPage = new URL(page.url()).searchParams.get('message_page');
        await later.click();
        await page.waitForFunction(previous => new URL(location.href).searchParams.get('message_page') !== previous, previousPage);
      }
      const archivedHistory = restoredHistory
        .map(item => item.text.match(/Archived synthetic conversation message ([0-9]{2})/))
        .filter(Boolean)
        .map(match => Number(match[1]));
      assert.equal(archivedHistory.length, 60, 'The browser could not navigate to every archived message after reload');
      assert.deepEqual(archivedHistory, Array.from({ length: 60 }, (_, index) => index), 'History pages changed message order');
      assert.equal(new Set(restoredHistory.map(item => item.id)).size, restoredHistory.length, 'History navigation duplicated stable message IDs');
      await page.getByRole('link', { name: 'Latest', exact: true }).click();
      await page.waitForFunction(() => !new URL(location.href).searchParams.has('message_page'));
      await page.getByRole('textbox', { name: 'Message' }).focus();
      await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
      const latestNavigationBefore = transitions.length;
      const latestResponse = page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname.endsWith('/api/beescan/status') && url.searchParams.get('run_id') === caseA && !url.searchParams.has('message_page');
      }, { timeout: 5000 }).catch(error => error);
      const latestNavigation = await page.locator('[data-chat-history-pagination] a').evaluateAll(links => links.map((link, index) => ({ index, label: link.innerText, href: link.href })));
      const latestLink = latestNavigation.find(link => !new URL(link.href).searchParams.has('message_page'));
      assert(latestLink, 'History navigation has no return-to-Latest link: ' + JSON.stringify(latestNavigation));
      await page.locator('[data-chat-history-pagination] a').nth(latestLink.index).evaluate(link => link.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window })));
      const latestResult = await latestResponse;
      assert(!(latestResult instanceof Error) && latestResult.ok(), 'Returning to Latest did not read the current Case history');
      await page.waitForFunction(() => !new URL(location.href).searchParams.has('message_page'));
      assert.equal(transitions.length, latestNavigationBefore, 'Returning to Latest caused a page transition');
      assert((await page.locator('[data-chat-messages]').innerText()).includes('Review of the latest saved evidence:'), 'Latest did not restore the current conversation');
      assert.equal(await page.locator('[data-chat-messages]').getByText('Case conversation', { exact: true }).count(), 0, 'Pagination created a synthetic message');
      const paginationAfter = await state();
      assert.deepEqual(paginationAfter.runs, paginationRunsBefore, 'History navigation created a Run');
      assert.equal(paginationAfter.requests, paginationRequestsBefore, 'History navigation made target requests');
      assert.equal(paginationAfter.visible_messages.filter(item => item.includes('Review of the latest saved evidence:')).length, 2, 'Latest did not preserve both saved read-only reviews exactly once');
      const beforeNewMessageState = await state();
      const beforeNewMessageIds = await page.locator('[data-chat-messages] > [data-message-id]').evaluateAll(items => items.map(item => item.dataset.messageId));
      await page.getByRole('textbox', { name: 'Message' }).fill('What is CSRF?');
      await page.getByRole('textbox', { name: 'Message' }).press('Enter');
      await page.waitForFunction(count => document.querySelectorAll('[data-chat-messages] > [data-message-id]').length > count, beforeNewMessageIds.length);
      await page.waitForFunction(async () => {
        const response = await fetch('/api/beescan/test-state');
        if (!response.ok) return false;
        const current = await response.json();
        return current.processing === false;
      }, null, { timeout: 10000 });
      const afterNewMessageIds = await page.locator('[data-chat-messages] > [data-message-id]').evaluateAll(items => items.map(item => item.dataset.messageId));
      const afterNewMessageState = await state();
      assert.equal(new Set(afterNewMessageIds).size, afterNewMessageIds.length, 'New Chat messages duplicated message IDs');
      assert.deepEqual(afterNewMessageState.runs, beforeNewMessageState.runs, 'Read-only Chat question created a Run');
      assert.equal(afterNewMessageState.requests, beforeNewMessageState.requests, 'Read-only Chat question made target requests');
      assert(await page.locator('[data-chat-history-pagination]').evaluate(node => node.hidden), 'Receiving a new message exposed pagination controls');
      await page.screenshot({ path: resultPath.replace(/\.json$/, '.discovery-reloaded.png'), fullPage: true });
      await page.screenshot({ path: resultPath.replace(/\.json$/, '.pagination.png'), fullPage: true });
      fs.writeFileSync(resultPath, JSON.stringify({ case_a: caseA, discovery_run: discoveryRun, review: { message_count: reviewAfter.message_count, current_ui_locale: 'en', task_locale: 'ru', summary_visible: true }, pagination: { message_count: reviewAfter.message_count, requests_before: paginationRequestsBefore, requests_after: paginationAfter.requests, runs_before: paginationRunsBefore, runs_after: paginationAfter.runs, reload_preserved_earlier_page: true, latest_return_in_place: true }, initial_nodes: initialNodes, live_node_ids: liveNodeIds, live_network_rows: liveRows.length, chat_hint_posts: chatHintPosts, readonly_review: { runs_before: reviewBefore.runs, runs_after: reviewAfter.runs, target_requests_before: reviewBefore.requests, target_requests_after: reviewAfter.requests }, transitions, screenshots: [resultPath.replace(/\.json$/, '.discovery.png'), resultPath.replace(/\.json$/, '.discovery-reloaded.png'), resultPath.replace(/\.json$/, '.pagination.png')], exceptions: errors }));
      return;
    }
    let controlsEnvelope;
    for (let attempt = 0; attempt < 20; attempt += 1) {
      controlsEnvelope = await page.evaluate(async url => {
        const response = await fetch(url, { credentials: 'same-origin' });
        return { status: response.status, body: await response.json() };
      }, '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&canvas=controls');
      if (controlsEnvelope.status !== 409 || controlsEnvelope.body.error?.code !== 'case_updating') break;
      await page.waitForTimeout(100);
    }
    assert(controlsEnvelope.status === 200 && controlsEnvelope.body.ok, 'Controls refresh failed: ' + JSON.stringify(controlsEnvelope));
    assert(!(await page.locator('body').innerText()).includes('Login requires a supported form and an active POST approval for this Case.'), 'Canvas retained the stale generic Login warning');
    const accessControl = controlsEnvelope.body.data.presentation.canvas_composer.menu.items.find(item => item.id === 'access');
    assert(accessControl && accessControl.label === 'Test Access', 'Controls refresh omitted Test Access: ' + JSON.stringify(accessControl));
    assert.equal(accessControl.action.label, 'Save and continue');
    assert.equal(accessControl.action.args.continue, 'true');
    const accessKind = accessControl.action.fields.find(field => field.name === 'kind');
    assert.equal(accessKind ? accessKind.value : accessControl.action.args.kind, 'credentials');
    await page.waitForFunction(() => {
      const submit = document.querySelector('[data-chat-composer] button[type="submit"]');
      return submit && !submit.disabled;
    }, null, { timeout: 10000 });
    const conflictCaseUrl = page.url();
    const conflictPostsBefore = actionPosts.length;
    const conflictControlsBefore = counts(caseA).controls;
    const navigationsBeforeConflict = mainFrameNavigations;
    const conflictDraft = 'Controlled stale revision draft';
    const caseConflictDraft = 'Controlled stale Case conflict draft';
    const caseUpdatingDraft = 'Controlled Case updating draft';
    let caseUpdatingActionStarted = false;
    expectedConflictMessage = conflictDraft;
    await page.route('**/api/actions/execute**', async route => {
      let body;
      try { body = route.request().postDataJSON(); } catch (_) { body = null; }
      if (route.request().method() === 'POST' && body?.action_id === 'beescan_send' && [conflictDraft, caseConflictDraft, caseUpdatingDraft].includes(body.payload?.message)) {
        if (body.payload.message === caseUpdatingDraft) caseUpdatingActionStarted = true;
        const code = body.payload.message === conflictDraft ? 'revision_conflict' : 'case_conflict';
        await route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({ ok: false, error: { code, message: 'Case state changed' } }) });
      } else await route.continue();
    });
    const conflictResponsePromise = page.waitForResponse(response => response.url().includes('/api/actions/execute') && response.request().method() === 'POST' && response.request().postData()?.includes(conflictDraft));
    await page.getByRole('textbox', { name: 'Message' }).fill(conflictDraft);
    await page.getByRole('textbox', { name: 'Message' }).press('Enter');
    const conflictResponse = await conflictResponsePromise;
    const conflictEnvelope = await conflictResponse.json();
    assert.equal(conflictResponse.status(), 409, 'Stale action HTTP status was not preserved');
    assert.equal(conflictEnvelope.error?.code, 'revision_conflict', 'Stale action error code was not preserved');
    const conflictNotice = page.locator('[data-chat-notice]');
    await conflictNotice.waitFor({ state: 'visible' });
    assert(counts(caseA).controls > conflictControlsBefore, 'Revision conflict did not reconcile controls through a read-only GET');
    assert.equal(await page.getByRole('textbox', { name: 'Message' }).inputValue(), conflictDraft, 'Revision conflict discarded the message draft');
    assert.equal(await conflictNotice.getAttribute('role'), 'alert', 'Revision conflict is not announced accessibly');
    assert.match(await conflictNotice.textContent(), /Case changed/i, 'Revision conflict did not explain the current localized refusal');
    assert.equal(actionPosts.length, conflictPostsBefore + 1, 'Revision conflict caused a blind POST retry');
    assert.equal(mainFrameNavigations, navigationsBeforeConflict, 'Revision conflict reloaded the page');
    assert.equal(page.url(), conflictCaseUrl, 'Revision conflict changed the Case URL');
    assert.equal(await conflictNotice.evaluate(node => Boolean(node.closest('[data-canvas-chat]'))), true, 'Compact Chat error rendered outside the Chat');
    await chat.evaluate(node => { node.dataset.mode = 'compact'; });
    assert.equal(await conflictNotice.isVisible(), false, 'Compact Chat must hide the security refusal');
    staleOutcome = { http_status: conflictResponse.status(), error_code: conflictEnvelope.error?.code, action_posts: actionPosts.length - conflictPostsBefore, controls_gets: counts(caseA).controls - conflictControlsBefore, no_navigation: mainFrameNavigations === navigationsBeforeConflict, draft_preserved: await page.getByRole('textbox', { name: 'Message' }).inputValue() === conflictDraft };
    await page.getByRole('textbox', { name: 'Message' }).evaluate(node => node.blur());
    await page.getByRole('textbox', { name: 'Message' }).focus();
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    await conflictNotice.waitFor({ state: 'visible' });
    assert.equal(await conflictNotice.getAttribute('role'), 'alert', 'Expanded Chat lost the accessible refusal');
    const caseConflictControlsBefore = counts(caseA).controls;
    expectedConflictMessage = caseConflictDraft;
    expectedConflictMessage = caseConflictDraft;
    const caseConflictResponsePromise = page.waitForResponse(response => response.url().includes('/api/actions/execute') && response.request().method() === 'POST' && response.request().postData()?.includes(caseConflictDraft));
    await page.getByRole('textbox', { name: 'Message' }).fill(caseConflictDraft);
    await page.getByRole('textbox', { name: 'Message' }).press('Enter');
    const caseConflictResponse = await caseConflictResponsePromise;
    const caseConflictEnvelope = await caseConflictResponse.json();
    assert.equal(caseConflictResponse.status(), 409, 'Case conflict HTTP status was not preserved');
    await page.waitForFunction(() => (document.querySelector('[data-chat-notice]')?.textContent || '').includes('Case changed'));
    assert.equal(caseConflictEnvelope.error?.code, 'case_conflict', 'Case conflict code was not preserved');
    await page.waitForFunction(() => document.querySelectorAll('[data-chat-pending]').length === 0);
    assert(counts(caseA).controls > caseConflictControlsBefore, 'Case conflict did not reconcile controls through a read-only GET');
    assert.equal(await page.getByRole('textbox', { name: 'Message' }).inputValue(), caseConflictDraft, 'Case conflict discarded the draft');
    assert.equal(actionPosts.length, conflictPostsBefore + 2, 'Case conflict caused a blind POST retry');
    assert.equal(mainFrameNavigations, navigationsBeforeConflict, 'Case conflict navigated the page');
    let updatingControlReads = 0;
    await page.route('**/api/beescan/status?*', async route => {
      const url = new URL(route.request().url());
      if (caseUpdatingActionStarted && route.request().method() === 'GET' && url.searchParams.get('canvas') === 'controls') {
        updatingControlReads += 1;
        await route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({ ok: false, error: { code: 'case_updating', message: 'Case is being updated' } }) });
      } else await route.continue();
    });
    const caseUpdatingPostsBefore = actionPosts.length;
    expectedConflictMessage = caseUpdatingDraft;
    await page.waitForFunction(() => {
      const submit = document.querySelector('[data-chat-composer] button[type="submit"]');
      return submit && !submit.disabled;
    }, null, { timeout: 10000 });
    const caseUpdatingResponsePromise = page.waitForResponse(response => response.url().includes('/api/actions/execute') && response.request().method() === 'POST' && response.request().postData()?.includes(caseUpdatingDraft));
    await page.getByRole('textbox', { name: 'Message' }).fill(caseUpdatingDraft);
    await page.getByRole('textbox', { name: 'Message' }).press('Enter');
    const caseUpdatingResponse = await caseUpdatingResponsePromise;
    const caseUpdatingEnvelope = await caseUpdatingResponse.json();
    assert.equal(caseUpdatingResponse.status(), 409, 'Synthetic action conflict status changed');
    assert.equal(caseUpdatingEnvelope.error?.code, 'case_conflict', 'Synthetic action conflict code changed');
    await page.waitForFunction(() => (document.querySelector('[data-chat-notice]')?.textContent || '').includes('Case is being updated'));
    assert(updatingControlReads > 0, '409 case_updating controls response was not exercised');
    assert.equal(await page.getByRole('textbox', { name: 'Message' }).inputValue(), caseUpdatingDraft, 'case_updating discarded the message draft');
    assert.equal(actionPosts.length, caseUpdatingPostsBefore + 1, 'case_updating caused a blind POST retry');
    assert.equal(mainFrameNavigations, navigationsBeforeConflict, 'case_updating navigated the page');
    await page.unroute('**/api/beescan/status?*');
    await page.getByRole('textbox', { name: 'Message' }).fill('');
    await page.unroute('**/api/actions/execute**');
    expectedConflictMessage = null;
    await page.locator('[data-canvas-workspace]').click({ position: { x: 20, y: 300 } });
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'compact');
    await page.getByRole('button', { name: 'Add context' }).click();
    const accessMenu = await page.getByRole('menuitem').allTextContents();
    assert(accessMenu.some(label => /test access/i.test(label)), 'Test Access action missing: ' + accessMenu.join(' | '));
    await page.getByRole('menuitem', { name: /Test Access/i }).click();
    await page.waitForFunction(() => Array.from(document.querySelectorAll('.modal.show')).some(modal => modal.querySelector('input[name="username"]') && modal.querySelector('input[name="password"]'))).catch(async error => {
      console.error('BS22_ACCESS_MODAL', JSON.stringify({ composer: await page.locator('[data-beeui-chat]').getAttribute('data-composer'), notice: await page.locator('[data-chat-notice]').textContent(), modals: await page.locator('.modal').count(), visible: (await page.locator('body').innerText()).slice(-1500), consoleErrors }));
      throw error;
    });
    let access = page.getByRole('dialog').last();
    const accessFields = await access.locator('input, select').evaluateAll(items => items.map(item => ({ name: item.name, value: item.value, required: item.required })));
    assert(accessFields.some(item => item.name === 'username') && accessFields.some(item => item.name === 'password'), 'Credential fields were not shown: ' + JSON.stringify(accessFields));
    assert.equal(await access.locator('[name="username"]').getAttribute('required'), '');
    assert.equal(await access.locator('[name="password"]').getAttribute('required'), '');
    await access.locator('[name="username"]').fill('lab-user');
    await access.locator('[name="password"]').fill('lab-password');
    const accessPostsBeforeDowngrade = accessPosts;
    const loginPostsBeforeDowngrade = baseline.posts;
    const sourceRunBeforeDowngrade = (await state()).runs[0];
    assert(sourceRunBeforeDowngrade, 'Discovery Run is unavailable before Test Access');
    let downgradeApplied = false;
    let downgradeArmed = false;
    let downgradeControlsResponses = 0;
    await page.route('**/api/beescan/status?*', async route => {
      const url = new URL(route.request().url());
      if (!downgradeArmed || downgradeApplied || url.searchParams.get('run_id') !== caseA || url.searchParams.get('canvas') !== 'controls') return route.continue();
      const response = await route.fetch();
      const envelope = await response.json();
      const composer = envelope.data?.presentation?.canvas_composer;
      const accessActions = [
        ...(composer?.menu?.items || []).map(item => item.action),
        ...(composer?.chips || []).flatMap(chip => [chip.edit, chip.remove]),
      ].filter(action => action?.action_id === 'beescan_access');
      assert(accessActions.length, 'Downgrade fixture could not find authoritative Test Access controls');
      downgradeControlsResponses += 1;
      accessActions.forEach(action => {
        action.args.continue = 'false';
        delete action.args.source_run_id;
        action.label = 'Save access';
      });
      composer.menu.items.filter(item => item.action?.action_id === 'beescan_access').forEach(item => { item.label = 'Test Access'; });
      downgradeApplied = true;
      await route.fulfill({ response, body: JSON.stringify(envelope) });
    });
    downgradeArmed = true;
    await access.getByRole('button', { name: 'Save and continue' }).click();
    try {
      await page.waitForFunction(() => /Automatic continuation is unavailable now\. Access was not submitted\./.test(document.querySelector('.modal.show [role="alert"]')?.textContent || ''), null, { timeout: 8000 });
    } catch (error) {
      const diagnostic = await page.evaluate(() => {
        const root = document.querySelector('[data-beeui-chat]');
        const composer = JSON.parse(root?.getAttribute('data-composer') || 'null');
        return {
          modal_open: Boolean(document.querySelector('.modal.show')),
          alert_text: document.querySelector('.modal.show [role="alert"]')?.textContent || '',
          access_controls: composer?.menu?.items?.filter(item => item.action?.action_id === 'beescan_access').map(item => ({ label: item.action.label, continue: item.action.args.continue, source_run_id: item.action.args.source_run_id })) || [],
          access_chip_controls: composer?.chips?.flatMap(chip => [chip.edit, chip.remove]).filter(action => action?.action_id === 'beescan_access').map(action => ({ label: action.label, continue: action.args.continue, source_run_id: action.args.source_run_id })) || [],
        };
      });
      throw new Error('Downgrade refusal did not appear: ' + JSON.stringify({ diagnostic, downgradeApplied, downgradeControlsResponses, access_posts: accessPosts - accessPostsBeforeDowngrade, login_posts: (await state()).posts - loginPostsBeforeDowngrade, cause: error.message }));
    }
    downgradeArmed = false;
    await page.unroute('**/api/beescan/status?*');
    assert(downgradeApplied, 'The authoritative controls downgrade fixture was not applied');
    assert.match(await access.getByRole('alert').innerText(), /Automatic continuation is unavailable now\. Access was not submitted\./);
    assert.equal(accessPosts, accessPostsBeforeDowngrade, 'A Test Access POST was sent after continuation became unavailable');
    assert.equal((await state()).posts, loginPostsBeforeDowngrade, 'The downgrade attempt caused a Login POST');
    assert.equal(await access.locator('[name="password"]').inputValue(), '', 'The rejected downgrade retained credentials in the form');
    assert(!(await page.content()).includes('lab-password'), 'Rejected credentials leaked into the rendered HTML');
    assert.equal((await caseIdentity()).outer, caseA, 'The downgrade attempt changed the current Case');
    const controlsAfterDowngrade = JSON.parse(await page.locator('[data-beeui-chat]').getAttribute('data-composer'));
    const restoredAccess = controlsAfterDowngrade.menu.items.find(item => item.action?.action_id === 'beescan_access');
    assert(restoredAccess, 'Fresh Test Access was not restored in the current page');
    assert.equal(restoredAccess.action.args.continue, 'true', 'The current page did not restore the authorized continuation action');
    assert.equal(restoredAccess.action.args.source_run_id, sourceRunBeforeDowngrade, 'The refreshed continuation lost its Discovery provenance');
    await access.getByRole('button', { name: /close|cancel/i }).click();
    await access.waitFor({ state: 'hidden' });
    await page.getByRole('button', { name: 'Add context' }).click();
    await page.getByRole('menuitem', { name: /Test Access/i }).click();
    await page.waitForFunction(() => Array.from(document.querySelectorAll('.modal.show')).some(modal => modal.querySelector('input[name="username"]') && modal.querySelector('input[name="password"]')));
    access = page.getByRole('dialog').last();
    await access.locator('[name="username"]').fill('lab-user');
    await access.locator('[name="password"]').fill('lab-password');
    const bumpAccessRevision = async mode => page.evaluate(async nextMode => {
      const root = document.querySelector('[data-beeui-chat]');
      const composer = JSON.parse(root.getAttribute('data-composer') || 'null');
      const contextAction = composer?.menu?.items?.find(item => item.id === 'target')?.action;
      if (!contextAction) throw new Error('Current Case context action is unavailable');
      const csrfResponse = await fetch('/auth/csrf', { credentials: 'same-origin' });
      const csrf = await csrfResponse.json();
      const response = await fetch('/api/actions/execute?lang=en', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf.data?.csrf_token || '' },
        body: JSON.stringify({
          action_id: contextAction.action_id,
          payload: { ...contextAction.args, key: 'mode', value: nextMode },
        }),
      });
      return { status: response.status, envelope: await response.json() };
    }, mode);
    const accessRevisionBump = await bumpAccessRevision('standard');
    assert(accessRevisionBump.status === 200 && accessRevisionBump.envelope.ok, 'Could not create a controlled Case revision change before Test Access: ' + JSON.stringify({ status: accessRevisionBump.status, code: accessRevisionBump.envelope.error?.code }));
    const completionGate = await page.request.post(base + '/api/beescan/test-arm-completion');
    assert(completionGate.ok(), 'Could not arm delayed completion fixture');
    completionGateArmed = true;
    await page.route('**/api/actions/execute**', async route => {
      const body = route.request().postDataJSON();
      if (body.action_id !== 'beescan_access' || accessConflictInjected) return route.continue();
      accessConflictInjected = true;
      const revisionChange = await bumpAccessRevision('standard');
      assert(revisionChange.status === 200 && revisionChange.envelope.ok, 'Could not create the controlled revision race before the Login POST');
      return route.continue();
    });
    expectedAccessConflict = true;
    await access.getByRole('button', { name: 'Save and continue' }).click();
    await access.getByRole('alert').waitFor({ state: 'visible' });
    assert.match(await access.getByRole('alert').innerText(), /Case changed before submission/i, 'Revision conflict did not ask for explicit confirmation with refreshed controls');
    assert.equal(await access.locator('[name="password"]').inputValue(), 'lab-password', 'Definitive pre-action revision conflict discarded the credentials before reconfirmation');
    assert.equal(await access.getByRole('button', { name: 'Save and continue' }).isDisabled(), false, 'Revision conflict did not allow safe reconfirmation');
    expectedAccessConflict = false;
    await access.getByRole('button', { name: 'Save and continue' }).click();
    await access.waitFor({ state: 'hidden' });
    assert(!(await page.content()).includes('lab-password'), 'Login credentials leaked into the rendered HTML');
    await page.unroute('**/api/actions/execute**');
    assert(!(await page.locator('[data-chat-notice]').innerText()).includes('Действие отклонено'), 'Successful Test Access showed the generic refusal');
    let delayedCompletionObserved = false;
    while (Date.now() < until) {
      const current = await state();
      const entry = { at: Date.now() - started, runs: current.runs.length, cookie: current.cookie, status: current.status, form: current.login_form, posts: current.posts };
      if (!transitions.length || JSON.stringify({ ...entry, at: 0 }) !== JSON.stringify({ ...transitions.at(-1), at: 0 })) transitions.push(entry);
      if (current.completion_delayed) {
        const expectedStatus = process.env.BEEAGENT_LIFECYCLE_HISTORY_ONLY === '1' ? 'PARTIAL' : 'CANDIDATE';
        assert.equal(current.status, expectedStatus, 'Delayed fixture did not expose the authenticated Run status');
        assert.equal(current.processing, true, 'Terminal Run stopped processing before the ledger save');
        assert.equal(current.presentation_complete, false, 'Presentation completed before the ledger save');
        await page.waitForFunction(() => {
          const waiting = document.querySelector('[data-canvas-chat-waiting]');
          return waiting && !waiting.hidden;
        }, null, { timeout: 3000 });
        delayedCompletionObserved = true;
        const released = await page.request.post(base + '/api/beescan/test-release-completion');
        assert(released.ok(), 'Could not release delayed completion fixture');
        completionGateArmed = false;
      }
      if (!authenticatedGraph && current.runs.length === 2 && current.status === 'RUNNING') {
        const childRun = current.runs[1];
        try {
          const synchronized = await waitForRenderedGraphProjection();
          authenticatedGraph = { at: Date.now() - started, case_id: caseA, status: current.status, run_id: childRun, ...synchronized };
          await page.screenshot({ path: resultPath.replace(/\.json$/, '.authenticated.png'), fullPage: true });
        } catch (error) {
          const response = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&canvas=graph');
          const envelope = await response.json();
          childGraphSyncFailure = {
            at: Date.now() - started,
            run_id: childRun,
            http_status: response.status(),
            graph_nodes: envelope.data?.presentation?.canvas_graph?.nodes?.map(node => node.id) || [],
            dom_node_ids: await page.locator('[data-graph-node]').evaluateAll(items => items.map(item => item.getAttribute('data-graph-node'))),
            renderer_ready: await page.evaluate(() => {
              const section = document.querySelector('[data-beeui-research]');
              return Boolean(section?.beeuiUpdateGraph && !section.querySelector('[data-graph-canvas]')?.hidden && window.cytoscape);
            }),
            renderer_fingerprint: await page.locator('[data-beeui-research]').evaluate(node => node.beeuiGraphFingerprint || null),
            error: error.message,
          };
        }
      }
      if (current.runs.length === 2 && current.cookie && !current.processing && ['PARTIAL', 'CANDIDATE'].includes(current.status)) break;
      await page.waitForTimeout(200);
    }
    const authenticatedDiscovery = await state();
    assert.equal(authenticatedDiscovery.runs.length, 2, 'Login did not create its authenticated continuation Run');
    assert.equal(authenticatedDiscovery.cookie, true, 'Authenticated session was not confirmed');
    const expectedDiscoveryStatus = process.env.BEEAGENT_LIFECYCLE_HISTORY_ONLY === '1' ? 'PARTIAL' : 'CANDIDATE';
    assert.equal(authenticatedDiscovery.status, expectedDiscoveryStatus, 'Authenticated discovery status did not match the initial authorized task');
    assert(delayedCompletionObserved, 'The browser did not observe terminal status while the signed Case ledger save was delayed');
    if (process.env.BEEAGENT_LIFECYCLE_HISTORY_ONLY === '1') {
      assert.equal(authenticatedDiscovery.runs.length, 2, 'Login did not continue the same Case');
      assert.equal(authenticatedDiscovery.posts, baseline.posts + 1, 'Login credentials were posted more than once');
      assert.equal(authenticatedDiscovery.presentation_complete, true, 'Terminal Case projection did not complete after ledger save');
      await page.waitForFunction(() => document.querySelector('[data-canvas-chat-waiting]')?.hidden === true, null, { timeout: 8000 });
      await page.waitForFunction(() => {
        const messages = [...(document.querySelector('[data-chat-messages]')?.children || [])];
        return messages.some(message => message.innerText.includes('Authentication: confirmed') &&
          message.innerText.includes('Checked: GET /account'));
      }, null, { timeout: 8000 });
      assert.equal(await page.locator('[data-canvas-chat-waiting]').evaluate(node => node.hidden), true, 'Terminal Run left the Canvas animation active');
      const terminalSummary = await page.locator('[data-chat-messages]').innerText();
      assert(terminalSummary.includes('Authentication: confirmed') && terminalSummary.includes('Checked: GET /account'), 'Saved terminal summary is not visible without reload');
      await page.waitForFunction(() => {
        const value = document.querySelector('[data-beeui-chat]')?.getAttribute('data-composer');
        return value && JSON.parse(value).chips.some(chip => chip.id === 'cookie');
      }, null, { timeout: 8000 });
      const confirmedComposer = JSON.parse(await page.locator('[data-beeui-chat]').getAttribute('data-composer'));
      const confirmedControlsResponse = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&lang=en&canvas=controls');
      const confirmedControlsEnvelope = await confirmedControlsResponse.json();
      const confirmedControlChips = confirmedControlsEnvelope.data.presentation.canvas_composer.chips;
      assert(confirmedComposer.chips.some(chip => chip.id === 'cookie'), 'Login did not refresh the Cookie chip without reload: ' + JSON.stringify({ rendered: confirmedComposer.chips.map(chip => chip.id), authoritative: confirmedControlChips.map(chip => chip.id) }));
      assert(confirmedComposer.chips.some(chip => chip.id === 'profile' && chip.label.includes('fixture-single-session-profile')), 'Login did not refresh the profile chip without reload');
      const postsBeforeKeep = authenticatedDiscovery.posts;
      await page.getByRole('textbox', { name: 'Message' }).focus();
      await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
      await page.locator('[data-chip-id="profile"] button').first().click();
      const keepDialog = page.getByRole('dialog').last();
      await keepDialog.waitFor({ state: 'visible' });
      assert.equal(await keepDialog.locator('[name="kind"]').inputValue(), 'keep', 'Test Access editor did not default to keeping the confirmed session');
      assert.equal(await keepDialog.locator('[name="profile"]').inputValue(), 'fixture-single-session-profile', 'Test Access editor omitted the active approved profile');
      await keepDialog.getByRole('button', { name: /Save access/i }).click();
      await keepDialog.waitFor({ state: 'hidden' });
      const afterKeep = await state();
      assert.equal(afterKeep.cookie, true, 'Saving the unchanged Test Access profile removed the Cookie');
      assert.equal(afterKeep.posts, postsBeforeKeep, 'Editing Test Access repeated Login POST');
      await waitForRenderedGraphProjection();
      const currentIds = await page.locator('[data-graph-node]').evaluateAll(items => items.map(item => item.getAttribute('data-graph-node')));
      await page.getByRole('textbox', { name: 'Message' }).focus();
      await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
      const activeChat = page.locator('[data-beeui-chat]').last();
      const historyNav = activeChat.locator('[data-chat-history-pagination]');
      assert.equal(await historyNav.evaluate(node => node.hidden), true, 'Chat exposes page navigation');
      assert.equal((await historyNav.innerText()).trim(), '', 'Hidden history metadata is rendered as visible page labels');
      const collectHistory = () => ({ messageIds: new Set(), executionCardIds: new Set(), archivedIndexes: new Set() });
      const recordHistoryWindow = async history => {
        const messages = await activeChat.locator('[data-chat-messages] > [data-message-id]')
          .evaluateAll(items => items.map(item => ({ id: item.dataset.messageId, text: item.innerText })));
        assert.equal(new Set(messages.map(item => item.id)).size, messages.length, 'A rendered history window duplicated stable message IDs');
        messages.forEach(item => {
          history.messageIds.add(item.id);
          const archived = item.text.match(/Archived synthetic conversation message ([0-9]{2})/);
          if (archived) history.archivedIndexes.add(Number(archived[1]));
        });
        const executionIds = await activeChat.locator('[data-chat-messages] [data-execution-name]')
          .evaluateAll(items => items.map(item => item.closest('[data-message-id]')?.dataset.messageId).filter(Boolean));
        executionIds.forEach(id => history.executionCardIds.add(id));
      };
      const historyBeforeReload = collectHistory();
      await recordHistoryWindow(historyBeforeReload);
      for (let index = 0; index < 20; index += 1) {
        const currentPage = new URL(page.url()).searchParams.get('message_page');
        const currentNumber = currentPage === null ? Number.MAX_SAFE_INTEGER : Number(currentPage);
        const canLoadOlder = await historyNav.locator('a[href*="message_page="]').evaluateAll((links, current) =>
          links.some(link => Number(new URL(link.href).searchParams.get('message_page')) < current), currentNumber);
        if (!canLoadOlder) break;
        await activeChat.locator('.beeui-chat-messages').evaluate(node => {
          node.scrollTop = 0;
          node.dispatchEvent(new Event('scroll'));
        });
        await page.waitForFunction(previous => new URL(location.href).searchParams.get('message_page') !== previous, currentPage, { timeout: 8000 });
        await recordHistoryWindow(historyBeforeReload);
      }
      assert.equal(new URL(page.url()).searchParams.get('message_page'), '0', 'Scrolling did not restore the earliest history window');
      const lifecycleUrl = new URL(page.url());
      lifecycleUrl.searchParams.delete('message_page');
      await page.goto(lifecycleUrl.href);
      await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId === id, caseA);
      assert.equal(new URL(page.url()).searchParams.has('message_page'), false, 'Case reopen retained an obsolete page selector');
      const lifecycleCaseId = await page.evaluate(() => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId);
      assert.equal(lifecycleCaseId, caseA, 'Reopen changed the active Case');
      await page.reload();
      await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId === id, caseA);
      assert.equal(new URL(page.url()).searchParams.has('message_page'), false, 'Reload did not restore the continuous chat URL');
      await page.getByRole('textbox', { name: 'Message' }).focus();
      await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
      assert.equal(await page.locator('[data-chat-history-pagination]').evaluate(node => node.hidden), true, 'Reload exposed page navigation');
      await waitForRenderedGraphProjection();
      const reloadedNodeIds = await page.locator('[data-graph-node]').evaluateAll(items => items.map(item => item.getAttribute('data-graph-node')));
      assert(currentIds.every(id => reloadedNodeIds.includes(id)), 'Reload changed or removed existing graph node IDs');
      const historyAfterReload = collectHistory();
      await recordHistoryWindow(historyAfterReload);
      for (let index = 0; index < 20; index += 1) {
        const currentPage = new URL(page.url()).searchParams.get('message_page');
        const currentNumber = currentPage === null ? Number.MAX_SAFE_INTEGER : Number(currentPage);
        const canLoadOlder = await page.locator('[data-chat-history-pagination] a[href*="message_page="]').evaluateAll((links, current) =>
          links.some(link => Number(new URL(link.href).searchParams.get('message_page')) < current), currentNumber);
        if (!canLoadOlder) break;
        await activeChat.locator('.beeui-chat-messages').evaluate(node => {
          node.scrollTop = 0;
          node.dispatchEvent(new Event('scroll'));
        });
        await page.waitForFunction(previous => new URL(location.href).searchParams.get('message_page') !== previous, currentPage, { timeout: 8000 });
        await recordHistoryWindow(historyAfterReload);
      }
      const archivedIndexes = [...historyAfterReload.archivedIndexes].sort((left, right) => left - right);
      assert.deepEqual(archivedIndexes, Array.from({ length: 60 }, (_, index) => index), 'Reload-accessible history omitted or reordered archived messages');
      assert(historyBeforeReload.executionCardIds.size > 0, 'The Case had no execution cards before reload');
      assert.deepEqual([...historyAfterReload.messageIds].sort(), [...historyBeforeReload.messageIds].sort(), 'Reload changed the available stable message IDs');
      assert.deepEqual([...historyAfterReload.executionCardIds].sort(), [...historyBeforeReload.executionCardIds].sort(), 'History navigation or reload lost execution cards');
      const latestUrl = new URL(page.url());
      latestUrl.searchParams.delete('message_page');
      await page.goto(latestUrl.href);
      await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId === id, caseA);
      assert.equal(await page.evaluate(() => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId), caseA, 'History navigation changed the active Case');
      assert.equal((await state()).runs.length, 2, 'Reload changed the completed Run history');
      const reloadedTerminalSummary = await page.locator('[data-chat-messages]').innerText();
      assert(reloadedTerminalSummary.includes('Authentication: confirmed') && reloadedTerminalSummary.includes('Checked: GET /account'), 'Reload lost the terminal summary');
      const renderedHtml = await page.locator('html').evaluate(node => node.outerHTML);
      for (const secret of ['lab-password', 'sid=controlled', 'controlled-single-session-token']) {
        assert(!renderedHtml.includes(secret), 'A test secret leaked into the rendered HTML');
      }
      assert.equal(errors.length, 0, 'Browser page errors occurred: ' + JSON.stringify(errors));
      const safeConsoleErrors = JSON.stringify(consoleErrors);
      for (const secret of ['lab-password', 'sid=controlled', 'controlled-single-session-token']) {
        assert(!safeConsoleErrors.includes(secret), 'A test secret leaked into browser diagnostics');
      }
      fs.writeFileSync(resultPath, JSON.stringify({ lifecycle_history: {
        case_id: caseA,
        terminal_status: authenticatedDiscovery.status,
        login_post_delta: authenticatedDiscovery.posts - baseline.posts,
        completion_delay_observed: delayedCompletionObserved,
        final_message_visible: true,
        archived_message_indexes: archivedIndexes,
        execution_card_count: historyAfterReload.executionCardIds.size,
        execution_cards_preserved: JSON.stringify([...historyAfterReload.executionCardIds].sort()) === JSON.stringify([...historyBeforeReload.executionCardIds].sort()),
        history_ids_unique: true,
        reload_kept_case: true,
        run_count_after_reload: (await state()).runs.length,
        graph_node_ids_stable: true,
        secrets_redacted_from_html: true,
      }, exceptions: errors, console_errors: consoleErrors }));
      return;
    }
    assert.equal(actionPosts.length, discoveryPostsBefore + 8, 'Initial Discovery, controlled revision refusal, two controlled Case refusals, Test Access revision updates, one stale Test Access refusal, and one confirmed Test Access were not each submitted exactly once');
    const followupTask = discoveryTask;
    const syncWarmup = 'What is CSRF?';
    await page.waitForFunction(async () => {
      const chat = document.querySelector('[data-beeui-chat]');
      const composer = JSON.parse(chat?.getAttribute('data-composer') || 'null');
      if (!composer?.args?.case_id || !composer.args.revision) return false;
      const url = new URL('/api/beescan/status', location.origin);
      url.searchParams.set('run_id', composer.args.case_id);
      url.searchParams.set('lang', document.documentElement.lang === 'ru' ? 'ru' : 'en');
      url.searchParams.set('canvas', 'controls');
      const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
      const envelope = await response.json();
      return response.ok && envelope?.ok === true &&
        String(envelope.data?.revision) === composer.args.revision;
    }, null, { timeout: 10000 });
    await page.waitForFunction(() => {
      const submit = document.querySelector('[data-beeui-chat] [data-chat-composer] button[type="submit"]');
      return submit && !submit.disabled;
    }, null, { timeout: 10000 });
    let warmupPostObserved = false;
    let controlsDelayUsed = false;
    let controlsRevision;
    let releaseControlsRead;
    let controlsReadHeld;
    const controlsHeld = new Promise(resolve => { controlsReadHeld = resolve; });
    await page.route('**/api/beescan/status?*', async route => {
      const url = new URL(route.request().url());
      if (route.request().method() === 'GET' && url.searchParams.get('run_id') === caseA &&
          url.searchParams.get('canvas') === 'controls' && warmupPostObserved && !controlsDelayUsed) {
        const response = await route.fetch();
        const body = await response.text();
        const envelope = JSON.parse(body);
        if (!envelope.data?.presentation?.canvas_composer) {
          await route.fulfill({ response, body });
          return;
        }
        controlsDelayUsed = true;
        controlsRevision = envelope.data.revision;
        controlsReadHeld();
        await new Promise(resolve => { releaseControlsRead = resolve; });
        await route.fulfill({ response, body });
        return;
      }
      await route.continue();
    });
    page.on('request', request => {
      if (request.url().includes('/api/actions/execute') && request.method() === 'POST') {
        try {
          const body = request.postDataJSON();
          if (body?.action_id === 'beescan_send' && body.payload?.message === syncWarmup) warmupPostObserved = true;
        } catch (_) {}
      }
    });
    const warmupResponsePromise = page.waitForResponse(response => {
      if (!response.url().includes('/api/actions/execute') || response.request().method() !== 'POST') return false;
      try { return response.request().postDataJSON()?.payload?.message === syncWarmup; }
      catch (_) { return false; }
    }, { timeout: 15000 });
    await page.getByRole('textbox', { name: 'Message' }).fill(syncWarmup);
    await page.getByRole('textbox', { name: 'Message' }).press('Enter');
    const warmupResponse = await warmupResponsePromise;
    assert.equal(warmupResponse.status(), 200, 'Read-only controls-sync warm-up was refused');
    await controlsHeld;
    assert(controlsDelayUsed, 'The post-submit Controls GET was not delayed');
    assert(controlsRevision, 'The delayed Controls GET omitted its revision');
    const followupPostsBefore = actionPosts.length;
    const followupMessagesBefore = chatPosts.length;
    const syncWindow = await page.evaluate(() => {
      const chat = document.querySelector('[data-beeui-chat]');
      return {
        submitDisabled: chat.querySelector('[data-chat-composer] button[type="submit"]')?.disabled,
      };
    });
    assert.deepEqual(syncWindow, { submitDisabled: true }, JSON.stringify(syncWindow));
    await page.getByRole('textbox', { name: 'Message' }).fill(followupTask);
    await page.getByRole('textbox', { name: 'Message' }).press('Enter');
    const blockedFollowup = await page.evaluate(() => ({
      reason: document.querySelector('[data-chat-notice]')?.dataset.submitBlockReason,
      noticeRole: document.querySelector('[data-chat-notice]')?.getAttribute('role'),
      notice: document.querySelector('[data-chat-notice]')?.textContent,
      draftPreserved: document.querySelector('[data-chat-composer] textarea[name="message"]')?.value.length > 0,
      submitDisabled: document.querySelector('[data-chat-composer] button[type="submit"]')?.disabled,
    }));
    assert.deepEqual(blockedFollowup, {
      reason: 'controls_syncing',
      noticeRole: 'alert',
      notice: 'Case controls are updating. Your draft is preserved; retry after they finish.',
      draftPreserved: true,
      submitDisabled: true,
    }, JSON.stringify(blockedFollowup));
    assert.equal(actionPosts.length, followupPostsBefore, 'A submit attempted while controls were syncing sent a POST');
    const controlsResponse = page.waitForResponse(response => {
      if (!response.url().includes('/api/beescan/status?') || response.request().method() !== 'GET') return false;
      const url = new URL(response.url());
      return url.searchParams.get('run_id') === caseA && url.searchParams.get('canvas') === 'controls';
    }, { timeout: 10000 });
    releaseControlsRead();
    await controlsResponse;
    await page.waitForFunction(async () => {
      const chat = document.querySelector('[data-beeui-chat]');
      const composer = JSON.parse(chat?.getAttribute('data-composer') || 'null');
      const submit = chat?.querySelector('[data-chat-composer] button[type="submit"]');
      return composer?.args?.revision && submit && !submit.disabled;
    }, null, { timeout: 10000 }).catch(async () => {
      const diagnostic = await page.evaluate(() => {
        const chat = document.querySelector('[data-beeui-chat]');
        const composer = JSON.parse(chat?.getAttribute('data-composer') || 'null');
        const submit = chat?.querySelector('[data-chat-composer] button[type="submit"]');
        const notice = chat?.querySelector('[data-chat-notice]');
        return {
          revisionPresent: Boolean(composer?.args?.revision),
          composerDisabled: composer?.disabled,
          submitDisabled: submit?.disabled,
          noticeReason: notice?.dataset.submitBlockReason,
          syncError: notice?.dataset.canvasSyncError,
          currentCase: chat?.closest('[data-canvas-workspace]')?.dataset.workspaceCaseId === composer?.args?.case_id,
        };
      });
      throw new Error('Controls did not recover after read: ' + JSON.stringify(diagnostic));
    });
    const followupUntil = Date.now() + 55000;
    await page.waitForFunction(() => {
      const chat = document.querySelector('[data-beeui-chat]');
      const composer = JSON.parse(chat?.getAttribute('data-composer') || 'null');
      return Boolean(chat?.beeuiChatCleanup) && composer?.submit_on_enter === true;
    }, null, { timeout: 10000 });
    await page.evaluate(() => {
      window.__bs22FollowupEvents = [];
      const input = document.querySelector('[data-beeui-chat] textarea[name="message"]');
      const form = input?.form;
      input?.addEventListener('keydown', event => {
        if (event.key === 'Enter') queueMicrotask(() => window.__bs22FollowupEvents.push({ kind: 'keydown', defaultPrevented: event.defaultPrevented }));
      }, true);
      form?.addEventListener('submit', event => window.__bs22FollowupEvents.push({ kind: 'submit', defaultPrevented: event.defaultPrevented }), true);
    });
    await page.getByRole('textbox', { name: 'Message' }).fill(followupTask);
    await page.waitForFunction(() => {
      const submit = document.querySelector('[data-beeui-chat] [data-chat-composer] button[type="submit"]');
      return submit && !submit.disabled;
    }, null, { timeout: 10000 });
    const followupResponsePromise = page.waitForResponse(response =>
      response.url().includes('/api/actions/execute') && response.request().method() === 'POST', { timeout: 15000 });
    await page.getByRole('textbox', { name: 'Message' }).press('Enter');
    let followupResponse;
    try {
      followupResponse = await followupResponsePromise;
    } catch (error) {
      const submissionState = await page.evaluate(() => {
        const chat = document.querySelector('[data-beeui-chat]');
        const form = chat?.querySelector('[data-chat-composer]');
        const input = form?.querySelector('textarea[name="message"]');
        const submit = form?.querySelector('button[type="submit"]');
        return {
          caseId: JSON.parse(chat?.getAttribute('data-composer') || 'null')?.args?.case_id,
          initialized: Boolean(chat?.beeuiChatCleanup),
          submitOnEnter: JSON.parse(chat?.getAttribute('data-composer') || 'null')?.submit_on_enter,
          chatCount: document.querySelectorAll('[data-beeui-chat]').length,
          visibleChatCount: Array.from(document.querySelectorAll('[data-beeui-chat]')).filter(node => node.getClientRects().length > 0).length,
          historyPage: new URL(location.href).searchParams.get('message_page'),
          messageLength: input?.value.length ?? null,
          submitDisabled: submit?.disabled ?? null,
          submitAriaDisabled: submit?.getAttribute('aria-disabled'),
          pendingBubbles: chat?.querySelectorAll('[data-chat-pending]').length ?? 0,
          noticePresent: Boolean(chat?.querySelector('[data-chat-notice]')?.textContent?.trim()),
          followupEvents: window.__bs22FollowupEvents || [],
        };
      });
      console.error('SAFE_FOLLOWUP_SUBMISSION_STATE', JSON.stringify(submissionState));
      throw error;
    }
    assert.equal(followupResponse.status(), 200, 'Follow-up Discovery did not return HTTP 200');
    const followupEnvelope = await followupResponse.json();
    assert(followupEnvelope.ok, 'Follow-up Discovery action was refused');
    await page.unroute('**/api/beescan/status?*');
    while (Date.now() < followupUntil) {
      const current = await state();
      const entry = { at: Date.now() - started, runs: current.runs.length, cookie: current.cookie, status: current.status, form: current.login_form, posts: current.posts };
      if (!transitions.length || JSON.stringify({ ...entry, at: 0 }) !== JSON.stringify({ ...transitions.at(-1), at: 0 })) transitions.push(entry);
      if (current.runs.length === 3 && current.cookie && !current.processing && current.status === 'CANDIDATE') { final = current; break; }
      await page.waitForTimeout(200);
    }
    assert.equal(actionPosts.length, followupPostsBefore + 1, 'The repeated authorized Discovery task was not submitted exactly once');
    assert.deepEqual(chatPosts.slice(followupMessagesBefore), [followupTask], 'The follow-up Discovery task changed or duplicated');
    assert(final, 'The same authorized IDOR task did not preserve its Candidate after continuation');
    assert.equal(authenticatedDiscovery.status, 'CANDIDATE', 'Test Access continuation did not produce a Candidate for the original IDOR task');
    const synchronized = await waitForRenderedGraphProjection();
    authenticatedGraph = {
      at: Date.now() - started,
      case_id: caseA,
      status: final.status,
      run_id: final.runs[1],
      ...synchronized,
      node_ids: await page.locator('[data-graph-node]').evaluateAll(items => items.map(item => item.getAttribute('data-graph-node'))),
    };
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.authenticated.png'), fullPage: true });
    assert(authenticatedGraph.node_ids.every(id => id.startsWith('entity:')), 'Authenticated Run graph projection was not rendered: ' + JSON.stringify(childGraphSyncFailure));
    assert.equal(final.runs.length, 3, 'Expected Discovery, linked Login continuation, and explicit same-Case follow-up Runs');
    const completedProjectionResponse = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA));
    const completedProjection = await completedProjectionResponse.json();
    assert(completedProjectionResponse.ok() && completedProjection.read_only === true, 'Completed Run projection was not readable');
    const terminalCards = completedProjection.data.presentation.messages.filter(message => message.kind === 'execution');
    assert(terminalCards.length > 0, 'Completed Case has no execution cards');
    assert(terminalCards.every(message => !['RUNNING', 'QUEUED'].includes(message.execution?.status)), 'A terminal Run still projects as active');
    assert(terminalCards.every(message => message.execution?.progress == null), 'A terminal execution card retained progress');
    assert.equal(final.posts, baseline.posts + 1);
    await page.getByRole('button', { name: 'Overview', exact: true }).click();
    await page.waitForFunction(() => {
      const panel = document.querySelector('[data-workspace-panel="overview"]');
      const values = panel && Array.from(panel.querySelectorAll('.datagrid-item')).map(item => item.innerText);
      return values && values.some(value => /Runs\s*3/i.test(value));
    }, null, { timeout: 12000 });
    const refreshedOverviewResponse = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&lang=en&canvas=overview');
    const refreshedOverviewEnvelope = await refreshedOverviewResponse.json();
    assert(refreshedOverviewResponse.ok() && refreshedOverviewEnvelope.read_only && refreshedOverviewEnvelope.data.case_id === caseA, 'Overview refresh was not a same-Case read');
    const overviewItems = refreshedOverviewEnvelope.data.presentation.canvas_overview.items;
    assert.equal(overviewItems.find(item => item.label === 'Runs').value, 3, JSON.stringify({ final, overviewItems }));
    assert.equal(overviewItems.find(item => item.label === 'Confirmed HTTP requests').value, refreshedOverviewEnvelope.data.summary.request_count_confirmed);
    assert.equal(overviewItems.find(item => item.label === 'Request count accuracy').value, refreshedOverviewEnvelope.data.summary.request_count_exact ? 'Exact' : 'Partial');
    const refreshedControls = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&lang=en&canvas=controls');
    const refreshedControlsEnvelope = await refreshedControls.json();
    const refreshedAccess = refreshedControlsEnvelope.data.presentation.canvas_composer.menu.items.find(item => item.id === 'access');
    assert(refreshedAccess && refreshedAccess.action.args.case_id === caseA, 'Fresh controls lost same-Case access action');
    assert.equal(
      refreshedControlsEnvelope.data.presentation.canvas_composer.hint_state,
      'finding_available',
      JSON.stringify({
        context: (refreshedControlsEnvelope.data.presentation.context?.sections || []).map(section => ({
          id: section.id,
          items: (section.items || []).map(item => ({ id: item.id, value: item.value })),
        })),
        messages: refreshedControlsEnvelope.data.presentation.messages.map(message => ({
          kind: message.kind,
          name: message.name,
          status: message.status,
          outcome: message.result?.outcome,
        })),
      }),
    );
    assert(!(await page.locator('body').innerText()).includes('Login requires a supported form and an active POST approval for this Case.'), 'Confirmed Login retained stale guidance');
    const postsBeforeResultsRefresh = actionPosts.length;
    await page.getByRole('textbox', { name: 'Message' }).focus();
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    await page.getByRole('button', { name: 'Show Results' }).click();
    await page.waitForFunction(() => {
      const panel = document.querySelector('[data-workspace-panel="results"]');
      return panel && !panel.hidden && panel.querySelector('.list-group');
    });
    assert.equal(actionPosts.length, postsBeforeResultsRefresh, 'Opening Results submitted a POST');
    assert.equal((await state()).runs.length, 3, 'Opening Results changed Run count');
    const resultsResponse = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&lang=en&canvas=results');
    const resultsEnvelope = await resultsResponse.json();
    assert(resultsResponse.ok() && resultsEnvelope.read_only && resultsEnvelope.data.case_id === caseA, 'Results refresh was not a same-Case read');
    const savedResultsQuestion = 'What did the saved discovery observations say about /account?';
    const savedQuestionBefore = await state();
    const savedQuestionPostsBefore = actionPosts.length;
    const savedQuestionMessagesBefore = chatPosts.length;
    await page.getByRole('textbox', { name: 'Message' }).fill(savedResultsQuestion);
    await page.getByRole('textbox', { name: 'Message' }).press('Enter');
    await page.waitForFunction(value => {
      const messages = document.querySelector('[data-chat-messages]')?.innerText || '';
      return messages.includes(value) && document.querySelectorAll('[data-chat-pending]').length === 0;
    }, savedResultsQuestion);
    const savedQuestionAfter = await state();
    assert.deepEqual(savedQuestionAfter.runs, savedQuestionBefore.runs, 'Saved-results question created a Run');
    assert.equal(savedQuestionAfter.requests, savedQuestionBefore.requests, 'Saved-results question made Target HTTP requests');
    assert.equal(actionPosts.length, savedQuestionPostsBefore + 1, 'Saved-results question was not submitted exactly once');
    assert.deepEqual(chatPosts.slice(savedQuestionMessagesBefore), [savedResultsQuestion], 'Saved-results question changed or duplicated in Chat');
    assert(savedQuestionAfter.visible_messages.at(-1) !== savedResultsQuestion, 'Saved-results question has no Chat answer');
    assert(transitions.some(item => item.form), 'Discovery did not expose a Login form');
    assert(transitions.some(item => item.runs === 1 && item.status === 'PARTIAL'), 'Discovery did not reach PARTIAL');
    assert.equal(authenticatedDiscovery.status, 'CANDIDATE', 'Authenticated Discovery did not expose its Candidate to the UI');
    assert.equal(final.status, 'CANDIDATE', 'The follow-up Run lost the authorized Candidate');
    assert.equal(await emptyCanvasMessagePresent(), false, 'Graph polling showed the empty Canvas label');
    const firstRun = await page.request.get(base + '/api/beescan/status?run_id=' + final.runs[0]);
    const discovery = await firstRun.json();
    assert.equal(discovery.data.status, 'PARTIAL');
    const graphResponse = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseA) + '&canvas=graph');
    assert(graphResponse.ok(), 'Authenticated graph projection returned ' + graphResponse.status());
    const graphPayload = await graphResponse.json();
    const graph = graphPayload.data.presentation.canvas_graph;
    assert(graph.nodes.some(node => node.entity_type === 'resource'), 'Authenticated Resources were not projected');
    assert(graph.nodes.some(node => node.entity_type === 'finding'), 'Authenticated Finding was not projected');
    assert(graph.nodes.every(node => node.kind === 'entity'), 'Graph projected a synthetic Run or Case node');
    assert(graph.edges.length > 0, 'Evidence-backed graph relationships were not projected');
    assert(graph.edges.some(edge => !edge.secondary), 'Primary resource relationships were hidden as secondary');
    const graphToolsPanel = page.locator('[data-workspace-panel="tools"]');
    if (await graphToolsPanel.evaluate(node => node.hidden)) await page.getByRole('button', { name: 'Graph tools', exact: true }).click();
    const secondaryToggle = page.locator('[data-graph-secondary-toggle]');
    if (graph.edges.some(edge => edge.secondary) && await secondaryToggle.isVisible()) {
      assert.equal(await secondaryToggle.isChecked(), true, 'Secondary relationships should be visible by default');
      await secondaryToggle.uncheck();
      assert.equal(await secondaryToggle.isChecked(), false, 'Secondary relationship toggle did not disable');
      await secondaryToggle.check();
    }
    await page.waitForFunction(count => document.querySelectorAll('[data-graph-node]').length > count, initialNodes, { timeout: 12000 });
    assert.equal(await emptyCanvasMessagePresent(), false, 'First Run graph projection showed the empty Canvas label');
    const networkPanel = page.locator('[data-workspace-panel="network"]');
    if (await networkPanel.evaluate(node => node.hidden)) await page.getByRole('button', { name: 'Network', exact: true }).click();
    await page.waitForFunction(() => {
      const panel = document.querySelector('[data-workspace-panel="network"]');
      return panel && !panel.hidden;
    });
    await page.waitForFunction(() => document.querySelectorAll('[data-workspace-panel="network"] tbody tr').length > 0, null, { timeout: 12000 });
    await page.waitForFunction(() => document.querySelector('[data-graph-controls]') && !document.querySelector('[data-graph-controls]').hidden, null, { timeout: 12000 });
    await page.getByRole('button', { name: 'Close panel' }).click();
    const graphActionsBefore = await state();
    const postsBeforeGraphSelection = actionPosts.length;
    await page.locator('[data-graph-controls] [data-graph-fit]').click();
    await page.locator('[data-graph-controls] [data-graph-reset]').click();
    await page.mouse.wheel(0, 240);
    const graphList = page.locator('[data-graph-list]').first();
    await graphList.evaluate(node => { node.hidden = false; node.open = true; });
    await page.locator('[data-graph-select]').first().click();
    assert.equal(actionPosts.length, postsBeforeGraphSelection, 'Graph selection submitted a POST');
    const graphActionsAfter = await state();
    assert.equal(graphActionsAfter.requests, graphActionsBefore.requests, 'Fit, Reset, scrolling, or selection generated a target request');
    const domEvents = await page.evaluate(() => window.bs22DomEvents);
    assert(domEvents.some(item => item.value.nodes.some(id => id.startsWith('entity:'))), 'Source-backed entity node was not rendered');
    assert(domEvents.every(item => item.value.nodes.every(id => id.startsWith('entity:'))), 'Graph rendered a synthetic Case, Run, Discovery or execution node');
    assert(domEvents.some(item => item.value.rows > 0), 'Network rows did not update');
    const a = await snapshot();
    const identityA = await caseIdentity();
    assert.deepEqual(identityA, { outer: caseA, composer: caseA, url: caseA });
    assert(a.rows.length > 0 && a.nodes > initialNodes);
    assert(a.node_ids.length > 0 && a.node_ids.every(id => id.startsWith('entity:')));
    assert.equal(new Set(a.node_ids).size, a.node_ids.length, 'Repeated resource observations duplicated graph node IDs');
    assert.equal(a.labels.filter(label => label === '/account').length, 1, 'Repeated /account observations did not reuse one resource node');
    assert(authenticatedGraph.node_ids.every(id => a.node_ids.includes(id)), 'Entity IDs changed across authenticated graph refresh');
    assert(a.inspectors.every(link => !link || link.includes(caseA)));
    assert(a.links.every(link => link && link.includes(caseA)), 'Network details escaped the selected Case: ' + JSON.stringify(a.links));
    await page.getByRole('textbox', { name: 'Message' }).focus();
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    const executionInspector = page.locator('[data-chat-inspect]:enabled').first();
    await executionInspector.waitFor({ state: 'visible', timeout: 12000 });
    const authorizedInspectorHref = await executionInspector.getAttribute('data-chat-inspect');
    const authorizedInspectorUrl = new URL(authorizedInspectorHref, page.url());
    assert.equal(authorizedInspectorUrl.pathname, '/api/beescan/execution');
    assert.equal(authorizedInspectorUrl.searchParams.get('case_id'), caseA);
    assert(final.runs.includes(authorizedInspectorUrl.searchParams.get('run_id')));
    assert(authorizedInspectorUrl.searchParams.get('execution_id'));
    const inspectorResponsePromise = page.waitForResponse(response => response.url() === authorizedInspectorUrl.href && response.request().method() === 'GET');
    await executionInspector.click();
    const inspectorResponse = await inspectorResponsePromise;
    assert(inspectorResponse.ok(), 'Authorized execution Inspector returned ' + inspectorResponse.status());
    const inspectorPayload = await inspectorResponse.json();
    assert(inspectorPayload.ok && inspectorPayload.data, 'Authorized execution Inspector payload missing');
    assert.equal(inspectorPayload.data.id, authorizedInspectorUrl.searchParams.get('execution_id'));
    await page.locator('[data-chat-inspector].show').waitFor();
    assert(await page.locator('[data-chat-inspector].show [data-inspector-title]').innerText());
    await page.locator('[data-chat-inspector].show [data-bs-dismiss=modal]').click();
    await page.locator('[data-chat-inspector].show').waitFor({ state: 'hidden' });
    assert(!(await page.locator('body').innerText()).includes('lab-password'));
    await page.screenshot({ path: resultPath.replace(/\.json$/, '.live.png'), fullPage: true });
    await page.getByRole('button', { name: 'Network', exact: true }).click();
    await page.waitForFunction(() => {
      const panel = document.querySelector('[data-workspace-panel="network"]');
      return panel && !panel.hidden;
    });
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
    await page.waitForFunction(() => Array.from(document.querySelectorAll('[data-canvas-chat-waiting]')).every(node => node.hidden));
    const openBefore = counts(caseA);
    await page.waitForTimeout(3500);
    const openAfter = counts(caseA);
    assert.equal(openAfter.graph, openBefore.graph, 'Graph polling continued after terminal synchronization');
    assert.deepEqual((await snapshot()).node_ids, a.node_ids, 'Entity IDs changed during terminal polling');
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
    assert(b.node_ids.length > 0 && b.node_ids.every(id => id.startsWith('entity:')));
    assert(b.node_ids.every(id => !id.includes(caseA) && !id.includes(caseB)));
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
    assert(restored.node_ids.length > 0 && restored.node_ids.every(id => id.startsWith('entity:')));
    assert(!restored.node_ids.includes('case:' + caseB));
    assert(!restored.node_ids.some(id => id.includes(runB)));
    assert(restored.links.every(link => link && link.includes(caseA)));
    assert(!restored.rows.some(row => row.includes(runB.slice(0, 16))));
    await page.reload();
    assert.equal(await emptyCanvasMessagePresent(), false, 'Reloaded full-screen Canvas showed the empty label');
    await page.getByRole('textbox', { name: 'Message' }).focus();
    await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    if (!(await page.locator('[data-workspace-panel="network"]').isVisible())) {
      await page.getByRole('button', { name: 'Network', exact: true }).click();
    }
    await page.waitForFunction(() => document.querySelectorAll('[data-workspace-panel="network"] tbody tr').length > 0, null, { timeout: 12000 });
    if (await page.locator('[data-canvas-chat]').getAttribute('data-mode') === 'compact') {
      await page.getByRole('textbox', { name: 'Message' }).focus();
      await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
    }
    const reloaded = await snapshot();
    assert.deepEqual((await caseIdentity()), { outer: caseA, composer: caseA, url: caseA });
    assert.deepEqual(reloaded.node_ids, restored.node_ids);
    assert(reloaded.node_ids.every(id => id.startsWith('entity:')));
    assert(await page.locator('[data-chat-messages] [data-execution-progress]').evaluateAll(nodes => nodes.every(node => node.hidden)), 'Reloaded terminal execution card retained a spinner');
    const paginationNav = page.locator('[data-chat-history-pagination]');
    assert.equal(await paginationNav.evaluate(node => node.hidden), true, 'Reload exposed technical history navigation');
    assert.equal(await paginationNav.locator('[data-chat-history-load]').count(), 1);
    const restoredMessageCount = Number(await page.locator('[data-beeui-chat]').getAttribute('data-chat-message-count'));
    if (restoredMessageCount <= 16) {
      await page.waitForFunction(() => {
        const workspace = document.querySelector('[data-beeui-chat]');
        return workspace && (workspace.dataset.chatHistoryAutoRestored === 'true' ||
          workspace.querySelectorAll('[data-chat-messages] > [data-message-id]').length >=
            Number(workspace.dataset.chatMessageCount));
      }, null, { timeout: 8000 });
      assert.equal(await page.locator('[data-chat-messages] > [data-message-id]').count(), restoredMessageCount,
        'Completed Case did not restore its full short history after F5');
    }
    const priorPage = new URL(page.url()).searchParams.get('message_page');
    const restoredCountBeforeAdjacentLoad = await page.locator('[data-chat-messages] > [data-message-id]').count();
    if (restoredMessageCount > 16) {
      await page.locator('.beeui-chat-messages').evaluate(node => {
        node.scrollTop = 0;
        node.dispatchEvent(new Event('scroll'));
      });
    }
    if (restoredMessageCount > 16 && await paginationNav.locator('a[href*="message_page="]').count()) {
      await page.waitForFunction(previousCount =>
        document.querySelectorAll('[data-chat-messages] > [data-message-id]').length > previousCount,
        restoredCountBeforeAdjacentLoad,
        { timeout: 8000 }
      );
      assert.equal(new URL(page.url()).searchParams.get('message_page'), priorPage,
        'Adjacent history loading changed the selected page URL');
    }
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
    const currentHintState = await hints.getAttribute('data-hint-state');
    assert(['empty', 'discovery', 'login_required', 'login_refused', 'authenticated', 'partial', 'finding_available'].includes(currentHintState));
    const resultHint = hints.locator('[data-workspace-tool="results"]');
    if (currentHintState === 'finding_available') {
      assert.equal(await resultHint.count(), 1, 'Finding state did not offer its Results navigation hint');
      if (await page.locator('[data-canvas-chat]').getAttribute('data-mode') === 'compact') {
        await page.getByRole('textbox', { name: 'Message' }).focus();
        await page.waitForFunction(() => document.querySelector('[data-canvas-chat]')?.dataset.mode === 'expanded');
      }
      const postsBeforeResultHint = actionPosts.length;
      await resultHint.click();
      await page.waitForFunction(() => {
        const panel = document.querySelector('[data-workspace-panel="results"]');
        return panel && !panel.hidden;
      });
      assert.equal(actionPosts.length, postsBeforeResultHint, 'Results hint submitted a Chat or Run action');
    }
    const noExecutionPostForGraph = actionPosts.length === postsBeforeGraphSelection;
    assert.deepEqual(errors, []);
    fs.writeFileSync(resultPath, JSON.stringify({ case_a: caseA, case_b: caseB, final_run_ids: final.runs, final_status: final.status, action_post_count: actionPosts.length, chat_post_count: chatPosts.length, run_a: final.runs[1], run_b: runB, initial_nodes: initialNodes, initial_edges: initialGraph.edges.length, authenticated_graph: authenticatedGraph, dom_events: domEvents, case_a_view: a, case_b_view: b, restored, reloaded, identities: { case_a: identityA, case_b: identityB, restored: identityRestored }, viewport_checks: { desktop_compact: desktopCompact, mobile_compact: mobileCompact, mobile_expanded: mobileExpanded, mobile_docked: mobileDocked }, chat_hint_posts: chatPosts, console_errors: consoleErrors, inspector: { href: authorizedInspectorHref, request_count: inspectorRequests.length, response_status: inspectorResponse.status() }, graph_interactions: { fit_reset_scroll_selection: true, target_requests_before: graphActionsBefore.requests, target_requests_after: graphActionsAfter.requests, no_execution_post: noExecutionPostForGraph }, readonly_target_requests: { before: beforeRead.requests, after: afterRead.requests }, transitions, login_post_delta: final.posts - baseline.posts, polling: { open_before: openBefore, open_after: openAfter, closed_before: closedBefore, closed_after: closedAfter, previous_case_before: previousCaseBefore, previous_case_after: previousCaseAfter, navigation_before: afterNavigationBefore, navigation_after: afterNavigationAfter }, status_requests: requests, terminal_responses: responses, stale_response: staleOutcome, screenshots: ['desktop-compact', 'desktop-docked', 'desktop-expanded', 'mobile-compact', 'mobile-expanded', 'mobile-docked', 'authenticated', 'live', 'restored'].map(name => resultPath.replace(/\.json$/, '.' + name + '.png')), elapsed_ms: Date.now() - started, exceptions: errors }));
  } finally {
    if (releaseHeld) releaseHeld();
    if (completionGateArmed) {
      try {
        await page.request.post(base + '/api/beescan/test-release-completion');
      } catch (_) {}
    }
    await browser.close();
  }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
