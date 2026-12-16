const fs = require('node:fs');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const { chromium } = require(process.argv[2]);
const [caseA, caseB, output, storage, base, deleteCase, deleteUpload, expiredNewCaseNonce] = process.argv.slice(3);
const liveRunNames = () => fs.readdirSync(`${storage}/runs`).filter(name => !name.startsWith('.delete-') && !name.startsWith('.delete-pending-'));

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.BEEAGENT_BROWSER_EXECUTABLE || '/usr/bin/google-chrome', headless: true, chromiumSandbox: true });
  const page = await browser.newPage();
  const externalRequests = [];
  await page.route('**/*', route => {
    if (new URL(route.request().url()).origin === base) return route.continue();
    externalRequests.push(new URL(route.request().url()).origin);
    return route.abort();
  });
  await page.addInitScript(() => {
    window.headerDiagnostics = [];
    const originalParse = DOMParser.prototype.parseFromString;
    DOMParser.prototype.parseFromString = function (source, type) {
      const parsed = originalParse.call(this, source, type);
      const canvas = parsed.querySelector('[data-canvas-workspace]');
      if (canvas) window.headerDiagnostics.push({ type: 'parsed_html', case_id: canvas.dataset.workspaceCaseId || null, title: canvas.querySelector('[data-workspace-case-title]')?.textContent.trim() || null });
      return parsed;
    };
    const originalFetch = window.fetch;
    window.fetch = async function (input, options) {
      const url = new URL(typeof input === 'string' ? input : input.url, location.href);
      try {
        const response = await originalFetch.apply(this, arguments);
        if (url.pathname === '/beescan' || url.pathname === '/api/beescan/status') window.headerDiagnostics.push({ type: 'fetch', path: url.pathname, case_id: url.searchParams.get('run_id'), canvas: url.searchParams.get('canvas'), status: response.status });
        return response;
      } catch (error) {
        window.headerDiagnostics.push({ type: 'fetch_error', path: url.pathname, name: error.name });
        throw error;
      }
    };
  });
  await page.route('**/beeui.js*', async route => {
    const response = await route.fetch();
    let source = await response.text();
    const guard = 'if (!workspace.isConnected || generation !== headerGeneration || activeCaseId() !== caseId || !next || next.dataset.workspaceCaseId !== caseId || !nextTitle) return;';
    events.push({ label: 'instrumentation', matched: source.includes(guard) });
    source = source.replace(guard, 'window.headerDiagnostics.push({type:"header_guard",connected:workspace.isConnected,generation:generation,current_generation:headerGeneration,active:activeCaseId(),expected:caseId,next:next && next.dataset.workspaceCaseId,has_title:!!nextTitle}); ' + guard);
    source = source.replace('} catch (_) {}\n    };\n    function stopNetworkRefresh()', '} catch (error) { window.headerDiagnostics.push({type:"header_error", name:error.name, message:error.message}); }\n    };\n    function stopNetworkRefresh()');
    source = source.replace('function replacePageTabs(surface, url, historyMode, restored, canReplace) {', 'function replacePageTabs(surface, url, historyMode, restored, canReplace) { window.headerDiagnostics.push({type:"replace_surface", chat:surface.matches("[data-beeui-chat]"), canvas:surface.matches("[data-canvas-workspace]"), case_id:url.searchParams.get("run_id")});');
    source = source.replace('workspace.beeuiRefreshCaseHeader = async function () {', 'workspace.beeuiRefreshCaseHeader = async function () { window.headerDiagnostics.push({type:"header_refresh_start"});');
    await route.fulfill({ response, body: source });
  });
  const errors = [], geometry = [], failures = [], events = [];
  let stage = 'geometry', documents = 0;
  page.on('request', request => { if (request.isNavigationRequest() && request.frame() === page.mainFrame()) { documents += 1; events.push({ label: 'document_navigation', stage, path: new URL(request.url()).pathname }); } });
  const digest = value => crypto.createHash('sha256').update(value).digest('hex');
  function metadata(caseId) {
    try {
      const record = JSON.parse(fs.readFileSync(`${storage}/runs/${caseId}/module-beescan/web_metadata.json`, 'utf8'));
      return { title: record.value.title, version: digest(JSON.stringify(record.value)), signature_digest: digest(record.signature) };
    } catch (_) { return { title: 'Noname', version: digest('{}') }; }
  }
  async function snapshot(label, htmlTitle = null, htmlActionDigest = null) {
    const dom = await page.evaluate(() => {
      const workspace = document.querySelector('[data-canvas-workspace]');
      const title = workspace?.querySelector('[data-workspace-case-title]');
      let nonce = null;
      try { nonce = JSON.parse(title?.getAttribute('data-workspace-title-rename')).args.nonce; } catch (_) {}
      return { case_id: workspace?.dataset.workspaceCaseId || null, title: title?.textContent.trim() || null, disabled: title?.disabled ?? null, busy: title?.getAttribute('aria-busy') || null, diagnostics: window.headerDiagnostics, nonce };
    });
    const actionDigest = dom.nonce ? digest(dom.nonce) : null;
    delete dom.nonce;
    events.push({ label, stage, dom, action_digest: actionDigest, server: dom.case_id ? metadata(dom.case_id) : null, html_title: htmlTitle, html_action_digest: htmlActionDigest });
  }
  async function verifyHeader(expected, staleNonce = null) {
    const result = await page.evaluate(async stale => {
      const workspace = document.querySelector('[data-canvas-workspace]');
      const title = workspace.querySelector('[data-workspace-case-title]');
      const action = JSON.parse(title.getAttribute('data-workspace-title-rename'));
      const check = async nonce => {
        const csrf = await (await fetch('/auth/csrf')).json();
        const response = await fetch('/api/beescan/__case_header_diagnostic', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf.data.csrf_token }, body: JSON.stringify({ case_id: workspace.dataset.workspaceCaseId, nonce }) });
        if (!response.ok) throw new Error('Header diagnostic unavailable: ' + response.status);
        return response.json();
      };
      return { current: await check(action.args.nonce), stale: stale ? await check(stale) : null, title: title.textContent.trim(), version: title.dataset.workspaceTitleVersion || null, value: action.fields[0].value, busy: title.getAttribute('aria-busy') };
    }, staleNonce);
    assert.equal(result.current.valid, true);
    assert.equal(result.current.title, expected);
    assert.equal(result.title, expected);
    assert.equal(result.value, expected);
    if (result.version) assert.equal(result.version, result.current.version);
    assert.equal(result.busy, null);
    if (result.stale) assert.equal(result.stale.valid, false);
    events.push({ label: 'verified_action', stage, ...result });
  }
  async function verifyGraph(selected, foreign) {
    await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId === id && document.querySelector('[data-graph-data]'), selected);
    const graph = await page.evaluate(() => {
      const section = document.querySelector('[data-graph-workspace]');
      const data = section.querySelector('[data-graph-data]');
      return { canvas_key: section.getAttribute('data-graph-workspace'), nodes: data ? JSON.parse(data.textContent).nodes : [] };
    });
    assert(!graph.nodes.includes('case:' + selected));
    assert(!graph.nodes.some(id => id.includes(foreign)));
    events.push({ label: 'graph_isolation', stage, ...graph });
  }
  page.on('pageerror', error => errors.push(error.message));
  page.on('response', async response => {
    const url = new URL(response.url());
    if (url.pathname === '/beescan' || url.pathname === '/api/beescan/status' || url.pathname === '/api/actions/execute') events.push({ label: 'response', stage, path: url.pathname, case_id: url.searchParams.get('run_id'), canvas: url.searchParams.get('canvas'), status: response.status(), error: response.status() >= 400 && url.pathname === '/api/actions/execute' ? await response.text() : undefined });
    if (response.status() >= 400) failures.push({ path: url.pathname, status: response.status() });
  });
  page.on('requestfinished', request => {
    const url = new URL(request.url());
    if (stage === 'bootstrap_timing' && (url.pathname === '/beescan' || url.pathname === '/auth/csrf' || url.pathname === '/api/actions/execute')) {
      events.push({ label: 'bootstrap_timing', path: url.pathname, method: request.method(), duration_ms: request.timing().responseEnd, run_id: url.searchParams.has('run_id') });
    }
  });
  async function openCases() {
    await page.getByRole('button', { name: 'Действия кейса', exact: true }).click();
    await page.locator('[data-workspace-cases-toggle]').hover();
    await page.locator('.beeui-workspace-cases-submenu.show').waitFor();
    await page.locator('[data-workspace-case-search]').waitFor();
    await page.locator('[data-workspace-case-search]').focus();
    assert(await page.locator('[data-workspace-case-search]').evaluate(input => input === document.activeElement));
  }
  async function findCase(id) {
    const search = page.locator('[data-workspace-case-search]');
    const previous = await search.inputValue();
    const loaded = previous === id ? null : page.waitForResponse(response => {
      const url = new URL(response.url());
      return url.pathname === '/api/beescan/cases' && url.searchParams.get('q') === id;
    });
    await search.fill(id);
    if (loaded) { assert.equal((await loaded).status(), 200); }
    await page.locator('[data-workspace-case-item="' + id + '"]').waitFor();
    await page.waitForFunction(value => [...document.querySelectorAll('[data-workspace-case-item]')].every(row => row.dataset.caseSearch.includes(value.toLocaleLowerCase())), id);
  }
  if (process.env.BEEAGENT_FULL_CASE_DELETE === '1') {
    try {
      await page.goto(base + '/beescan?lang=ru&run_id=' + caseA);
      if (page.url().includes('/auth/login')) {
        await page.getByLabel('Username').fill('alice');
        await page.getByLabel('Password or legacy token').fill('test-token-alice');
        await page.getByRole('button', { name: 'Sign in' }).click();
        await page.waitForURL(url => !url.pathname.includes('/auth/login'));
        await page.goto(base + '/beescan?lang=ru&run_id=' + caseA);
      }
      await page.locator('[data-workspace-tool="terminal"]').click();
      await page.waitForFunction(() => document.querySelector('[data-managed-terminal]')?.dataset.terminalReady);
      await page.locator('[data-managed-terminal] .xterm-helper-textarea').click();
      await page.keyboard.type('ls');
      await page.keyboard.press('Enter');
      await page.waitForFunction(() => [...document.querySelectorAll('[data-terminal-history="ls"]')].some(entry => entry.textContent.includes('/case $ ls')));
      let deletePosts = 0;
      page.on('request', request => {
        if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/actions/execute' && request.postDataJSON().action_id === 'beescan_delete') deletePosts++;
      });
      await page.getByRole('button', { name: 'Действия кейса', exact: true }).click().catch(async error => {
        throw new Error(`${error.message}\nURL: ${page.url()}\nPage: ${(await page.locator('body').innerText()).slice(0, 2000)}`);
      });
      await page.locator('[data-workspace-case-menu] > [data-workspace-delete]').click();
      const modal = page.getByRole('dialog');
      await modal.getByRole('button', { name: 'Удалить', exact: true }).click();
      await page.waitForURL(url => url.searchParams.has('run_id') && url.searchParams.get('run_id') !== caseA);
      const replacement = page.url();
      await page.reload();
      assert.equal(page.url(), replacement);
      await openCases();
      const searched = page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname === '/api/beescan/cases' && url.searchParams.get('q') === caseA;
      });
      await page.locator('[data-workspace-case-search]').fill(caseA);
      assert.equal((await searched).status(), 200);
      await page.waitForTimeout(300);
      assert.equal(await page.locator('[data-workspace-case-item="' + caseA + '"]').count(), 0);
      const oldPage = await page.goto(base + '/beescan?lang=ru&run_id=' + caseA);
      assert.equal(oldPage.status(), 403);
      await page.goBack();
      assert.equal(page.url(), replacement);
      await page.goForward();
      assert.equal(page.url(), base + '/beescan?lang=ru&run_id=' + caseA);
      assert.equal((await page.reload()).status(), 403);
      await page.goBack();
      assert.equal(page.url(), replacement);
      assert.equal(deletePosts, 1);
      assert(!fs.existsSync(`${storage}/runs/${caseA}`));
      assert.equal((await page.request.get(base + '/beescan?run_id=' + caseA)).status(), 403);
      assert.deepEqual(errors, []);
      fs.writeFileSync(output + '.json', JSON.stringify({ stage: 'complete', delete_posts: deletePosts, errors, replacement, old_url_status: oldPage.status(), reload: true, back_forward: true, absent_from_cases: true }));
    } finally { await browser.close(); }
    return;
  }
  try {
    let bootstrapPosts = 0;
    page.on('request', request => {
      if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/actions/execute' && request.postDataJSON().action_id === 'beescan_conversation_create') bootstrapPosts += 1;
    });
    await page.goto(base + '/beescan?lang=ru&run_id=' + caseA);
    if (page.url().includes('/auth/login')) {
      await page.getByLabel('Username').fill('alice');
      await page.getByLabel('Password or legacy token').fill('test-token-alice');
      await page.getByRole('button', { name: 'Sign in' }).click();
      await page.waitForURL(url => !url.pathname.includes('/auth/login'));
    }
    stage = 'bootstrap_timing';
    const bootstrapStart = Date.now();
    await page.goto(base + '/beescan?lang=ru');
    await page.waitForURL(url => /^web-chat-[a-f0-9]{48}$/.test(url.searchParams.get('run_id')));
    const bootstrapId = new URL(page.url()).searchParams.get('run_id');
    assert.equal(await page.locator('[data-canvas-workspace]').getAttribute('data-workspace-case-id'), bootstrapId);
    assert.equal(new URL(page.url()).searchParams.get('lang'), 'ru');
    assert.equal(bootstrapPosts, 1);
    assert.equal(await page.locator('[data-workspace-panel="terminal"] [data-managed-terminal]').count(), 1);
    assert.equal(await page.locator('[data-terminal-session-link]').first().innerText(), 'Shell 1');
    const bootstrapDuration = Date.now() - bootstrapStart;
    events.push({ label: 'bootstrap_ready', duration_ms: bootstrapDuration });
    assert(bootstrapDuration <= Number(process.env.BEEAGENT_CASE_OPEN_MAX_MS || 2000), `Case open took ${bootstrapDuration} ms`);
    stage = 'bootstrap';
    if (Number(process.env.BEEAGENT_CASE_HEADER_LOAD || 0) >= 20) {
      await page.waitForFunction(() => document.querySelector('[data-workspace-case-list]')?.dataset.casesReady === 'true');
      events.push({ label: 'case_preload_ready', duration_ms: Date.now() - bootstrapStart });
      await page.getByRole('button', { name: 'Действия кейса', exact: true }).click();
      const firstStart = Date.now();
      await page.locator('[data-workspace-cases-toggle]').hover();
      const submenu = page.locator('.beeui-workspace-cases-submenu.show');
      await submenu.waitFor();
      const list = page.locator('[data-workspace-case-list]');
      await page.waitForFunction(() => document.querySelectorAll('[data-workspace-case-item]').length === 10);
      const firstMs = Date.now() - firstStart;
      await submenu.hover();
      assert(await submenu.isVisible());
      assert(!(await submenu.innerText()).includes('Загрузка'));
      const firstRow = list.locator('[data-workspace-case-item]').first();
      const firstToggle = firstRow.locator('[data-workspace-row-toggle]');
      const firstHeight = await firstRow.evaluate(row => row.getBoundingClientRect().height);
      const initialScrollHeight = await list.evaluate(node => node.scrollHeight);
      await firstToggle.click();
      assert(await page.locator('body > .beeui-workspace-row-overlay').isVisible());
      assert.equal(await firstRow.evaluate(row => row.getBoundingClientRect().height), firstHeight);
      assert.equal(await list.evaluate(node => node.scrollHeight), initialScrollHeight);
      await page.locator('[data-workspace-case-search]').click();
      assert.equal(await page.locator('body > .beeui-workspace-row-overlay').count(), 0);
      await firstToggle.click();
      const nextStart = Date.now();
      await list.evaluate(node => { node.scrollTop = node.scrollHeight; node.dispatchEvent(new Event('scroll')); });
      await page.waitForFunction(() => !document.querySelector('body > .beeui-workspace-row-overlay'));
      await page.waitForFunction(() => document.querySelectorAll('[data-workspace-case-item]').length === 20);
      const lastRow = list.locator('[data-workspace-case-item]').last();
      await lastRow.scrollIntoViewIfNeeded();
      await lastRow.locator('[data-workspace-row-toggle]').click();
      const lastMenu = page.locator('body > .beeui-workspace-row-overlay');
      await lastMenu.waitFor();
      assert(await lastMenu.evaluate(menu => [...menu.querySelectorAll('button')].every(button => { const r = button.getBoundingClientRect(); const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); return hit === button || button.contains(hit); })));
      await page.keyboard.press('Escape');
      await submenu.evaluate(node => {
        const width = node.getBoundingClientRect().width;
        node._testParent = node.parentElement;
        node.dataset.testStyle = node.getAttribute('style') || '';
        document.querySelector('[data-canvas-workspace]').append(node);
        node.style.setProperty('position', 'fixed', 'important');
        node.style.setProperty('transform', 'none', 'important');
        node.style.setProperty('width', `${width}px`, 'important');
        node.style.setProperty('left', 'auto', 'important');
        node.style.setProperty('top', 'auto', 'important');
        node.style.setProperty('right', '4px', 'important');
        node.style.setProperty('bottom', '4px', 'important');
      });
      await lastRow.scrollIntoViewIfNeeded();
      await page.waitForTimeout(300);
      await lastRow.locator('[data-workspace-row-toggle]').click();
      await lastMenu.waitFor();
      const flip = await lastMenu.evaluate(menu => {
        const anchor = document.querySelector('[data-workspace-row-toggle][aria-expanded="true"]').getBoundingClientRect();
        const rect = menu.getBoundingClientRect();
        return { right: rect.right, bottom: rect.bottom, anchorLeft: anchor.left, anchorTop: anchor.top, viewportWidth: innerWidth, viewportHeight: innerHeight };
      });
      assert(flip.right <= flip.anchorLeft && flip.bottom <= flip.anchorTop && flip.right <= flip.viewportWidth && flip.bottom <= flip.viewportHeight, JSON.stringify(flip));
      await page.keyboard.press('Escape');
      await submenu.evaluate(node => { node.setAttribute('style', node.dataset.testStyle); node._testParent.append(node); delete node._testParent; delete node.dataset.testStyle; });
      events.push({ label: 'case_page_timing', first_ms: firstMs, next_ms: Date.now() - nextStart });
      const loadedIds = await list.locator('[data-workspace-case-item]').evaluateAll(rows => rows.map(row => row.dataset.workspaceCaseItem));
      assert(loadedIds.length >= 20);
      assert.equal(new Set(loadedIds).size, loadedIds.length);
      let heldSearch;
      const searchRequested = new Promise(resolve => { heldSearch = resolve; });
      await page.route('**/api/beescan/cases?*', async (route, request) => {
        if (new URL(request.url()).searchParams.get('q') !== 'no-such-case') return route.continue();
        heldSearch();
        await page.waitForTimeout(700);
        try { await route.continue(); } catch (_) {}
      });
      await page.locator('[data-workspace-case-search]').fill('no-such-case');
      await searchRequested;
      await findCase(caseA);
      await page.waitForTimeout(800);
      assert(await page.locator('[data-workspace-case-item="' + caseA + '"]').isVisible());
      await page.unroute('**/api/beescan/cases?*');
      await page.locator('[data-workspace-case-search]').fill('');
      await page.waitForFunction(() => document.querySelectorAll('[data-workspace-case-item]').length === 10);
      await page.keyboard.press('Escape');
      await page.keyboard.press('Escape');
    }
    await page.reload();
    assert.equal(new URL(page.url()).searchParams.get('run_id'), bootstrapId);
    assert.equal(bootstrapPosts, 1);
    events.push({ label: 'bootstrap', case_id: bootstrapId, create_posts: bootstrapPosts });
    for (const width of [390, 800, 1280, 1920]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(base + '/beescan?lang=ru&run_id=' + bootstrapId);
      await page.locator('[data-workspace-case-header]').waitFor();
      const item = await page.evaluate(() => {
        const header = document.querySelector('[data-workspace-case-header]');
        const rail = document.querySelector('.beeui-workspace-rail');
        const canvas = document.querySelector('.beeui-workspace-canvas');
        const rect = node => { const r = node.getBoundingClientRect(); return { left:r.left, right:r.right, top:r.top, bottom:r.bottom, width:r.width }; };
        const style = getComputedStyle(header);
        const workspace = header.closest('[data-canvas-workspace]');
        return { title: header.querySelector('[data-workspace-case-title]').textContent.trim(), header:rect(header), rail:rect(rail), canvas:rect(canvas), workspace:rect(workspace), position:style.position, gap:parseFloat(getComputedStyle(workspace).columnGap) || 0 };
      });
      assert.equal(item.title, 'Noname');
      const segments = await page.locator('[data-workspace-case-header] > button').evaluateAll(buttons => buttons.map(button => {
        const box = button.getBoundingClientRect();
        return { top: box.top, bottom: box.bottom, height: box.height, width: box.width };
      }));
      assert.equal(segments.length, 3);
      for (const segment of segments.slice(1)) {
        for (const key of ['top', 'bottom', 'height']) assert(Math.abs(segment[key] - segments[0][key]) <= 1);
      }
      assert(Math.abs(segments[1].width - segments[2].width) <= 1);
      await page.evaluate(() => window.beeuiSetTheme('dark'));
      const darkSegments = await page.locator('[data-workspace-case-header] > button').evaluateAll(buttons => buttons.map(button => {
        const box = button.getBoundingClientRect();
        return { top: box.top, bottom: box.bottom, height: box.height, width: box.width };
      }));
      for (const segment of darkSegments.slice(1)) {
        for (const key of ['top', 'bottom', 'height']) assert(Math.abs(segment[key] - darkSegments[0][key]) <= 1);
      }
      assert(Math.abs(darkSegments[1].width - darkSegments[2].width) <= 1);
      await page.evaluate(() => window.beeuiSetTheme('light'));
      assert(item.header.left <= item.canvas.left + 16 && item.header.top <= item.canvas.top + 16);
      assert(item.header.right < item.rail.left);
      assert.equal(item.position, 'absolute');
      assert(item.canvas.right >= item.rail.left - item.gap - 1);
      geometry.push({ width, ...item });
      await page.screenshot({ path: output + '.' + width + '.png' });
      await openCases();
      const bounds = await page.locator('.beeui-workspace-cases-submenu').boundingBox();
      assert(bounds && bounds.x >= 0 && bounds.x + bounds.width <= width + 1);
      await page.locator('[data-workspace-case-search]').press('Escape');
      assert(!(await page.locator('.beeui-workspace-cases-submenu').isVisible()));
    }
    stage = 'bootstrap_retry';
    await page.route('**/api/actions/execute?*', async (route, request) => {
      if (request.postDataJSON().action_id !== 'beescan_conversation_create') return route.continue();
      await route.fulfill({ status: 503, contentType: 'application/json', body: '{}' });
    });
    await page.goto(base + '/beescan?lang=ru&panel=network&terminal_session=stale&q=old');
    await page.getByRole('button', { name: 'Повторить', exact: true }).waitFor();
    assert.equal(bootstrapPosts, 2);
    assert.equal(new URL(page.url()).searchParams.get('run_id'), null);
    assert.equal(await page.locator('[data-workspace-case-header], [data-chat-composer], [data-managed-terminal]').count(), 0);
    await page.screenshot({ path: output + '.bootstrap-failure.png' });
    await page.unroute('**/api/actions/execute?*');
    assert.equal(await page.getByRole('button', { name: 'Повторить', exact: true }).isDisabled(), true);
    await page.reload();
    await page.waitForURL(url => /^web-chat-[a-f0-9]{48}$/.test(url.searchParams.get('run_id')));
    const retryUrl = new URL(page.url());
    assert.notEqual(retryUrl.searchParams.get('run_id'), bootstrapId);
    assert.deepEqual([...retryUrl.searchParams.keys()].sort(), ['lang', 'run_id']);
    assert.equal(retryUrl.searchParams.get('lang'), 'ru');
    assert.equal(bootstrapPosts, 3);
    events.push({ label: 'bootstrap_retry', case_id: retryUrl.searchParams.get('run_id'), create_posts: 2 });
    stage = 'new_case';
    const documentsBeforeNewCase = documents;
    await page.locator('[data-chat-composer] textarea[name="message"]').fill('Проверь заголовки HTTP');
    await page.locator('[data-chat-composer] button[type="submit"]').click();
    try {
      await page.waitForFunction(() => new URL(location.href).searchParams.has('run_id'), null, { timeout: 15000 });
    } catch (error) {
      console.error('Case creation notice:', await page.locator('[data-chat-notice]').innerText(), 'Browser errors:', errors, 'HTTP failures:', failures);
      throw error;
    }
    try {
      await page.waitForFunction(() => document.querySelector('[data-workspace-case-title]')?.textContent.trim() === 'Анализ HTTP', null, { timeout: 15000 });
    } catch (error) {
      console.error('Current title:', await page.locator('[data-workspace-case-title]').innerText(), 'Case:', await page.locator('[data-canvas-workspace]').getAttribute('data-workspace-case-id'), 'URL:', page.url());
      throw error;
    }
    await page.locator('[data-workspace-case-title]:not(:disabled)').click();
    await page.locator('.beeui-workspace-title-editor input').fill('Первый кейс');
    await page.locator('.beeui-workspace-title-editor input').press('Enter');
    await page.waitForFunction(() => document.querySelector('[data-workspace-case-title]')?.textContent.trim() === 'Первый кейс');
    assert.equal(documents, documentsBeforeNewCase, 'Unexpected full-document navigation during Case creation or Rename');
    await page.reload();
    assert.equal((await page.locator('[data-workspace-case-title]').innerText()).trim(), 'Первый кейс');
    const editor = page.locator('.beeui-workspace-title-editor input');
    for (const [value, leave] of [
      ['Название после Tab', () => editor.press('Tab')],
      ['Первый кейс', () => page.locator('[data-workspace-canvas], .beeui-workspace-canvas').first().click({ position: { x: 200, y: 90 } })],
    ]) {
      await page.locator('[data-workspace-case-title]:not(:disabled)').click();
      await editor.fill(value);
      await leave();
      await page.waitForFunction(title => document.querySelector('[data-workspace-case-title]')?.textContent.trim() === title, value);
    }
    await page.locator('[data-workspace-case-title]:not(:disabled)').click();
    await editor.fill('Отменённое название');
    await editor.press('Escape');
    assert.equal((await page.locator('[data-workspace-case-title]').innerText()).trim(), 'Первый кейс');
    await openCases();
    assert(await page.locator('[data-workspace-case-menu]').isVisible());
    assert(await page.locator('[data-workspace-case-menu] button:disabled').count() >= 3);
    const search = page.locator('[data-workspace-case-menu] [data-workspace-case-search]');
    await search.fill(caseA.slice(-8));
    await page.locator('[data-workspace-case-menu] a[href*="' + caseA + '"]').waitFor();
    await page.locator('[data-workspace-case-menu] a[href*="' + caseA + '"]').click();
    await page.waitForURL('**/*run_id=' + caseA + '*');
    await openCases();
    await findCase(caseB);
    await page.locator('[data-workspace-case-menu] a[href*="' + caseB + '"]').click();
    await page.waitForURL('**/*run_id=' + caseB + '*');
    assert.equal(await page.locator('[data-canvas-workspace]').getAttribute('data-workspace-case-id'), caseB);
    await verifyGraph(caseB, caseA);
    await openCases();
    await findCase(caseA);
    await page.locator('[data-workspace-case-menu] a[href*="' + caseA + '"]').click();
    await page.waitForURL('**/*run_id=' + caseA + '*');
    assert.equal(await page.locator('[data-canvas-workspace]').getAttribute('data-workspace-case-id'), caseA);
    await verifyGraph(caseA, caseB);
    stage = 'stale_target_modal';
    const targetDocuments = documents;
    const targetAction = await page.locator('[data-beeui-chat]').evaluate(node => JSON.parse(node.getAttribute('data-composer')).menu.items.find(item => item.id === 'target').action);
    await page.locator('[data-chat-menu="target"]').evaluate(node => node.click());
    const targetDialog = page.getByRole('dialog').filter({ has: page.locator('input[name="value"]') });
    await targetDialog.waitFor();
    await targetDialog.locator('input[name="value"]').fill('https://fresh.example');
    const concurrentTarget = await page.evaluate(async action => {
      const csrf = await (await fetch('/auth/csrf')).json();
      const response = await fetch('/api/actions/execute?lang=ru', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf.data.csrf_token }, body: JSON.stringify({ action_id: action.action_id, payload: { ...action.args, value: 'https://previous.example' } }) });
      return response.json();
    }, targetAction);
    assert.equal(concurrentTarget.ok, true);
    await targetDialog.locator('button[type="submit"]').click();
    await targetDialog.waitFor({ state: 'hidden' });
    await page.waitForFunction(() => document.querySelector('[data-chip-id="target"]')?.textContent.includes('https://fresh.example'));
    assert.equal(documents, targetDocuments);
    stage = 'result_modal';
    await page.waitForTimeout(1000);
    const resultDetails = await page.evaluate(async id => {
      const href = '/beescan/cases/' + id + '?lang=ru';
      const started = performance.now();
      const response = await fetch(href, { credentials: 'same-origin', redirect: 'manual' });
      const markup = await response.text();
      const parsed = new DOMParser().parseFromString(markup, 'text/html');
      const workspace = document.querySelector('[data-beeui-chat]');
      const card = workspace.querySelector('[data-chat-result-template]').content.firstElementChild.cloneNode(true);
      card.setAttribute('href', href);
      card.querySelector('[data-execution-name]').textContent = 'Result';
      workspace.append(card);
      return { status: response.status, redirected: response.redirected, type: response.headers.get('content-type'), bytes: new TextEncoder().encode(markup).length, elapsed: performance.now() - started, detail: !!parsed.querySelector('.beeui-detail-sections, .page-body') };
    }, caseA);
    assert.equal(resultDetails.status, 200);
    assert.match(resultDetails.type, /^text\/html/);
    assert(resultDetails.bytes > 0 && resultDetails.detail);
    events.push({ label: 'result_response', stage, ...resultDetails });
    const resultCard = page.locator('[data-beeui-chat] > .beeui-result-card').last();
    for (let attempt = 0; attempt < 2; attempt++) {
      await resultCard.click();
      const resultDialog = page.locator('.modal.show').filter({ hasText: 'Result' });
      await resultDialog.locator('.modal-body .beeui-detail-sections, .modal-body .page-body').first().waitFor();
      await resultDialog.locator('[data-bs-dismiss="modal"]').first().click();
      await resultDialog.waitFor({ state: 'hidden' });
    }
    assert.equal(documents, targetDocuments);
    await resultCard.evaluate(node => node.remove());
    const clearedTarget = await page.evaluate(async id => {
      const projection = await (await fetch('/api/beescan/status?run_id=' + id + '&lang=ru&canvas=controls')).json();
      const action = projection.data.presentation.canvas_composer.menu.items.find(item => item.id === 'target').action;
      const csrf = await (await fetch('/auth/csrf')).json();
      const response = await fetch('/api/actions/execute?lang=ru', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf.data.csrf_token }, body: JSON.stringify({ action_id: action.action_id, payload: { ...action.args, value: '' } }) });
      return response.json();
    }, caseA);
    assert.equal(clearedTarget.ok, true);
    await page.reload();
    stage = 'existing_case_delayed_response';
    const documentsBeforeSend = documents;
    await snapshot('before_send');
    const staleNonce = await page.locator('[data-workspace-case-title]').evaluate(node => JSON.parse(node.getAttribute('data-workspace-title-rename')).args.nonce);
    let releaseResponse, controlsIntercepted = false;
    const gate = new Promise(resolve => { releaseResponse = resolve; });
    let controlsHeldResolve, controlsSettledResolve;
    const controlsHeld = new Promise(resolve => { controlsHeldResolve = resolve; });
    const controlsSettled = new Promise(resolve => { controlsSettledResolve = resolve; });
    await page.route('**/api/beescan/status?*', async (route, request) => {
      const url = new URL(request.url());
      if (!controlsIntercepted && url.searchParams.get('run_id') === caseA && url.searchParams.get('canvas') === 'controls') {
        const response = await route.fetch();
        const envelope = await response.json();
        const header = envelope.data?.presentation?.canvas_header;
        if (header?.title !== 'Анализ HTTP') return route.fulfill({ response });
        controlsIntercepted = true;
        events.push({ label: 'controls_held', stage, case_id: header?.case_id || null, title: header?.title || null, version: header?.version || null, action_digest: header?.rename?.args?.nonce ? digest(header.rename.args.nonce) : null, status: response.status() });
        controlsHeldResolve();
        await gate;
        await route.fulfill({ response });
        controlsSettledResolve();
      } else await route.continue();
    });
    await page.locator('[data-chat-composer] textarea[name="message"]').fill('Проверь заголовки HTTP');
    await page.locator('[data-chat-composer] button[type="submit"]').click();
    await Promise.race([controlsHeld, page.waitForTimeout(15000).then(() => { throw new Error('Updated Case header response was not requested'); })]);
    assert.equal(await page.locator('[data-workspace-case-title]').getAttribute('aria-busy'), 'true');
    assert(await page.locator('[data-workspace-case-title]').isDisabled());
    await page.screenshot({ path: output + '.delayed.png' });
    await snapshot('before_release');
    releaseResponse();
    await controlsSettled;
    await snapshot('after_release');
    await page.unroute('**/api/beescan/status?*');
    try {
      await page.waitForFunction(() => document.querySelector('[data-workspace-case-title]')?.textContent.trim() === 'Анализ HTTP', null, { timeout: 15000 });
    } catch (error) {
      console.error('Existing Case title:', await page.locator('[data-workspace-case-title]').innerText(), 'Notice:', await page.locator('[data-chat-notice]').innerText(), 'Browser errors:', errors);
      throw error;
    }
    await page.locator('[data-workspace-case-title]:not(:disabled)').waitFor();
    await verifyHeader('Анализ HTTP', staleNonce);
    await page.locator('[data-workspace-case-title]:not(:disabled)').click();
    await page.locator('.beeui-workspace-title-editor input').fill('Кейс A');
    await page.locator('.beeui-workspace-title-editor input').press('Enter');
    await page.waitForFunction(() => document.querySelector('[data-workspace-case-title]')?.textContent.trim() === 'Кейс A');
    await page.locator('[data-workspace-case-title]:not(:disabled)').waitFor();
    await verifyHeader('Кейс A', staleNonce);
    assert.equal(documents, documentsBeforeSend, 'Unexpected full-document navigation during Send or Rename');
    stage = 'out_of_order_header';
    const previousAction = await page.locator('[data-workspace-case-title]').evaluate(node => JSON.parse(node.getAttribute('data-workspace-title-rename')));
    let releaseOlder, olderHeldResolve, olderSettledResolve, olderIntercepted = false;
    const olderGate = new Promise(resolve => { releaseOlder = resolve; });
    const olderHeld = new Promise(resolve => { olderHeldResolve = resolve; });
    const olderSettled = new Promise(resolve => { olderSettledResolve = resolve; });
    await page.route('**/api/beescan/status?*', async (route, request) => {
      const url = new URL(request.url());
      if (!olderIntercepted && url.searchParams.get('run_id') === caseA && url.searchParams.get('canvas') === 'controls') {
        olderIntercepted = true;
        const response = await route.fetch();
        const data = await response.json();
        events.push({ label: 'older_controls_held', stage, title: data.data?.presentation?.canvas_header?.title, version: data.data?.presentation?.canvas_header?.version });
        olderHeldResolve();
        await olderGate;
        await route.fulfill({ response });
        olderSettledResolve();
      } else await route.continue();
    });
    await page.evaluate(() => { document.querySelector('[data-canvas-workspace]').beeuiRefreshCaseHeader(); });
    await Promise.race([olderHeld, page.waitForTimeout(15000).then(() => { throw new Error('Older header response was not requested'); })]);
    const renamed = await page.evaluate(async action => {
      const csrf = await (await fetch('/auth/csrf')).json();
      const response = await fetch('/api/actions/execute?lang=ru', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf.data.csrf_token }, body: JSON.stringify({ action_id: action.action_id, payload: { ...action.args, title: 'Кейс A новый' } }) });
      return { status: response.status, data: await response.json() };
    }, previousAction);
    assert.equal(renamed.status, 200);
    assert.equal(renamed.data.ok, true);
    await page.evaluate(() => { document.querySelector('[data-canvas-workspace]').beeuiRefreshCaseHeader(); });
    await page.waitForFunction(() => document.querySelector('[data-workspace-case-title]')?.textContent.trim() === 'Кейс A новый');
    releaseOlder();
    await olderSettled;
    await page.unroute('**/api/beescan/status?*');
    await verifyHeader('Кейс A новый', previousAction.args.nonce);
    await snapshot('older_response_released');
    stage = 'header_error_recovery';
    await page.route('**/api/beescan/status?*', async (route, request) => {
      if (new URL(request.url()).searchParams.get('canvas') === 'controls') await route.fulfill({ status: 503, contentType: 'application/json', body: '{}' });
      else await route.continue();
    });
    await page.evaluate(() => { document.querySelector('[data-canvas-workspace]').beeuiRefreshCaseHeader(); });
    await page.waitForFunction(() => document.querySelector('[data-chat-notice]')?.textContent.includes('Не удалось обновить заголовок'));
    assert.equal(await page.locator('[data-workspace-case-title]').getAttribute('aria-busy'), null);
    assert(await page.locator('[data-workspace-case-title]').isDisabled());
    await page.unroute('**/api/beescan/status?*');
    await page.evaluate(() => { document.querySelector('[data-canvas-workspace]').beeuiRefreshCaseHeader(); });
    await page.locator('[data-workspace-case-title]:not(:disabled)').waitFor();
    await verifyHeader('Кейс A новый');
    stage = 'rename_validation';
    let renamePosts = 0;
    let refused = false;
    await page.route('**/api/actions/execute?*', async (route, request) => {
      if (request.postDataJSON().action_id !== 'beescan_rename') return route.continue();
      renamePosts += 1;
      if (refused) return route.continue();
      refused = true;
      await route.fulfill({ status: 503, contentType: 'application/json', body: '{}' });
    });
    await page.locator('[data-workspace-case-title]:not(:disabled)').click();
    await editor.fill('   ');
    await editor.press('Enter');
    assert.equal(await editor.getAttribute('aria-invalid'), 'true');
    assert.equal(renamePosts, 0);
    await editor.fill('Новое название');
    await editor.press('Enter');
    await page.locator('.beeui-workspace-title-editor [role=alert]').filter({ hasText: /.+/ }).waitFor();
    assert.equal(await editor.inputValue(), 'Новое название');
    await editor.press('Escape');
    assert.equal(renamePosts, 1);
    assert.equal(metadata(caseA).title, 'Кейс A новый');
    await page.unroute('**/api/actions/execute?*');
    stage = 'row_rename';
    await openCases();
    await findCase(caseB);
    const caseBRow = page.locator('[data-workspace-case-item="' + caseB + '"]');
    for (const width of [1440, 768, 390]) {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      await page.waitForTimeout(250);
      const rowToggle = caseBRow.locator('[data-workspace-row-toggle]');
      const before = await caseBRow.evaluate(row => ({ height: row.getBoundingClientRect().height, scroll: row.parentElement.scrollHeight }));
      await rowToggle.click();
      const popup = page.locator('body > .beeui-workspace-row-overlay');
      await popup.waitFor().catch(async error => { throw new Error(`${error.message}; width=${width}; toggle=${await rowToggle.evaluate(button => button.outerHTML)}; diagnostics=${JSON.stringify(await page.evaluate(() => window.headerDiagnostics.slice(-10)))}; errors=${JSON.stringify(errors)}`); });
      const geometry = await popup.evaluate(menu => {
        const rect = menu.getBoundingClientRect();
        return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom, width: innerWidth, height: innerHeight,
          hit: [...menu.querySelectorAll('button')].map(button => { const r = button.getBoundingClientRect(); const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); return hit === button || button.contains(hit); }) };
      });
      assert(geometry.left >= 0 && geometry.top >= 0 && geometry.right <= geometry.width && geometry.bottom <= geometry.height);
      assert.deepEqual(geometry.hit, [true, true]);
      assert.deepEqual(await caseBRow.evaluate(row => ({ height: row.getBoundingClientRect().height, scroll: row.parentElement.scrollHeight })), before);
      await page.keyboard.press('Escape');
      assert.equal(await popup.count(), 0);
      assert(await rowToggle.evaluate(button => document.activeElement === button), `width=${width}; active=${await page.evaluate(() => document.activeElement.outerHTML)}; diagnostics=${JSON.stringify(await page.evaluate(() => window.headerDiagnostics.slice(-3)))}`);
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    await caseBRow.getByRole('button', { name: /Действия:/ }).click();
    assert.equal(await page.locator('[data-canvas-workspace]').getAttribute('data-workspace-case-id'), caseA);
    await page.locator('.beeui-workspace-row-overlay').getByRole('button', { name: 'Переименовать', exact: true }).click();
    const rowDialog = page.getByRole('dialog');
    await rowDialog.getByLabel('Название').fill('Кейс B');
    await rowDialog.getByRole('button', { name: 'Выполнить', exact: true }).click();
    await rowDialog.waitFor({ state: 'hidden' });
    await openCases();
    await findCase(caseB);
    await page.waitForFunction(id => document.querySelector(`[data-workspace-case-item="${id}"] [data-workspace-row-title]`)?.textContent === 'Кейс B', caseB);
    assert.equal(await caseBRow.locator('[data-workspace-row-title]').textContent(), 'Кейс B');
    assert.equal(metadata(caseB).title, 'Кейс B');
    assert.equal(metadata(caseA).title, 'Кейс A новый');
    await page.locator('[data-workspace-case-search]').press('Escape');
    await page.locator('[data-workspace-cases-toggle]').press('Escape');
    stage = 'duplicate_case';
    await page.getByRole('button', { name: 'Действия кейса', exact: true }).click();
    await page.getByRole('button', { name: 'Дублировать', exact: true }).click();
    const dialog = page.getByRole('dialog');
    assert.match(await dialog.innerText(), /Скопировать название и цель/);
    await dialog.getByRole('button', { name: 'Выполнить', exact: true }).click();
    await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId !== id, caseA);
    const duplicateId = await page.locator('[data-canvas-workspace]').getAttribute('data-workspace-case-id');
    assert(duplicateId && duplicateId !== caseA);
    await verifyHeader('Кейс A новый');
    assert.equal(metadata(caseA).title, 'Кейс A новый');
    stage = 'dedicated_new_case';
    let createPosts = 0;
    page.on('request', request => {
      if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/actions/execute' && request.postDataJSON().action_id === 'beescan_conversation_create') createPosts += 1;
    });
    const staleAge = await page.locator('[data-workspace-new-case]').evaluate((button, nonce) => {
      const action = JSON.parse(button.getAttribute('data-workspace-new-case'));
      action.args.nonce = nonce;
      button.setAttribute('data-workspace-new-case', JSON.stringify(action));
      return Math.floor(Date.now() / 1000) - Number(nonce.split('.')[0]);
    }, expiredNewCaseNonce);
    assert(staleAge > 600, `new Case HTML action fixture must be expired: ${staleAge}`);
    events.push({ label: 'expired_new_case_action', age_seconds: staleAge });
    await page.locator('[data-workspace-new-case]').evaluate(button => { button.click(); button.click(); });
    await page.waitForFunction(id => document.querySelector('[data-canvas-workspace]')?.dataset.workspaceCaseId !== id, duplicateId);
    await verifyHeader('Noname');
    assert.equal(createPosts, 1);
    events.push({ label: 'expired_new_case_created', create_posts: createPosts });
    const runsBeforeAmbiguousPost = liveRunNames();
    let ambiguousCreatePosts = 0;
    await page.route('**/api/actions/execute?*', async route => {
      if (route.request().postDataJSON().action_id !== 'beescan_conversation_create') return route.continue();
      ambiguousCreatePosts += 1;
      const response = await route.fetch();
      assert.equal(response.status(), 200);
      await route.abort('failed');
    });
    const lostCreateResponse = page.waitForEvent('requestfailed', request =>
      request.method() === 'POST' && new URL(request.url()).pathname === '/api/actions/execute'
    );
    await page.locator('[data-workspace-new-case]').click();
    await lostCreateResponse;
    await page.locator('[data-workspace-case-error]').filter({ hasText: 'Проверьте список кейсов, прежде чем повторять.' }).waitFor();
    assert.equal(await page.locator('[data-workspace-new-case]').isDisabled(), true);
    assert.equal(ambiguousCreatePosts, 1);
    assert.equal(liveRunNames().length, runsBeforeAmbiguousPost.length + 1);
    await page.locator('[data-workspace-new-case]').evaluate(button => button.click());
    await page.waitForTimeout(100);
    assert.equal(ambiguousCreatePosts, 1);
    assert.equal(liveRunNames().length, runsBeforeAmbiguousPost.length + 1);
    events.push({ label: 'ambiguous_create_response', accepted_cases: 1, repeated_posts: ambiguousCreatePosts, button_disabled: true });
    await page.unroute('**/api/actions/execute?*');
    await page.goBack();
    await verifyHeader('Кейс A новый');
    await page.goForward();
    await verifyHeader('Noname');
    stage = 'delete_other_case';
    const currentId = new URL(page.url()).searchParams.get('run_id');
    const neighborBefore = fs.readFileSync(`${storage}/runs/${currentId}/module-beescan/web_owner.json`);
    const snapshotTree = dir => Object.fromEntries(fs.readdirSync(dir, { recursive: true, withFileTypes: true }).filter(entry => entry.isFile()).map(entry => {
      const file = require('path').join(entry.parentPath || entry.path, entry.name);
      return [require('path').relative(dir, file), fs.readFileSync(file).toString('base64')];
    }));
    const otherBefore = snapshotTree(`${storage}/runs/${caseB}`);
    let deletePosts = 0;
    page.on('request', request => {
      if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/actions/execute' && request.postDataJSON().action_id === 'beescan_delete') deletePosts += 1;
    });
    await openCases();
    const duplicateRow = page.locator('[data-workspace-case-item="' + duplicateId + '"]');
    await duplicateRow.getByRole('button', { name: /Действия:/ }).click();
    await page.locator('.beeui-workspace-row-overlay').getByRole('button', { name: 'Удалить', exact: true }).click();
    let deleteDialog = page.getByRole('dialog');
    assert((await deleteDialog.innerText()).includes('Удалить „Кейс A новый“? Это действие нельзя отменить.'));
    assert(!(await deleteDialog.innerText()).includes(duplicateId));
    await deleteDialog.getByRole('button', { name: 'Удалить', exact: true }).evaluate(button => { button.click(); button.click(); });
    await deleteDialog.waitFor({ state: 'hidden' });
    assert.equal(deletePosts, 1);
    assert(!fs.existsSync(`${storage}/runs/${duplicateId}`));
    assert.equal(new URL(page.url()).searchParams.get('run_id'), currentId);
    assert.deepEqual(fs.readFileSync(`${storage}/runs/${currentId}/module-beescan/web_owner.json`), neighborBefore);
    assert.equal((await page.request.get(base + '/beescan?run_id=' + duplicateId)).status(), 403);
    stage = 'delete_active_case';
    const runsBeforeActiveDelete = liveRunNames().length;
    await page.getByRole('button', { name: 'Действия кейса', exact: true }).click();
    await page.locator('[data-workspace-case-menu] > [data-workspace-delete]').click();
    deleteDialog = page.getByRole('dialog');
    assert((await deleteDialog.innerText()).includes('Удалить „Noname“? Это действие нельзя отменить.'));
    assert(!(await deleteDialog.innerText()).includes(currentId));
    const deleteNavigation = page.waitForNavigation({ waitUntil: 'load' });
    await deleteDialog.getByRole('button', { name: 'Удалить', exact: true }).click();
    await deleteNavigation;
    assert.equal(new URL(page.url()).searchParams.get('run_id'), null);
    assert(!fs.existsSync(`${storage}/runs/${currentId}`));
    assert.equal((await page.request.get(base + '/beescan?run_id=' + currentId)).status(), 403);
    assert.equal(liveRunNames().length, runsBeforeActiveDelete - 1);
    assert.equal(await page.locator('[data-workspace-case-header], [data-chat-composer]').count(), 0);
    await page.waitForTimeout(100);
    await page.reload();
    assert.equal(new URL(page.url()).searchParams.get('run_id'), null);
    assert.equal(liveRunNames().length, runsBeforeActiveDelete - 1);
    await page.goBack();
    assert.notEqual(new URL(page.url()).searchParams.get('run_id'), currentId);
    await page.goForward();
    assert.equal(new URL(page.url()).searchParams.get('run_id'), null);
    assert.equal(await page.locator('[data-workspace-case-header], [data-chat-composer]').count(), 0);
    assert(fs.existsSync(`${storage}/runs/${caseA}`));
    assert.deepEqual(snapshotTree(`${storage}/runs/${caseB}`), otherBefore);
    await page.goto(base + '/beescan?lang=ru&run_id=' + caseB);
    stage = 'delete_nonempty_case';
    await openCases();
    await findCase(caseA);
    const nonemptyRow = page.locator('[data-workspace-case-item="' + caseA + '"]');
    await nonemptyRow.getByRole('button', { name: /Действия:/ }).click();
    await page.locator('.beeui-workspace-row-overlay').getByRole('button', { name: 'Удалить', exact: true }).click();
    deleteDialog = page.getByRole('dialog');
    await deleteDialog.getByRole('button', { name: 'Удалить', exact: true }).click();
    await deleteDialog.waitFor({ state: 'hidden' });
    assert(!fs.existsSync(`${storage}/runs/${caseA}`));
    stage = 'delete_terminal_and_attachment';
    await openCases();
    await findCase(deleteCase);
    const attachmentRow = page.locator('[data-workspace-case-item="' + deleteCase + '"]');
    await attachmentRow.getByRole('button', { name: /Действия:/ }).click();
    await page.locator('.beeui-workspace-row-overlay').getByRole('button', { name: 'Удалить', exact: true }).click();
    deleteDialog = page.getByRole('dialog');
    const ownerPath = `${storage}/runs/${deleteCase}/module-beescan/web_owner.json`;
    const ownerRecord = fs.readFileSync(ownerPath);
    fs.unlinkSync(ownerPath);
    await deleteDialog.getByRole('button', { name: 'Удалить', exact: true }).click();
    await page.waitForFunction(() => document.querySelector('.beeui-action-message')?.textContent.includes('невозможно подтвердить принадлежность'));
    assert(events.some(event => event.label === 'response' && event.path === '/api/actions/execute' && event.status === 409 && event.error?.includes('ownership_unconfirmed')));
    fs.writeFileSync(ownerPath, ownerRecord, { mode: 0o600 });
    await deleteDialog.getByRole('button', { name: 'Удалить', exact: true }).click();
    await deleteDialog.waitFor({ state: 'hidden' });
    assert(!fs.existsSync(`${storage}/runs/${deleteCase}`));
    assert(!fs.existsSync(`${storage}/attachments/${deleteUpload}`));
    assert.equal((await page.request.get(base + '/beescan?run_id=' + deleteCase)).status(), 403);
    await openCases();
    assert.equal(await page.locator('[data-workspace-case-item="' + deleteCase + '"]').count(), 0);
    await page.reload();
    await openCases();
    assert.equal(await page.locator('[data-workspace-case-item="' + deleteCase + '"]').count(), 0);
    await page.evaluate(() => localStorage.setItem('beeui-theme', 'dark'));
    const english = new URL(page.url());
    english.searchParams.set('lang', 'en');
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(english.href);
    assert.equal(await page.locator('html').getAttribute('data-bs-theme'), 'dark');
    await page.getByRole('button', { name: 'Case actions', exact: true }).click();
    await page.getByRole('button', { name: 'Cases', exact: true }).click();
    await page.getByRole('searchbox', { name: 'Search Cases' }).waitFor();
    await page.screenshot({ path: output + '.390.dark.en.png' });
    stage = 'row_overlay_workspace_cleanup';
    const cleanupToggle = page.locator('[data-workspace-case-item] [data-workspace-row-toggle]').first();
    await cleanupToggle.waitFor();
    await cleanupToggle.click();
    await page.locator('body > .beeui-workspace-row-overlay').waitFor();
    const cleanupPosts = [];
    const captureCleanupPost = request => {
      if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/actions/execute') cleanupPosts.push(request.postData());
    };
    page.on('request', captureCleanupPost);
    await page.evaluate(() => {
      const workspace = document.querySelector('[data-canvas-workspace]');
      if (!workspace.isConnected || typeof workspace.beeuiWorkspaceCleanup !== 'function') throw new Error('Workspace cleanup unavailable');
      workspace.beeuiWorkspaceCleanup();
    });
    assert.equal(await page.locator('body > .beeui-workspace-row-overlay').count(), 0);
    assert.equal(await cleanupToggle.getAttribute('aria-expanded'), 'false');
    assert.equal(await page.locator('[role="dialog"]:visible').count(), 0);
    await page.waitForTimeout(100);
    page.off('request', captureCleanupPost);
    assert.deepEqual(cleanupPosts, []);
    const touchContext = await browser.newContext({ storageState: await page.context().storageState(), hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } });
    try {
      const touchPage = await touchContext.newPage();
      await touchPage.goto(page.url());
      await touchPage.getByRole('button', { name: 'Case actions', exact: true }).tap();
      await touchPage.getByRole('button', { name: 'Cases', exact: true }).tap();
      await touchPage.getByRole('searchbox', { name: 'Search Cases' }).waitFor();
    } finally { await touchContext.close(); }
    stage = 'delete_terminal_history_and_child';
    await page.goto(base + '/beescan?lang=ru&run_id=' + caseB);
    await openCases();
    await findCase(caseB);
    const terminalRow = page.locator('[data-workspace-case-item="' + caseB + '"]');
    await terminalRow.getByRole('button', { name: /Действия:/ }).click();
    await page.locator('.beeui-workspace-row-overlay').getByRole('button', { name: 'Удалить', exact: true }).click();
    deleteDialog = page.getByRole('dialog');
    assert((await deleteDialog.innerText()).includes('Удалить „Кейс B“? Это действие нельзя отменить.'));
    await deleteDialog.getByRole('button', { name: 'Удалить', exact: true }).click();
    await deleteDialog.waitFor({ state: 'hidden' });
    assert(!fs.existsSync(`${storage}/runs/${caseB}`));
    assert.deepEqual(errors, []);
    assert.deepEqual(externalRequests, []);
    stage = 'complete';
  } finally {
    try { await snapshot('final'); await page.screenshot({ path: output + '.final.png' }); } catch (_) {}
    fs.writeFileSync(output + '.json', JSON.stringify({ stage, geometry, errors, failures, events }, null, 2));
    await browser.close();
  }
})().catch(error => {
  if (!fs.existsSync(output + '.json')) fs.writeFileSync(output + '.json', JSON.stringify({ stage: 'browser_start', errors: [error.message] }));
  console.error(error.stack);
  process.exitCode = 1;
});
