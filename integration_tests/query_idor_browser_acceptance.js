const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require(process.argv[2]);
const [caseId, resultPath] = process.argv.slice(3);
const base = 'http://127.0.0.1:18768';

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.BEEAGENT_BROWSER_EXECUTABLE || '/usr/bin/google-chrome',
    chromiumSandbox: true,
  });
  let releasePageTabRequest;
  try {
    const page = await browser.newPage();
    await page.addInitScript(() => {
      const nativeFetch = window.fetch.bind(window);
      window.__beeuiLostChatResponse = { active: false, posts: 0, started: false, outcome: null };
      window.__releaseBeeuiLostChatResponse = null;
      window.fetch = async (input, init) => {
        const requestUrl = new URL(typeof input === 'string' ? input : input.url, location.href);
        const requestMethod = init?.method || (input instanceof Request ? input.method : 'GET');
        const state = window.__beeuiLostChatResponse;
        if (!state.active || requestUrl.pathname !== '/api/actions/execute' || requestMethod !== 'POST') {
          return nativeFetch(input, init);
        }
        state.posts += 1;
        state.started = true;
        await new Promise(resolve => { window.__releaseBeeuiLostChatResponse = resolve; });
        const savedResponse = await nativeFetch(input, init);
        const savedEnvelope = await savedResponse.clone().json().catch(() => ({}));
        state.outcome = {
          httpStatus: savedResponse.status,
          accepted: savedEnvelope.ok === true,
          errorCode: savedEnvelope.error?.code || null,
        };
        if (!state.lose) return savedResponse;
        return new Response(JSON.stringify({ ok: false, error: { code: 'upstream_response_lost' } }), {
          status: 502,
          headers: { 'Content-Type': 'application/json' },
        });
      };
    });
    await page.goto(base + '/beescan?run_id=' + encodeURIComponent(caseId));
    if (page.url().includes('/auth/login')) {
      await page.getByLabel('Username').fill('alice');
      await page.getByLabel('Password or legacy token').fill('test-token-alice');
      await page.getByRole('button', { name: 'Sign in' }).click();
      await page.goto(base + '/beescan?run_id=' + encodeURIComponent(caseId));
    }
    await page.waitForSelector('[data-canvas-workspace]');
    const requestPaths = [];
    page.on('request', request => {
      try { requestPaths.push(request.method() + ' ' + new URL(request.url()).pathname); }
      catch (_) { requestPaths.push('invalid request URL'); }
    });
    const inspect = async () => {
      const workspaceCase = await page.locator('[data-canvas-workspace]').getAttribute('data-workspace-case-id');
      const messages = await page.locator('[data-chat-messages]').innerText();
      const graph = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseId) + '&canvas=graph');
      const graphEnvelope = await graph.json();
      const graphProjection = graphEnvelope.data?.presentation?.canvas_graph;
      const network = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseId) + '&canvas=network');
      const networkEnvelope = await network.json();
      const networkRows = networkEnvelope.data?.presentation?.network?.rows ?? [];
      const redirectRow = networkRows.find(row => row.status === '302');
      const redirectInspector = redirectRow?.details?.href
        ? await page.request.get(new URL(redirectRow.details.href, base).toString())
        : null;
      const stateResponse = await page.request.get(base + '/api/beescan/query-id-or-state');
      const state = await stateResponse.json();
      return {
        workspaceCase,
        messages,
        messageCount: state.message_count,
        domGraphNodes: await page.locator('[data-graph-node]').count(),
        sessionStates: state.session_states,
        stateRunCount: state.runs,
        graphOk: graph.ok() && graphEnvelope.ok,
        graphNodes: graphProjection?.nodes?.length ?? 0,
        graphEdges: graphProjection?.edges?.length ?? 0,
        findingSupportEdges: graphProjection?.edges?.filter(edge => edge.relation === 'supports').length ?? 0,
        networkOk: network.ok() && networkEnvelope.ok,
        networkRows: networkRows.length,
        networkStatusPaths: networkRows.map(row => ({ path: row.path, status: row.status, evidence: row.evidence })),
        redirectInspectorStatus: redirectInspector?.status() ?? null,
      };
    };
    const readHistoryPage = async () => page.locator('[data-chat-messages] [data-message-id]').evaluateAll(nodes =>
      nodes.map(node => ({ id: node.dataset.messageId, text: node.innerText }))
    );
    const currentHistoryPage = async () => page.evaluate(() =>
      new URL(location.href).searchParams.get('message_page')
    );
    const clickHistoryLink = async link => {
      const href = await link.getAttribute('href');
      const target = new URL(href, page.url());
      const targetPage = target.searchParams.get('message_page');
      if ((await currentHistoryPage()) === targetPage) return;
      await link.evaluate(node => node.click());
      await page.waitForFunction(({ expectedCase, expectedPage }) => {
        const url = new URL(location.href);
        return url.searchParams.get('run_id') === expectedCase &&
          url.searchParams.get('message_page') === expectedPage;
      }, { expectedCase: caseId, expectedPage: targetPage });
    };
    const collectHistory = async () => {
      const nav = page.locator('[data-chat-history-pagination]');
      const first = nav.locator('a[href*="message_page=0"]');
      const navigationEvidence = {
        firstCount: await first.count(),
        links: await nav.locator('a').evaluateAll(nodes => nodes.map(node => ({ text: node.innerText, href: node.getAttribute('href') }))),
      };
      if (await first.count() && (await currentHistoryPage()) !== '0') await clickHistoryLink(first);
      const all = [];
      const visits = [];
      let resultActionPage = null;
      for (let pageNumber = 0; pageNumber < 20; pageNumber += 1) {
        const current = await readHistoryPage();
        if (await page.locator('[data-chat-message-action]').filter({ hasText: /Reveal API key once|Получить API key один раз/ }).count()) resultActionPage = pageNumber;
        all.push(...current);
        const pageToken = await currentHistoryPage();
        visits.push({
          status: pageToken === null
            ? 'latest'
            : 'page ' + (Number(pageToken) + 1),
          checkpoints: current.filter(item => item.text.includes('Browser history checkpoint')).length,
          actions: await page.locator('[data-chat-message-action]').evaluateAll(nodes => nodes.map(node => node.innerText)),
        });
        const currentPage = pageToken;
        if (currentPage === null) break;
        const targetPage = Number(currentPage) + 1;
        const nextLink = nav.locator('a[href*="message_page=' + targetPage + '"]');
        const latest = nav.locator('a:not([href*="message_page="])');
        if (await nextLink.count()) await clickHistoryLink(nextLink.first());
        else if (await latest.count() && currentPage !== null) await clickHistoryLink(latest.first());
        else break;
      }
      return { all, visits, navigationEvidence, resultActionPage };
    };
    const sendChatMessage = async (message, beforeSubmit, expectVisible = true) => {
      const input = page.locator('[data-chat-composer] textarea[name="message"]');
      if (beforeSubmit) await beforeSubmit();
      await input.fill(message);
      assert.equal(await input.inputValue(), message, 'Chat draft changed before submission');
      await page.locator('[data-chat-composer] button[type="submit"]').click();
      if (expectVisible) await page.waitForFunction(value =>
        Array.from(document.querySelectorAll('[data-chat-messages] [data-message-id]'))
          .some(node => node.innerText.includes(value)), message
      );
      await page.waitForFunction(value =>
        !Array.from(document.querySelectorAll('[data-chat-messages] [data-chat-pending]'))
          .some(node => node.innerText.includes(value)), message
      );
    };
    const verifyOptimisticChat = async (message, visibleText, secret, loseResponse = false) => {
      const input = page.locator('[data-chat-composer] textarea[name="message"]');
      await input.fill(message);
      let posts = 0;
      let lostResponseOutcome = null;
      const priorMessageIds = await page.locator('[data-chat-messages] [data-message-id]')
        .evaluateAll(nodes => nodes.map(node => node.dataset.messageId));
      const actionResponsePromise = loseResponse ? null : page.waitForResponse(response =>
        new URL(response.url()).pathname === '/api/actions/execute'
      );
      actionResponsePromise?.catch(() => {});
      await page.evaluate(lose => {
        window.__beeuiLostChatResponse = {
          active: true,
          lose,
          posts: 0,
          started: false,
          outcome: null,
        };
      }, loseResponse);
      await page.locator('[data-chat-composer] button[type="submit"]').click();
      await Promise.race([
        page.waitForFunction(() => window.__beeuiLostChatResponse?.started),
        page.waitForTimeout(10000).then(async () => {
          const chat = await page.evaluate(() => ({
            state: window.__beeuiLostChatResponse,
            inputLength: document.querySelector('[data-chat-composer] textarea[name="message"]')?.value.length,
            inputValid: document.querySelector('[data-chat-composer] textarea[name="message"]')?.checkValidity(),
            formValid: document.querySelector('[data-chat-composer]')?.checkValidity(),
            submitDisabled: document.querySelector('[data-chat-composer] button[type="submit"]')?.disabled,
            notice: document.querySelector('[data-chat-notice]')?.textContent,
          }));
          throw new Error('Action request not observed: ' + requestPaths.slice(-12).join(', ') + ' ' + JSON.stringify(chat));
        }),
      ]);
      const pending = page.locator('[data-chat-messages] [data-chat-pending]');
      await pending.waitFor({ state: 'visible' });
      const body = await pending.locator('.chat-bubble-body').innerText();
      if (secret) {
        assert(!body.includes(secret), JSON.stringify({ body, secret }));
        assert.notEqual(body, message, 'A credential-bearing message appeared in the optimistic bubble');
      } else {
        assert(body.includes(message), JSON.stringify({ body }));
      }
      assert(await pending.locator('.chat-bubble-send-status').isVisible());
      await page.evaluate(() => window.__releaseBeeuiLostChatResponse?.());
      if (secret) {
        const actionResponse = await actionResponsePromise;
        const actionEnvelope = await actionResponse.json();
        const safeActionResult = { status: actionResponse.status(), ok: actionEnvelope.ok, code: actionEnvelope.error?.code };
        assert(!JSON.stringify(actionEnvelope).includes(secret), 'Action response exposed the secret');
        if (actionEnvelope.ok === true) {
          await page.waitForFunction(() =>
            document.querySelectorAll('[data-chat-messages] [data-chat-pending]').length === 0 &&
            !document.querySelector('[data-chat-composer] button[type="submit"]')?.disabled
          );
          await page.waitForFunction(async prefix => {
            const response = await fetch('/api/beescan/query-id-or-state');
            if (!response.ok) return false;
            const state = await response.json();
            return state.chat_diagnostics.operator_prefixes.includes(prefix);
          }, visibleText);
          posts = await page.evaluate(() => window.__beeuiLostChatResponse.posts);
          await page.evaluate(() => { window.__beeuiLostChatResponse.active = false; });
          assert.equal(await input.inputValue(), '');
          assert.equal(await page.locator('[data-chat-messages] [data-message-id]').filter({ hasText: secret }).count(), 0);
          assert(!(await page.content()).includes(secret), 'Secret appeared in the page DOM after submission');
          assert.equal(await page.locator('[data-chat-messages] [data-chat-pending]').count(), 0);
          assert.equal(posts, 1, 'Accepted secret message was POSTed more than once');
          return;
        }
        await page.waitForFunction(() =>
          document.querySelectorAll('[data-chat-messages] [data-chat-pending]').length === 0 &&
          !document.querySelector('[data-chat-composer] button[type="submit"]')?.disabled
        );
        await page.waitForTimeout(1500);
        posts = await page.evaluate(() => window.__beeuiLostChatResponse.posts);
        await page.evaluate(() => { window.__beeuiLostChatResponse.active = false; });
        const draft = await input.inputValue();
        const rejectionState = await page.evaluate(() => {
          const chat = document.querySelector('[data-beeui-chat]');
          const composer = JSON.parse(chat?.getAttribute('data-composer') || 'null');
          return {
            initialized: Boolean(chat?.beeuiChatCleanup),
            caseMatches: composer?.args?.case_id === new URL(location.href).searchParams.get('run_id'),
            sensitive: composer?.sensitive,
            valueLength: chat?.querySelector('[data-chat-composer] textarea[name="message"]')?.value.length,
            notice: chat?.querySelector('[data-chat-notice]')?.textContent,
          };
        });
        assert.equal(draft, message, 'Rejected text was not restored as a draft ' + JSON.stringify({ ...rejectionState, safeActionResult }));
        assert.equal(await page.locator('[data-chat-messages] [data-message-id]').filter({ hasText: secret }).count(), 0);
        assert.equal(posts, 1, 'Rejected secret message was POSTed more than once');
        await input.fill('');
        return;
      }
      if (loseResponse) {
        await page.waitForFunction(() => window.__beeuiLostChatResponse?.outcome);
        lostResponseOutcome = await page.evaluate(() => window.__beeuiLostChatResponse);
        assert.equal(lostResponseOutcome.outcome.httpStatus, 200);
        assert.equal(lostResponseOutcome.posts, 1);
      } else {
        await actionResponsePromise;
        posts = await page.evaluate(() => window.__beeuiLostChatResponse.posts);
        await page.evaluate(() => { window.__beeuiLostChatResponse.active = false; });
      }
      try {
        await page.waitForFunction(value =>
          Array.from(document.querySelectorAll('[data-chat-messages] [data-message-id]'))
            .some(node => node.innerText.includes(value)), visibleText
        );
      } catch (error) {
        const apiResponse = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseId));
        const apiEnvelope = await apiResponse.json();
        const apiMessages = apiEnvelope.data?.presentation?.messages || [];
        const queryState = await (await page.request.get(base + '/api/beescan/query-id-or-state')).json();
        console.error('CHAT_RESPONSE_STATE', JSON.stringify({ chat: queryState.chat_diagnostics, latestPage: queryState.latest_page, sequenceTail: queryState.sequence_tail, dom: await page.evaluate(value => ({
          hasMessagePage: new URL(location.href).searchParams.has('message_page'),
          historyPage: new URL(location.href).searchParams.get('message_page'),
          messageCount: document.querySelector('[data-beeui-chat]')?.dataset.chatMessageCount,
          pendingCount: document.querySelectorAll('[data-chat-messages] [data-chat-pending]').length,
          submitDisabled: document.querySelector('[data-chat-composer] button[type="submit"]')?.disabled,
          visibleMatchCount: Array.from(document.querySelectorAll('[data-chat-messages] [data-message-id]')).filter(node => node.innerText.includes(value)).length,
          senders: Array.from(document.querySelectorAll('[data-chat-messages] [data-message-id]')).slice(-3).map(node => ({ id: node.dataset.messageId, sender: node.classList.contains('chat-bubble-me') ? 'operator' : 'host' })),
        }), visibleText), api: { ok: apiResponse.ok(), messageCount: apiMessages.length, expectedVisible: apiMessages.some(item => item.text?.includes(visibleText)), senders: apiMessages.map(item => item.sender).slice(-5), statuses: apiMessages.map(item => item.status).slice(-5) } }));
        throw error;
      }
      await page.waitForFunction(() =>
        document.querySelectorAll('[data-chat-messages] [data-chat-pending]').length === 0
      );
      await page.evaluate(() => { window.__beeuiLostChatResponse.active = false; });
      const acceptedOperatorCount = await page.locator('[data-chat-messages] [data-message-id]')
        .evaluateAll((nodes, previousIds) => nodes.filter(node =>
          !previousIds.includes(node.dataset.messageId) && node.classList.contains('chat-bubble-me')
        ).length, priorMessageIds);
      assert(acceptedOperatorCount <= 1, 'An accepted message must not be duplicated across the visible history page');
      if (loseResponse) {
        assert.equal(lostResponseOutcome.posts, 1, 'Unknown POST outcome caused a second POST');
        assert.equal(lostResponseOutcome.outcome?.accepted, true, JSON.stringify(lostResponseOutcome));
        await page.evaluate(() => { window.__beeuiLostChatResponse.active = false; });
      }
    };
    const before = await inspect();
    if (process.env.BEEAGENT_BROWSER_LOST_RESPONSE_ONLY === '1') {
      assert.equal(before.workspaceCase, caseId);
      const marker = 'Browser UX lost response reconciliation marker.';
      await verifyOptimisticChat(marker, marker, null, true);
      const after = await inspect();
      assert.equal(after.workspaceCase, caseId);
      assert.equal(new URL(page.url()).searchParams.get('run_id'), caseId);
      assert.equal(new URL(page.url()).searchParams.has('message_page'), false);
      assert.equal(await page.locator('[data-chat-composer] textarea[name="message"]').inputValue(), '');
      const response = await page.request.get(base + '/api/beescan/status?run_id=' + encodeURIComponent(caseId));
      const envelope = await response.json();
      const saved = (envelope.data?.presentation?.messages || []).filter(message =>
        message.sender === 'operator' && message.text === marker
      );
      assert.equal(saved.length, 1, 'Saved Chat history must contain one accepted message');
      fs.writeFileSync(resultPath, JSON.stringify({ before, after, lostResponse: 'reconciled_once' }));
      return;
    }
    assert.equal(before.workspaceCase, caseId, JSON.stringify(before));
    assert(before.messageCount >= 100, JSON.stringify(before));
    assert(before.sessionStates.cookie, JSON.stringify(before));
    assert(before.stateRunCount >= 2, JSON.stringify(before));
    assert(before.graphOk && before.graphNodes > 0, JSON.stringify(before));
    assert(before.graphEdges > 0 && before.findingSupportEdges > 0, 'Finding is not linked to its supporting resource evidence: ' + JSON.stringify(before));
    assert(before.networkOk, JSON.stringify(before));
    assert(before.domGraphNodes > 0, JSON.stringify(before));
    const lastPageEvidence = await page.evaluate(() => {
      const scroll = document.querySelector('.beeui-chat-messages');
      const nav = document.querySelector('[data-chat-history-pagination]');
      return {
        visible: Boolean(nav && !nav.hidden && nav.getAttribute('aria-hidden') !== 'true'),
        messageCount: document.querySelectorAll('[data-chat-messages] > [data-message-id]').length,
        earlier: nav && Array.from(nav.querySelectorAll('a')).some(link => /Earlier|Раньше/.test(link.textContent)),
        earlierLinkCount: nav ? Array.from(nav.querySelectorAll('a[href]')).filter(link => new URL(link.href).searchParams.has('message_page')).length : 0,
        noScrollOverflow: Boolean(scroll && scroll.scrollHeight <= scroll.clientHeight),
      };
    });
    assert.equal(lastPageEvidence.visible, false, JSON.stringify(lastPageEvidence));
    assert.equal(lastPageEvidence.messageCount, 1, JSON.stringify(lastPageEvidence));
    assert.equal(lastPageEvidence.earlier, false, JSON.stringify(lastPageEvidence));
    assert(lastPageEvidence.earlierLinkCount > 0, JSON.stringify(lastPageEvidence));
    assert.equal(lastPageEvidence.noScrollOverflow, true, JSON.stringify(lastPageEvidence));
    const collected = await collectHistory();
    const history = collected.all;
    const checkpoints = history
      .map(item => ({ ...item, index: Number(item.text.match(/Browser history checkpoint ([0-9]+)/)?.[1]) }))
      .filter(item => Number.isInteger(item.index));
    assert.equal(checkpoints.length, 110, JSON.stringify({ checkpoints: checkpoints.length, visits: collected.visits, navigation: collected.navigationEvidence }));
    assert.deepEqual(checkpoints.map(item => item.index), Array.from({ length: 110 }, (_, index) => index));
    assert(history.some(item => item.text.includes('/my-account?id=carlos')));
    const latestHistoryHref = await page.locator('[data-chat-history-pagination] a').evaluateAll(links =>
      links.find(link => !new URL(link.href).searchParams.has('message_page'))?.getAttribute('href') || null
    );
    if (latestHistoryHref && new URL(page.url()).searchParams.has('message_page')) {
      await page.locator(`[data-chat-history-pagination] a[href="${latestHistoryHref}"]`).evaluate(link => link.click());
      await page.waitForFunction(() => !new URL(location.href).searchParams.has('message_page'));
    }
    const caseSyncRace = { controlsReads: 0, injectedConflicts: 0 };
    await page.route(url => {
      try {
        const requestUrl = new URL(url);
        return requestUrl.pathname === '/api/beescan/status' &&
          requestUrl.searchParams.get('canvas') === 'controls' &&
          requestUrl.searchParams.get('run_id') === caseId;
      } catch (_) { return false; }
    }, async route => {
      caseSyncRace.controlsReads += 1;
      if (caseSyncRace.injectedConflicts === 0) {
        caseSyncRace.injectedConflicts += 1;
        await route.fulfill({
          status: 409,
          contentType: 'application/json',
          body: JSON.stringify({ ok: false, error: { code: 'case_updating' } }),
        });
        return;
      }
      await route.continue();
    });
    await verifyOptimisticChat(
      'Browser UX check after a long history; discuss resource identifiers without values.',
      'Browser UX response.',
      null
    );
    assert.equal(caseSyncRace.injectedConflicts, 1);
    assert(caseSyncRace.controlsReads >= 2, JSON.stringify(caseSyncRace));
    assert(!/Action refused|Действие отклонено/.test(
      await page.locator('[data-chat-notice]').innerText().catch(() => '')
    ));
    const longHistoryChatState = await (await page.request.get(base + '/api/beescan/query-id-or-state')).json();
    assert.equal(longHistoryChatState.chat_diagnostics.browser_ux_prompt_present, true);
    await verifyOptimisticChat(
      'What is CSRF? Chat secret check password=CHAT-SECRET-CANARY-491',
      'Chat secret check',
      'CHAT-SECRET-CANARY-491'
    );
    await verifyOptimisticChat(
      'Credential pair check wiener:peter',
      'Credential pair check',
      'wiener:peter'
    );
    await verifyOptimisticChat(
      'Credential phrase check password is peter',
      'Credential phrase check',
      'peter'
    );
    await verifyOptimisticChat(
      'Cookie check Cookie: session=COOKIE-SECRET-CANARY-491',
      'Cookie check',
      'COOKIE-SECRET-CANARY-491'
    );
    await verifyOptimisticChat(
      'Bearer check Bearer BEARER-SECRET-CANARY-491',
      'Bearer check',
      'BEARER-SECRET-CANARY-491'
    );
    await verifyOptimisticChat(
      'Access token check access_token=TOKEN-SECRET-CANARY-491',
      'Access token check',
      'TOKEN-SECRET-CANARY-491'
    );
    const historyNav = page.locator('[data-chat-history-pagination]');
    const latestPageState = await (await page.request.get(base + '/api/beescan/query-id-or-state')).json();
    await page.waitForFunction(expectedIds => {
      const currentIds = Array.from(document.querySelectorAll('[data-chat-messages] [data-message-id]'))
        .map(node => node.dataset.messageId);
      return currentIds.length >= expectedIds.length &&
        new Set(currentIds).size === currentIds.length &&
        expectedIds.every((id, index) => currentIds[currentIds.length - expectedIds.length + index] === id);
    }, latestPageState.latest_page.messages.map(message => message.id));
    const scroll = page.locator('.beeui-chat-messages');
    const olderPage = historyNav.locator('a[href*="message_page="]').first();
    if (await olderPage.count()) await clickHistoryLink(olderPage);
    assert.notEqual(await currentHistoryPage(), null, 'The history race requires an older message page');
    let holdPageTabRequest = true;
    let resolvePageTabRequestSettled;
    const pageTabRequestGate = new Promise(resolve => { releasePageTabRequest = resolve; });
    const pageTabRequestStarted = page.waitForRequest(request => {
      try {
        const requestUrl = new URL(request.url());
        return requestUrl.pathname === '/beescan' &&
          requestUrl.searchParams.get('run_id') === caseId &&
          !requestUrl.searchParams.has('message_page');
      } catch (_) { return false; }
    }, { timeout: 10000 });
    const pageTabRequestSettled = new Promise(resolve => { resolvePageTabRequestSettled = resolve; });
    await page.route(url => {
      try {
        const requestUrl = new URL(url);
        return requestUrl.pathname === '/beescan' &&
          requestUrl.searchParams.get('run_id') === caseId &&
          !requestUrl.searchParams.has('message_page');
      } catch (_) { return false; }
    }, async route => {
      if (!holdPageTabRequest) return route.continue();
      holdPageTabRequest = false;
      try {
        await pageTabRequestGate;
        await route.continue();
      } catch (_) {
      } finally {
        resolvePageTabRequestSettled();
      }
    });
    await sendChatMessage('Browser UX check at bottom', async () => {
      await scroll.evaluate(node => { node.scrollTop = node.scrollHeight; });
      await page.waitForFunction(() => {
        const node = document.querySelector('.beeui-chat-messages');
        return node && node.scrollHeight - node.scrollTop - node.clientHeight < 80;
      });
    }, false);
    await page.waitForFunction(() => Array.from(document.querySelectorAll('[data-chat-messages] [data-message-id]'))
      .some(node => node.innerText.includes('Browser UX response.')));
    await pageTabRequestStarted;
    await scroll.evaluate(node => { node.scrollTop = node.scrollHeight; });
    await page.waitForFunction(() => {
      const node = document.querySelector('.beeui-chat-messages');
      return node && node.scrollHeight - node.scrollTop - node.clientHeight < 80;
    });
    const bottomMetrics = await scroll.evaluate(node => ({ top: node.scrollTop, height: node.scrollHeight, client: node.clientHeight }));
    assert(bottomMetrics.height - bottomMetrics.top - bottomMetrics.client < 80, JSON.stringify({ bottomMetrics }));
    assert.equal(await page.locator('[data-chat-new-messages]').isVisible(), false, 'Latest-page bottom showed a new-message notice');
    const earlierPageLink = page.locator('[data-chat-history-pagination] a[href*="message_page="]').first();
    await clickHistoryLink(earlierPageLink);
    assert(new URL(page.url()).searchParams.has('message_page'), page.url());
    const latestDuringPendingRequest = page.locator('[data-chat-history-pagination] a[href]:not([href*="message_page="])').first();
    await clickHistoryLink(latestDuringPendingRequest);
    assert.equal(await currentHistoryPage(), null);
    releasePageTabRequest();
    await pageTabRequestSettled;
    assert.equal(await currentHistoryPage(), null);
    await clickHistoryLink(earlierPageLink);
    assert.equal(await currentHistoryPage(), '0');
    await scroll.evaluate(node => {
      node.scrollTop = Math.max(48, Math.floor((node.scrollHeight - node.clientHeight) / 2));
    });
    await page.waitForFunction(() => {
      const node = document.querySelector('.beeui-chat-messages');
      return node && node.scrollTop >= 48 &&
        node.scrollHeight - node.scrollTop - node.clientHeight >= 48;
    });
    const priorIds = await page.locator('[data-chat-messages] [data-message-id]')
      .evaluateAll(nodes => nodes.map(node => node.dataset.messageId));
    await page.waitForTimeout(250);
    assert.deepEqual(
      await page.locator('[data-chat-messages] [data-message-id]')
        .evaluateAll(nodes => nodes.map(node => node.dataset.messageId)),
      priorIds,
      'History page changed after its visible viewport settled'
    );
    const priorHeights = await page.locator('[data-chat-messages] [data-message-id]')
      .evaluateAll(nodes => Object.fromEntries(nodes.map(node => [node.dataset.messageId, node.getBoundingClientRect().height])));
    const priorViewportAnchor = await scroll.evaluate(node => {
      const bounds = node.getBoundingClientRect();
      const anchor = Array.from(node.querySelectorAll('[data-message-id]')).find(message => {
        const rect = message.getBoundingClientRect();
        return rect.bottom > bounds.top + 1 && rect.top < bounds.bottom - 1;
      });
      return { id: anchor?.dataset.messageId, top: anchor ? anchor.getBoundingClientRect().top - bounds.top : null };
    });
    await sendChatMessage('Browser UX check while reading history', async () => {
      await scroll.evaluate(node => {
        node.scrollTop = Math.max(48, Math.floor((node.scrollHeight - node.clientHeight) / 2));
      });
      await page.waitForFunction(() => {
        const node = document.querySelector('.beeui-chat-messages');
        return node && node.scrollTop >= 48 &&
          node.scrollHeight - node.scrollTop - node.clientHeight >= 48;
      });
    }, false);
    try {
      await page.waitForFunction(() => !document.querySelector('[data-chat-new-messages]')?.hidden, null, { timeout: 10000 });
    } catch (error) {
      assert.fail(JSON.stringify(await page.evaluate(() => ({
        url: location.href,
        inputValid: document.querySelector('[data-chat-composer] textarea[name="message"]')?.checkValidity(),
        submitDisabled: document.querySelector('[data-chat-composer] button[type="submit"]')?.disabled,
        noticeHidden: document.querySelector('[data-chat-new-messages]')?.hidden,
        chatNoticePresent: Boolean(document.querySelector('[data-chat-notice]')?.textContent),
        pending: document.querySelectorAll('[data-chat-messages] [data-chat-pending]').length,
      }))));
    }
    await page.waitForTimeout(160);
    const retainedIds = await page.locator('[data-chat-messages] [data-message-id]')
      .evaluateAll(nodes => nodes.map(node => node.dataset.messageId));
    const retainedHeights = await page.locator('[data-chat-messages] [data-message-id]')
      .evaluateAll(nodes => Object.fromEntries(nodes.map(node => [node.dataset.messageId, node.getBoundingClientRect().height])));
    assert.deepEqual(retainedIds, priorIds, JSON.stringify({
      priorIds,
      retainedIds,
      retainedPage: await currentHistoryPage(),
      currentUrl: page.url(),
      newMessagesVisible: await page.locator('[data-chat-new-messages]').isVisible(),
    }));
    assert.equal(retainedIds.length, new Set(retainedIds).size, JSON.stringify(retainedIds));
    const retainedViewportAnchor = await scroll.evaluate((node, anchorId) => {
      const anchor = Array.from(node.querySelectorAll('[data-message-id]'))
        .find(message => message.dataset.messageId === anchorId);
      const bounds = node.getBoundingClientRect();
      return { id: anchor?.dataset.messageId, top: anchor ? anchor.getBoundingClientRect().top - bounds.top : null };
    }, priorViewportAnchor.id);
    assert.equal(retainedViewportAnchor.id, priorViewportAnchor.id, JSON.stringify({ priorViewportAnchor, retainedViewportAnchor }));
    assert(Math.abs(retainedViewportAnchor.top - priorViewportAnchor.top) < 2, JSON.stringify({ priorViewportAnchor, retainedViewportAnchor, heightChanges: Object.keys(priorHeights).filter(id => priorHeights[id] !== retainedHeights[id]).map(id => ({ id, before: priorHeights[id], after: retainedHeights[id] })) }));
    await page.reload();
    assert.equal(await currentHistoryPage(), '0');
    await page.waitForFunction(expectedIds => {
      const currentIds = Array.from(document.querySelectorAll('[data-chat-messages] [data-message-id]'))
        .map(node => node.dataset.messageId);
      return currentIds.length === expectedIds.length &&
        currentIds.every((id, index) => id === expectedIds[index]);
    }, priorIds);
    const latestHistoryLink = page.locator('[data-chat-history-pagination] a[href]:not([href*="message_page="])').first();
    await clickHistoryLink(latestHistoryLink);
    await page.waitForFunction(() => {
      const node = document.querySelector('.beeui-chat-messages');
      return node && node.scrollHeight - node.scrollTop - node.clientHeight < 80;
    });
    assert((await page.locator('[data-chat-messages]').innerText()).includes('Browser UX response.'));
    const latestAfterHistoryRead = await (await page.request.get(base + '/api/beescan/query-id-or-state')).json();
    const latestAfterHistoryIds = latestAfterHistoryRead.latest_page.messages.map(message => message.id);
    const visibleLatestIds = await page.locator('[data-chat-messages] [data-message-id]')
      .evaluateAll(nodes => nodes.map(node => node.dataset.messageId));
    assert.equal(visibleLatestIds.length, new Set(visibleLatestIds).size, JSON.stringify(visibleLatestIds));
    assert(visibleLatestIds.length >= latestAfterHistoryIds.length &&
      latestAfterHistoryIds.every((id, index) =>
        visibleLatestIds[visibleLatestIds.length - latestAfterHistoryIds.length + index] === id));
    const historyReadChatState = await (await page.request.get(base + '/api/beescan/query-id-or-state')).json();
    assert.equal(historyReadChatState.chat_diagnostics.history_read_prompt_present, true);
    const initialHtml = await page.content();
    assert(!initialHtml.includes('PORTSWIGGER-KEY-CANARY-CARLOS'));
    const revealState = await (await page.request.get(base + '/api/beescan/query-id-or-state')).json();
    await page.goto(base + '/beescan?run_id=' + encodeURIComponent(caseId) + '&tab=investigation&message_page=' + encodeURIComponent(String(revealState.reveal_page)));
    await page.waitForSelector('[data-chat-messages]');
    const reveal = page.locator('[data-chat-message-action]').filter({ hasText: /Reveal API key once|Получить API key один раз/ });
    assert.equal(await reveal.count(), 1, 'Protected one-time result action is unavailable: ' + JSON.stringify(await page.locator('[data-chat-message-action]').evaluateAll(nodes => nodes.map(node => /expired|ист[её]к/i.test(node.innerText) ? 'expired' : /used|использовано/i.test(node.innerText) ? 'used' : /reveal|получить/i.test(node.innerText) ? 'available' : 'other'))));
    const revealAction = JSON.parse(await reveal.getAttribute('data-chat-action'));
    assert.equal(revealAction.result_field, 'api_key');
    let revealRequest;
    const revealResponse = page.waitForResponse(response => {
      if (new URL(response.url()).pathname !== '/api/actions/execute') return false;
      try {
        const body = response.request().postDataJSON();
        if (body.action_id !== 'beescan_idor_result_reveal') return false;
        revealRequest = { body, headers: response.request().headers() };
        return true;
      } catch (_) { return false; }
    });
    await reveal.click();
    const oneTime = await revealResponse;
    assert.equal(oneTime.status(), 200);
    assert.equal(oneTime.headers()['cache-control'], 'no-store');
    const oneTimeEnvelope = await oneTime.json();
    assert.equal(oneTimeEnvelope.ok, true);
    assert.equal(oneTimeEnvelope.data?.api_key, 'PORTSWIGGER-KEY-CANARY-CARLOS');
    const revealOutputs = page.locator('section.beeui-one-time-result output');
    assert.equal(await revealOutputs.count(), 2);
    assert((await revealOutputs.allInnerTexts()).every(value => value.includes('PORTSWIGGER-KEY-CANARY-CARLOS')));
    assert((await page.locator('section.beeui-one-time-result p').filter({ hasText: /not saved|не сохраняется/i }).innerText()).match(/not saved|не сохраняется/i));
    const usedReveal = page.locator('[data-chat-message-action]').filter({ hasText: /One-time API key reveal used|Одноразовая выдача API key использована|API key displayed once · used|API key показан один раз · использовано/ });
    assert.equal(await usedReveal.count(), 1, 'Used one-time reveal state was not projected');
    assert.equal(await usedReveal.isDisabled(), true, 'One-time reveal action remained enabled after success');
    assert.match(await usedReveal.innerText(), /used|использовано/i);
    await page.waitForFunction(async () => {
      const chat = document.querySelector('[data-chat-composer]');
      if (!chat) return false;
      const composer = JSON.parse(chat.closest('[data-beeui-chat]').getAttribute('data-composer') || 'null');
      const response = await fetch('/api/beescan/query-id-or-state');
      if (!response.ok) return false;
      const state = await response.json();
      return composer?.args?.revision === String(state.revision);
    });
    assert(!/Case changed|Case is being updated|Состояние Case изменилось|Кейс изменился/.test(
      await page.locator('[data-chat-notice]').innerText().catch(() => '')
    ));
    const replay = await page.request.post(base + '/api/actions/execute', {
      headers: { 'X-CSRF-Token': revealRequest.headers['x-csrf-token'] },
      data: revealRequest.body,
    });
    assert.notEqual(replay.status(), 200, 'One-time result replay succeeded');
    assert(!JSON.stringify(await replay.json()).includes('PORTSWIGGER-KEY-CANARY-CARLOS'));
    assert.equal(replay.headers()['cache-control'], 'no-store');
    await page.locator('section.beeui-one-time-result button').last().click();
    await page.locator('section.beeui-one-time-result').waitFor({ state: 'detached' });
    assert.equal(await page.locator('section.beeui-one-time-result').count(), 0);
    assert.equal(await page.locator('section.beeui-one-time-result output').count(), 0);
    await page.reload();
    assert(!(await page.content()).includes('PORTSWIGGER-KEY-CANARY-CARLOS'));
    await page.goto(base + '/beescan?run_id=' + encodeURIComponent(caseId));
    await page.waitForSelector('[data-canvas-workspace]');
    await verifyOptimisticChat(
      'Browser UX check after a lost Chat response; confirm saved history without resending.',
      'Browser UX response.',
      null,
      true
    );
    const after = await inspect();
    assert(!(await page.content()).includes('PORTSWIGGER-KEY-CANARY-CARLOS'));
    assert.equal(after.workspaceCase, caseId, JSON.stringify(after));
    assert(after.messageCount >= before.messageCount + 4, JSON.stringify({ before, after }));
    assert.equal(after.stateRunCount, before.stateRunCount, 'Ordinary Chat messages must not start Runs');
    assert.equal(historyReadChatState.chat_diagnostics.history_read_prompt_present, true);
    assert.deepEqual(after.sessionStates, before.sessionStates, JSON.stringify({ before, after }));
    assert.equal(after.graphNodes, before.graphNodes, JSON.stringify({ before, after }));
    assert.equal(after.domGraphNodes, before.domGraphNodes, JSON.stringify({ before, after }));
    assert.equal(after.networkRows, before.networkRows, JSON.stringify({ before, after }));
    fs.writeFileSync(resultPath, JSON.stringify({ before, after, caseSyncRace }));
  } finally {
    if (releasePageTabRequest) releasePageTabRequest();
    await browser.close();
  }
})().catch(error => {
  console.error(error.stack || error);
  process.exit(1);
});
