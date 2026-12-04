const fs = require('node:fs');
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[2]);
const [loginCase, output, base] = process.argv.slice(3);

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.BEEAGENT_BROWSER_EXECUTABLE, headless: true, args: ['--no-sandbox'] });
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  const evidence = {
    events: [],
    errors: [],
    http: [],
    static_assets: {},
    documents: 0,
    latency: {
      enter_to_result_ms: null,
      shell_2_post_ms: null,
      shell_2_ready_ms: null,
      action_post_ms: null,
      terminal_get_ms: null,
      dom_xterm_ms: null,
    },
  };
  const requestStarts = new WeakMap();
  const requestKinds = new WeakMap();
  const createPostDurations = [];
  let pendingTerminalGet = false;
  let terminalGetFinishedAt = null;
  page.on('pageerror', error => evidence.errors.push(error.message));
  page.on('request', request => {
    requestStarts.set(request, performance.now());
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) evidence.documents += 1;
    const url = new URL(request.url());
    if (url.pathname === '/api/actions/execute' && request.method() === 'POST') {
      try {
        const body = JSON.parse(request.postData());
        evidence.actions = (evidence.actions || []).concat(body.action_id);
        if (body.action_id === 'beescan_terminal_create') requestKinds.set(request, 'create_post');
        if (body.action_id === 'beescan_terminal_execute' && body.payload?.command === 'ls') requestKinds.set(request, 'action_post');
      } catch (_) {}
    }
    if (url.pathname === '/beescan' && request.method() === 'GET' && url.searchParams.get('tab') === 'terminal' && pendingTerminalGet) {
      pendingTerminalGet = false;
      requestKinds.set(request, 'terminal_get');
    }
  });
  page.on('requestfinished', request => {
    const started = requestStarts.get(request);
    const kind = requestKinds.get(request);
    if (started === undefined || !kind) return;
    const duration = Math.round(performance.now() - started);
    if (kind === 'create_post') createPostDurations.push(duration);
    if (kind === 'action_post') {
      evidence.latency.action_post_ms = duration;
      pendingTerminalGet = true;
    }
    if (kind === 'terminal_get') {
      evidence.latency.terminal_get_ms = duration;
      terminalGetFinishedAt = performance.now();
    }
  });
  page.on('response', response => {
    const url = new URL(response.url());
    if (url.pathname.endsWith('/static/js/managed_terminal.js')) {
      evidence.static_assets.managed_terminal = {
        url: url.href,
        cache_control: response.headers()['cache-control'] || null,
      };
    }
    if (url.pathname === '/api/actions/execute' || url.pathname === '/beescan' || url.pathname === '/api/beescan/status') {
      evidence.http.push({ path: url.pathname, method: response.request().method(), case_id: url.searchParams.get('run_id'), tab: url.searchParams.get('tab'), canvas: url.searchParams.get('canvas'), status: response.status() });
    }
  });
  async function shot(label) { await page.screenshot({ path: `${output}.${label}.png`, fullPage: true }); }
  async function waitForVisibleTerminalResult(command, expectedCount = 1) {
    await page.waitForFunction(value => {
      const terminal = document.querySelector('[data-managed-terminal]');
      const display = terminal?.querySelector('[data-terminal-display]');
      const rows = display && Array.from(display.querySelectorAll('.xterm-rows > div'));
      if (!display || display.hidden || !display.getClientRects().length || !rows?.length) return false;
      const transcript = rows.map(row => row.textContent).join('\n');
      const marker = `/case $ ${value.command}`;
      let count = 0, commandIndex = -1, start = 0;
      while ((commandIndex = transcript.indexOf(marker, start)) >= 0) {
        count += 1;
        start = commandIndex + marker.length;
      }
      return count >= value.expectedCount && transcript.indexOf('/case $', commandIndex + marker.length) >= 0;
    }, { command, expectedCount });
  }
  async function waitForVisibleTerminalPrompt() {
    await page.waitForFunction(() => {
      const terminal = document.querySelector('[data-managed-terminal]');
      const display = terminal?.querySelector('[data-terminal-display]');
      const rows = display && Array.from(display.querySelectorAll('.xterm-rows > div'));
      if (!terminal?.dataset.terminalReady || !display || display.hidden || !display.getClientRects().length || !rows?.length) return false;
      const transcript = rows.map(row => row.textContent).join('\n');
      return /(^|\n)\/case \$\s*$/.test(transcript) && !/(^|\n) +\/case \$/.test(transcript);
    });
  }
  async function loginAndOpen(caseId) {
    await page.goto(`${base}/beescan?run_id=${encodeURIComponent(caseId)}&lang=en`);
    if (page.url().includes('/auth/login')) {
      await page.getByLabel('Username').fill('alice');
      await page.getByLabel('Password or legacy token').fill('test-token-alice');
      await page.getByRole('button', { name: 'Sign in' }).click();
    }
    await page.goto(`${base}/beescan?run_id=${encodeURIComponent(caseId)}&lang=en`);
    await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId === id, caseId);
  }
  try {
    await loginAndOpen(loginCase);
    await page.goto(base + '/beescan?lang=ru');
    await page.waitForURL(url => /^web-chat-[a-f0-9]{48}$/.test(url.searchParams.get('run_id')));
    const caseA = new URL(page.url()).searchParams.get('run_id');
    evidence.case_a = caseA;
    const countCreates = () => evidence.actions.filter(id => id === 'beescan_conversation_create').length;
    assert.equal(countCreates(), 1);
    assert.equal(new URL(page.url()).searchParams.get('lang'), 'ru');
    assert.equal(await page.locator('[data-canvas-workspace]').getAttribute('data-workspace-case-id'), caseA);
    assert.equal(await page.locator('[data-workspace-launcher]').count(), 0);
    evidence.events.push({ label: 'bootstrap', create_posts: countCreates(), case_id: caseA });
    const documentBaseline = evidence.documents;
    const graphBaseline = await page.locator('[data-graph-node]').evaluateAll(nodes => nodes.map(node => node.dataset.graphNode));
    await page.locator('[data-workspace-tool="terminal"]').click();
    await page.waitForFunction(() => document.querySelectorAll('[data-terminal-session-link]').length === 1);
    await page.waitForFunction(() => document.querySelector('[data-terminal-form]'));
    await waitForVisibleTerminalPrompt();
    assert.equal(await page.locator('[data-terminal-session-link]').first().innerText(), 'Shell 1');
    assert.equal(await page.locator('[data-workspace-panel="terminal"] [data-managed-terminal]').count(), 1);
    evidence.events.push({ label: 'auto_shell_1', session: await page.locator('[data-terminal-session-link]').first().getAttribute('data-terminal-id') });
    await shot('shell-1');

    const terminal = page.locator('[data-managed-terminal]');
    await terminal.locator('.xterm-helper-textarea').click();
    await page.keyboard.type('ls');
    const enterStarted = await page.evaluate(() => performance.now());
    await page.keyboard.press('Enter');
    await waitForVisibleTerminalResult('ls');
    evidence.latency.enter_to_result_ms = Math.round(await page.evaluate(started => performance.now() - started, enterStarted));
    evidence.latency.dom_xterm_ms = terminalGetFinishedAt === null ? null : Math.max(0, Math.round(performance.now() - terminalGetFinishedAt));
    const listing = await page.locator('[data-terminal-history="ls"]').innerText();
    assert.match(listing, /\/case \$ ls/);
    evidence.events.push({ label: 'ls' });
    await page.keyboard.type('pwd');
    await page.keyboard.press('Enter');
    await waitForVisibleTerminalResult('pwd');
    await page.waitForFunction(() => Array.from(document.querySelectorAll('[data-terminal-history]')).some(entry => entry.dataset.terminalHistory === 'pwd'));
    const execution = await page.locator('[data-terminal-history="pwd"]').evaluate(entry => ({ text: entry.textContent, stdout: entry.querySelector('pre')?.textContent.trim() || '', inspector: entry.querySelector('[data-inspection-id]')?.dataset.inspectionId || null }));
    assert.match(execution.text, /\/case/);
    assert(execution.stdout, 'pwd stdout missing');
    assert(execution.inspector, 'terminal execution inspector id missing');
    assert.deepEqual(await page.locator('[data-graph-node]').evaluateAll(nodes => nodes.map(node => node.dataset.graphNode)), graphBaseline, 'terminal changed Canvas graph membership');
    evidence.events.push({ label: 'pwd', stdout: execution.stdout, execution_id: execution.inspector, technical_nodes: 0 });
    await shot('pwd-graph');

    const shell1 = await page.locator('[data-terminal-session-link]').first().getAttribute('data-terminal-id');
    for (const panel of ['results', 'network']) {
      await page.locator(`[data-workspace-tool="${panel}"]`).click();
      await page.locator(`[data-workspace-panel="${panel}"]`).waitFor();
      await page.locator('[data-workspace-tool="terminal"]').click();
      await waitForVisibleTerminalPrompt();
      assert.equal(await terminal.getAttribute('data-terminal-selected'), shell1);
      assert.equal(await page.locator('[data-terminal-history="ls"]').count(), 1);
      assert.equal(await page.locator('[data-terminal-history="pwd"]').count(), 1);
      evidence.events.push({ label: 'terminal_panel_roundtrip', panel, session: shell1 });
    }
    await terminal.locator('.xterm-helper-textarea').click();
    await page.keyboard.type('pwd');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.querySelectorAll('[data-terminal-history="pwd"]').length === 2);
    await waitForVisibleTerminalResult('pwd', 2);

    const shell2Started = performance.now();
    await terminal.locator('[data-terminal-create]').click();
    await page.waitForFunction(() => document.querySelectorAll('[data-terminal-session-link]').length === 2);
    await waitForVisibleTerminalPrompt();
    evidence.latency.shell_2_ready_ms = Math.round(performance.now() - shell2Started);
    await page.keyboard.type('pwd');
    await page.keyboard.press('Enter');
    await waitForVisibleTerminalResult('pwd');
    const sessions = await page.locator('[data-terminal-session-link]').evaluateAll(links => links.map(link => ({ id: link.dataset.terminalId, label: link.textContent.trim() })));
    assert.deepEqual(sessions.map(item => item.label), ['Shell 1', 'Shell 2']);
    await page.locator('[data-terminal-session-link]').filter({ hasText: 'Shell 1' }).click();
    await page.waitForFunction(id => document.querySelector('[data-managed-terminal]')?.dataset.terminalSelected === id, sessions[0].id);
    await waitForVisibleTerminalPrompt();
    await page.keyboard.type('pwd');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.querySelectorAll('[data-terminal-history="pwd"]').length === 3);
    await waitForVisibleTerminalResult('pwd', 3);
    await page.reload();
    await page.waitForFunction(() => document.querySelector('[data-terminal-history="pwd"]'));
    await page.waitForFunction(() => document.querySelector('[data-terminal-history="ls"]'));
    assert.equal(await page.locator('[data-terminal-session-link]').count(), 2);
    assert.equal(new URL(page.url()).searchParams.get('run_id'), caseA);
    assert.equal(await terminal.getAttribute('data-terminal-selected'), shell1);
    assert.equal(countCreates(), 1);
    evidence.events.push({ label: 'reload_history_restored' });

    await page.locator('[data-workspace-new-case]').click();
    await page.waitForURL(url => /^web-chat-[a-f0-9]{48}$/.test(url.searchParams.get('run_id')) && url.searchParams.get('run_id') !== caseA);
    const caseB = new URL(page.url()).searchParams.get('run_id');
    evidence.case_b = caseB;
    assert.equal(countCreates(), 2);
    if (!await page.locator('[data-workspace-panel="terminal"]').isVisible()) {
      await page.locator('[data-workspace-tool="terminal"]').click();
    }
    await waitForVisibleTerminalPrompt();
    assert.equal(await page.locator('[data-terminal-session-link]').count(), 1);
    assert.equal(await page.locator('[data-terminal-session-link]').first().innerText(), 'Shell 1');
    assert.notEqual(await terminal.getAttribute('data-terminal-selected'), shell1);
    assert.equal(await page.locator('[data-terminal-history="pwd"]').count(), 0);
    await page.goto(`${base}/beescan?run_id=${encodeURIComponent(caseA)}&lang=ru&panel=network`);
    await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId === id, caseA);
    await page.locator('[data-workspace-tool="terminal"]').click();
    await waitForVisibleTerminalPrompt();
    await page.locator('[data-terminal-session-link]').filter({ hasText: 'Shell 1' }).click();
    await page.waitForFunction(id => document.querySelector('[data-managed-terminal]')?.dataset.terminalSelected === id, shell1);
    assert.equal(await page.locator('[data-terminal-history="pwd"]').count(), 3);
    assert.equal(await terminal.getAttribute('data-terminal-selected'), shell1);
    evidence.events.push({ label: 'case_a_b_a_isolation' });
    assert.equal(evidence.documents, documentBaseline + 3, 'ordinary terminal actions navigated the document');
    assert.deepEqual(evidence.errors, []);
    assert.match(evidence.static_assets.managed_terminal?.url || '', /managed_terminal\.js\?v=7$/);
    assert.equal(typeof evidence.static_assets.managed_terminal?.cache_control, 'string');
    assert(evidence.http.some(item => item.path === '/beescan' && item.method === 'GET' && item.tab === 'terminal'), 'terminal refresh did not use the terminal read-model');
    evidence.latency.shell_2_post_ms = createPostDurations[0] ?? null;
    assert.equal((evidence.actions || []).filter(id => id === 'beescan_terminal_create').length, 1, 'Explicit creation is only needed for Shell 2');
    assert.deepEqual(evidence.actions.sort(), [
      'beescan_conversation_create', 'beescan_conversation_create',
      'beescan_terminal_create', 'beescan_terminal_execute', 'beescan_terminal_execute',
      'beescan_terminal_execute', 'beescan_terminal_execute', 'beescan_terminal_execute'
    ].sort());
    assert(Number.isInteger(evidence.latency.enter_to_result_ms) && evidence.latency.enter_to_result_ms >= 0, 'Enter to result latency missing');
    assert(Number.isInteger(evidence.latency.shell_2_post_ms) && evidence.latency.shell_2_post_ms >= 0, 'Shell 2 POST latency missing');
    assert(Number.isInteger(evidence.latency.shell_2_ready_ms) && evidence.latency.shell_2_ready_ms >= 0, 'Shell 2 ready latency missing');
    assert(Number.isInteger(evidence.latency.action_post_ms) && evidence.latency.action_post_ms >= 0, 'Action POST latency missing');
    assert(Number.isInteger(evidence.latency.terminal_get_ms) && evidence.latency.terminal_get_ms >= 0, 'Terminal GET latency missing');
    assert(Number.isInteger(evidence.latency.dom_xterm_ms), 'DOM and xterm latency missing');
    fs.writeFileSync(`${output}.json`, JSON.stringify(evidence, null, 2));
  } catch (error) {
    evidence.failure = { message: error.message, stack: error.stack };
    try { await shot('failure'); } catch (_) {}
    fs.writeFileSync(`${output}.json`, JSON.stringify(evidence, null, 2));
    throw error;
  } finally { await browser.close(); }
})().catch(error => { console.error(error.stack || error); process.exit(1); });
