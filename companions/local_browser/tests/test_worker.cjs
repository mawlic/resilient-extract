const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const worker = fs.readFileSync(path.join(__dirname, '..', 'browser_worker.js'), 'utf8');

// Legacy scenarios model the same authenticated partial cursor protocol as the
// production UI. The request handler intentionally never returns a made-up
// body: each card comes from explicit rendered evidence or a fixture JSON row.
function redditCursorFixture(flow) {
  const post = flow?.jsonResponse?.[0]?.data?.children?.[0]?.data;
  if (!post || (flow.jsonStatus === 403 && !flow.cursorDespiteJsonDenial)) return null;
  const route = '/svc/shreddit/more-comments/r/programming/t3_abc123';
  const fromJson = [];
  function walk(children) {
    for (const item of children || []) {
      if (item.kind === 't1' && item.data?.id && !/^t1_/.test(item.data.id)) {
        fromJson.push({id:item.data.id, parent_id:item.data.parent_id || 't3_abc123',
          author:item.data.author || '', body:item.data.body || ''});
        walk(item.data.replies?.data?.children);
      }
    }
  }
  walk(flow.jsonResponse?.[1]?.data?.children);
  const rendered = flow.evidence?.replies ?? fromJson;
  const initial = rendered.filter(x => x.id).map(x => ({id:'t1_'+x.id,
    parent_id:x.parent_id || 't3_abc123', author:x.author || '',
    body:/^\[(deleted|removed)\]$/.test(x.body || '') ? '' : (x.body || ''),
    state:/^\[(deleted|removed)\]$/.test(x.body || '') ? x.body.slice(1,-1) :
      /^\[(deleted|removed)\]$/.test(x.author || '') && !x.body ? x.author.slice(1,-1) : 'active'}));
  const initialIds = new Set(initial.map(x => x.id.slice(3)));
  const additions = fromJson.filter(x => !initialIds.has(x.id));
  const explicit = [flow.topOnClick, ...(Array.isArray(flow.uiOnClick) ? flow.uiOnClick : [flow.uiOnClick])]
    .filter(Boolean);
  for (const row of explicit) if (!initialIds.has(row.id) && !additions.some(x => x.id === row.id)) additions.push(row);
  const steps = flow.cursorSteps ?? additions.map(x => [x]);
  if (flow.topChain) while (steps.length < flow.topChain) steps.push([]);
  if (flow.batchedButtons) while (steps.length < flow.batchedButtons) steps.push([]);
  if (flow.scrollWaves && Array.isArray(flow.uiOnClick))
    for (let i = 0; i < flow.scrollWaves; i++) steps[i] = [flow.uiOnClick[i]];
  if (!steps.length) steps.push([]);
  return {route, initial, steps, post};
}

async function runWorker(query, rowSets, failingEngine = '', redirectTarget = 'https://developer.mozilla.org/en-US/docs/Web', action = 'search', replyFlow = null, searchFlow = null, resumeInput = null, optionsInput = null) {
  const started = [];
  const pages = [];
  const cursor = action === 'extract' && query.includes('reddit.com/r/programming/comments/abc123/')
    ? redditCursorFixture(replyFlow) : null;
  let disconnected = false;
  let elapsed = 0;
  class FixtureDate extends Date { static now() { return Date.now() + elapsed; } }
  let resolveOutput;
  const output = new Promise(resolve => { resolveOutput = resolve; });
  const context = {
    async cookies() {
      const cookies = replyFlow?.cookies ?? [{name: 'reddit_session'}, {name: 'token_v2'}];
      return replyFlow?.visited && replyFlow?.refreshOnVisit ? [...cookies, {name: 'token_v2'}] : cookies;
    },
    request: { async post(url, opts) {
      assert.equal(url, 'https://www.reddit.com' + cursor.route);
      assert.equal(opts.maxRedirects, 0);
      assert.equal(opts.form.csrf_token, 'fixture-csrf');
      cursor.posts = (cursor.posts || 0) + 1;
      replyFlow.partialPosts = cursor.posts;
      const index = Number(opts.form.cursor.replace(/^fixture-/, ''));
      const status = typeof replyFlow.partialStatus === 'function' ? replyFlow.partialStatus(index) : replyFlow.partialStatus;
      if (status) return {status: () => status,
        headers: () => ({'content-type': 'text/vnd.reddit.partial+html'}), text: async () => ''};
      return {status: () => 200,
        headers: () => ({'content-type': 'text/vnd.reddit.partial+html'}),
        text: async () => `fixture-partial-${index}`};
    }, async get(url, opts) {
      replyFlow.jsonRequests = (replyFlow.jsonRequests || 0) + 1;
      replyFlow.jsonUrl = url;
      assert.equal(opts.maxRedirects, 0);
      if (url.includes('/api/morechildren')) {
        replyFlow.moreRequests = (replyFlow.moreRequests || 0) + 1;
        (replyFlow.moreUrls ||= []).push(url);
        if (!replyFlow.moreResponse && !replyFlow.moreResponses) throw new Error('Morechildren fixture unavailable');
        return {status: () => replyFlow.moreStatus ?? 200,
          headers: () => ({'content-type': 'application/json'}),
          json: async () => replyFlow.moreResponses ? replyFlow.moreResponses[replyFlow.moreRequests - 1] : replyFlow.moreResponse};
      }
      if (!replyFlow.jsonResponse) throw new Error('JSON fixture unavailable');
      const sort = new URL(url).searchParams.get('sort');
      if (sort) (replyFlow.sortRequests ||= []).push(sort);
      return {
        status: () => sort ? (replyFlow.sortedStatus ?? 200) : (replyFlow.jsonStatus ?? 200),
        headers: () => ({'content-type': replyFlow.jsonContentType ?? 'application/json'}),
        json: async () => sort ? replyFlow.sortedResponses?.[sort] : replyFlow.jsonResponse,
      };
    } },
    async newCDPSession() { return {
      async send(method) { assert.equal(method, 'Target.getTargetInfo'); return { targetInfo: { targetId: '0123456789abcdef0123456789abcdef' } }; },
      async detach() {},
    }; },
    async newPage() {
      const page = {
        context() { return context; },
        closed: false, routed: false, engine: null, navigatedUrl: null, attempt: 0,
        handlers: {},
        on(event, handler) { this.handlers[event] = handler; },
        off(event, handler) { if (this.handlers[event] === handler) delete this.handlers[event]; },
        async route(_pattern, fn) { this.routed = typeof fn === 'function'; },
        async goto(url) {
          this.engine = url.includes('yandex') ? 'yandex' : 'google';
          this.navigatedUrl = url;
          if (action === 'extract' && replyFlow?.gotoError) throw new Error(replyFlow.gotoError);
          if (action === 'extract') {
            elapsed += replyFlow?.advanceClockOnNavigation ?? 0;
            if (replyFlow) replyFlow.visited = true;
            return { status: () => replyFlow?.status ?? 200 };
          }
          this.attempt = pages.filter(p => p !== this && p.engine === this.engine).length;
          started.push(this.engine);
          // Both navigations must start independently; serialized fallback deadlocks.
          const deadline = Date.now() + 150;
          while (started.length < 2 && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 5));
          if (started.length < 2) throw new Error('engine navigations did not start concurrently');
          if (this.engine === failingEngine) throw new Error('simulated navigation failure');
          if (searchFlow?.[this.engine]?.[this.attempt]?.gotoError)
            throw new Error(searchFlow[this.engine][this.attempt].gotoError);
          return { status: () => searchFlow?.[this.engine]?.[this.attempt]?.status ?? 200 };
        },
        async waitForTimeout() {
          if (replyFlow?.lateReplies && replyFlow.clicks) {
            replyFlow.waits = (replyFlow.waits || 0) + 1;
            if (replyFlow.waits >= 3) {
              replyFlow.evidence.replies.push(...replyFlow.lateReplies);
              replyFlow.lateReplies = null;
            }
          }
        },
        async waitForFunction(fn) {
          if (action === 'search') {
            this.readyWaits = (this.readyWaits || 0) + 1;
            if (searchFlow?.[this.engine]?.[this.attempt]?.shellOnly) {
              sandbox.document = {body: {innerText: 'Loading'}, querySelector(selector) {
                return selector.includes('#search') ? {} : null;
              }};
              this.prematureReady = Boolean(fn());
              delete sandbox.document;
            }
          } else if (replyFlow) replyFlow.readinessWaits = (replyFlow.readinessWaits || 0) + 1;
        },
        async title() {
          if (action === 'extract' && replyFlow?.titleNavigationError) {
            replyFlow.titleReads = (replyFlow.titleReads || 0) + 1;
            if (replyFlow.titleReads <= (replyFlow.titleFailures || 1))
              throw new Error('page.title: Execution context was destroyed, most likely because of a navigation');
          }
          return replyFlow?.title ?? searchFlow?.[this.engine]?.[this.attempt]?.title ?? 'Search results';
        },
        async waitForLoadState(state, options) {
          assert.equal(state, 'domcontentloaded');
          assert.ok(options.timeout <= 8000);
          replyFlow.loadWaits = (replyFlow.loadWaits || 0) + 1;
        },
        locator(selector) { return {
          getByRole: () => selector.startsWith('faceplate-partial') ? ({
            count: async () => replyFlow?.topButtons ?? 0,
            first: () => ({click: async () => {
              replyFlow.topClicks = (replyFlow.topClicks || 0) + 1;
              replyFlow.topButtons = replyFlow.topClicks < (replyFlow.topChain || 1) ? 1 : 0;
              replyFlow.body += '\nTop-level UI comment';
              replyFlow.evidence ||= {replies: [], commentCount: null};
              if (replyFlow.topOnClick) replyFlow.evidence.replies.push(replyFlow.topOnClick);
            }}),
          }) : ({
            count: async () => Number(Boolean(replyFlow?.targetParent && selector.includes(replyFlow.targetParent) && !replyFlow.targetedClicked)),
            first: () => ({click: async () => {
              replyFlow.targetedClicked = true;
              replyFlow.targetedClicks = (replyFlow.targetedClicks || 0) + 1;
              replyFlow.buttons = Math.max(0, replyFlow.buttons - 1);
              replyFlow.body += '\nTargeted UI reply';
              replyFlow.evidence ||= {replies: [], commentCount: null};
              replyFlow.evidence.replies.push(replyFlow.uiOnClick);
            }}),
          }),
          innerText: async () => {
            if (replyFlow) replyFlow.bodyReads = (replyFlow.bodyReads || 0) + 1;
            if (replyFlow?.bodyLayoutTimeout && selector === 'body')
              throw new Error('locator.innerText: Timeout 10000ms exceeded');
            return replyFlow?.body ?? searchFlow?.[this.engine]?.[this.attempt]?.body ?? (action === 'extract' ? 'Visible full text' : 'Organic search results');
          },
          evaluate: async () => {
            if (replyFlow?.bodyLocatorTimeout) throw new Error('locator.evaluate: Timeout 10000ms exceeded');
            return (replyFlow?.body ?? '').slice(0, 2000);
          },
          count: async () => {
            if (selector.includes('Open inbox')) return replyFlow?.signedInIndicator ? 1 : 0;
            const key = /recaptcha/.test(selector) ? 'captcha' : /one-time-code/.test(selector) ? 'otp'
              : /type="password"/.test(selector) ? 'password' : 'identifier';
            return replyFlow?.controls?.[key] ?? searchFlow?.[this.engine]?.[this.attempt]?.controls?.[key] ?? 0;
          },
          nth: (_index) => ({ isVisible: async () => {
            const key = /recaptcha/.test(selector) ? 'captcha' : /one-time-code/.test(selector) ? 'otp'
              : /type="password"/.test(selector) ? 'password' : 'identifier';
            return replyFlow?.visible?.[key] ?? searchFlow?.[this.engine]?.[this.attempt]?.visible?.[key] ?? true;
          } }),
        }; },
        getByRole(role, opts) {
          assert.equal(role, 'button');
          assert.match(String(opts.name), /more/);
          if (cursor) return {count: async () => replyFlow.cursorClick === false ? 0 : 1,
            first: () => ({click: async () => {
              if (replyFlow.redirect) page.redirected = true;
              page.handlers.request?.({method: () => 'POST',
                url: () => 'https://www.reddit.com' + cursor.route,
                postData: () => 'csrf_token=fixture-csrf&cursor=fixture-0',
                headers: () => ({'x-reddit-client-version': 'fixture'})});
            }})};
          return {
            count: async () => replyFlow.buttons,
            first: () => ({click: async () => {
              replyFlow.clicks = (replyFlow.clicks || 0) + 1;
              (replyFlow.clickedIndices ||= []).push(0);
              if (!replyFlow.stalled && !replyFlow.uiBlockedIndices?.includes(0)) {
                replyFlow.buttons = Math.max(0, replyFlow.buttons - 1);
                replyFlow.body += '\nA newly expanded reply';
                if (replyFlow.uiOnClick) {
                  replyFlow.evidence ||= {replies: [], commentCount: null};
                  const next = Array.isArray(replyFlow.uiOnClick)
                    ? replyFlow.uiOnClick.shift() : replyFlow.uiOnClick;
                  if (next) replyFlow.evidence.replies.push(next);
                }
              }
              if (replyFlow.redirect) page.redirected = true;
            }}),
            nth: index => ({click: async () => {
              replyFlow.clicks = (replyFlow.clicks || 0) + 1;
              (replyFlow.clickedIndices ||= []).push(index);
              if (!replyFlow.stalled && !replyFlow.uiBlockedIndices?.includes(index)) {
                replyFlow.buttons = Math.max(0, replyFlow.buttons - 1);
                replyFlow.body += '\nA newly expanded reply';
                if (replyFlow.uiOnClick) {
                  replyFlow.evidence ||= {replies: [], commentCount: null};
                  const next = Array.isArray(replyFlow.uiOnClick)
                    ? replyFlow.uiOnClick.shift() : replyFlow.uiOnClick;
                  if (next) replyFlow.evidence.replies.push(next);
                }
              }
              if (replyFlow.redirect) page.redirected = true;
            }}),
          };
        },
        request: { async get(url, opts) {
          assert.equal(opts.maxRedirects, 0);
          assert.ok(opts.timeout <= 5000);
          return {status: () => 302, headers: () => ({location: redirectTarget})};
        }, async head(url, opts) {
          assert.equal(url, query);
          assert.equal(opts.maxRedirects, 0);
          assert.ok(opts.timeout <= 7000);
          return {status: () => replyFlow.headStatus};
        } },
        url() { return this.redirected ? 'https://www.reddit.com/login' : (action === 'extract' ? (replyFlow?.canonicalUrl ?? query) : (searchFlow?.[this.engine]?.[this.attempt]?.url ?? 'https://search.example.org/')); },
        async evaluate(fn, arg) {
          if (action === 'extract' && fn.name === 'readRedditShell') {
            if (replyFlow?.emptyShellReads > 0) { replyFlow.emptyShellReads--; return null; }
            if (replyFlow?.shellReadTimeout) throw new Error('page.evaluate: Timeout reading Reddit shell');
            if (replyFlow?.shellReadNavigationRace || replyFlow?.shellReadTransientError) {
              replyFlow.shellReads = (replyFlow.shellReads || 0) + 1;
              if (replyFlow.shellReads === 1)
                throw new Error(replyFlow.shellReadTransientError || 'page.evaluate: Execution context was destroyed, most likely because of a navigation');
            }
            return (replyFlow?.body ?? '').slice(0, 2000);
          }
          if (cursor && String(fn).includes('faceplate-partial[src][method="post"]')) {
            const index = typeof arg === 'string' && arg.startsWith('fixture-partial-')
              ? Number(arg.slice('fixture-partial-'.length)) : -1;
            const rows = index < 0 ? cursor.initial : (cursor.steps[index] || []).map(x => ({
              id:'t1_'+x.id, parent_id:x.parent_id || 't3_abc123', author:x.author || '',
              body:/^\[(deleted|removed)\]$/.test(x.body || '') ? '' : (x.body || ''),
              state:/^\[(deleted|removed)\]$/.test(x.body || '') ? x.body.slice(1,-1) : 'active'}));
            if (index < 0 && replyFlow.evidence?.domIds) for (const id of replyFlow.evidence.domIds) {
              if (!rows.some(row => row.id === 't1_' + id)) rows.push({id:'t1_'+id,
                parent_id:'t3_abc123', author:'', body:'', state:'active'});
            }
            const next = index + 1;
            const partials = index < 0 && replyFlow.cursorBranches ?
              cursor.steps.map((_, i) => ({src:cursor.route,cursor:`fixture-${i}`})) :
              next < cursor.steps.length ? [{src:cursor.route,cursor:`fixture-${next}`}]: [];
            if (index < 0 && !partials.length) partials.push({src:cursor.route,cursor:'fixture-0'});
            if (replyFlow.evidence?.pendingLoaders && index >= cursor.steps.length - 1)
              partials.push({src:cursor.route,cursor:'',actionable:true});
            if (index === 0) elapsed += replyFlow.advanceClockOnFirstPartial ?? 0;
            return {comments: rows, partials};
          }
          if (action === 'extract' && String(fn).includes('window.scrollTo(0, document.body.scrollHeight)')) {
            replyFlow.scrolls = (replyFlow.scrolls || 0) + 1;
            if (replyFlow.scrollButtons && replyFlow.scrolls === 1) replyFlow.buttons = replyFlow.scrollButtons;
            if (replyFlow.scrollWaves && replyFlow.scrolls <= replyFlow.scrollWaves) replyFlow.buttons = 1;
            return null;
          }
          if (action === 'extract' && String(fn).includes('shreddit-comment[thingid] button') &&
              String(fn).includes('button.click()')) {
            const n = Math.min(replyFlow?.batchedButtons ?? 0, 8);
            replyFlow.batchedButtons -= n;
            replyFlow.batchedClicks = (replyFlow.batchedClicks || 0) + n;
            if (n) replyFlow.body += '\nA batched reply '.repeat(n);
            return n;
          }
          if (action === 'extract' && String(fn).includes('shreddit-comment[thingid]') && String(fn).includes('document.body?.textContent'))
            return replyFlow?.body?.length ?? 0;
          if (action === 'extract' && replyFlow?.blogDocument && String(fn).includes('articleBody')) {
            sandbox.document = replyFlow.blogDocument;
            try { return fn(); } finally { delete sandbox.document; }
          }
          if (action === 'extract' && String(fn).includes('articleBody')) return replyFlow?.article ?? null;
          if (action === 'search' && String(fn).includes('#search .MjjYud')) return Boolean(searchFlow?.[this.engine]?.[this.attempt]?.resultContainer);
          return action === 'extract' ? (replyFlow?.evidence ?? { replies: [], commentCount: null }) : (searchFlow?.[this.engine]?.[this.attempt]?.rows ?? rowSets[this.engine] ?? []);
        },
        async close() { this.closed = true; },
      };
      pages.push(page);
      return page;
    },
  };
  const browser = { contexts: () => [context], async close() { disconnected = true; } };
  const fakeProcess = {
    argv: ['node', 'browser_worker.js', action, query, ...(resumeInput ? ['resume'] : optionsInput ? ['options'] : [])], exitCode: 0,
    env: { HERMES_WEB_TAB_LEASE: '/private/worker-lease', HERMES_BROWSER_ACCOUNT_EMAIL: 'assistant@example.invalid' },
    stdout: { write(value) { resolveOutput(JSON.parse(value)); } },
    stderr: { write() {} },
  };
  const fakeModule = { exports: {} };
  function sandboxRequire(name) {
    if (name === 'playwright' || name.includes('node_modules/playwright')) return { chromium: { connectOverCDP: async () => {
      if (replyFlow?.attachError) throw new Error(replyFlow.attachError);
      return browser;
    } } };
    if (name === 'node:fs') return { appendFileSync(lease, id, opts) {
      assert.equal(lease, '/private/worker-lease');
      assert.match(id, /^[0-9a-f]{32}\n$/);
      assert.equal(opts.encoding, 'ascii');
    }, readFileSync(fd) { assert.equal(fd, 0); return JSON.stringify(resumeInput ?? optionsInput); } };
    if (name === 'node:dns') return { promises: { lookup: async () => [{ address: '93.184.215.14' }] } };
    return require(name);
  }
  sandboxRequire.main = fakeModule;
  const sandbox = { require: sandboxRequire, module: fakeModule, process: fakeProcess, URL, URLSearchParams, Date: FixtureDate, setTimeout, clearTimeout };
  vm.runInNewContext(worker, sandbox, { filename: 'browser_worker.js' });
  const result = await Promise.race([
    output,
    new Promise((_, reject) => setTimeout(() => reject(new Error('engine navigations did not start concurrently')), 1000)),
  ]);
  // Allow finally to close the pages and disconnect after writing JSON.
  await new Promise(resolve => setTimeout(resolve, 0));
  return { result, pages, started, disconnected, exitCode: fakeProcess.exitCode };
}

test('both engines navigate in independent tabs, return tagged organic URLs and close', async () => {
  const { result, pages, started, disconnected } = await runWorker('новости', {
    yandex: [
      { url: 'https://yandex.kz/an/count/123', title: 'Advertisement' },
      { url: 'https://example.org/news', title: 'News', snippet: 'Today' },
    ],
    google: [{ url: 'https://example.org/world', title: 'World', snippet: 'Here' }],
  });
  assert.deepEqual(started.sort(), ['google', 'yandex']);
  assert.equal(pages.length, 2);
  assert.ok(pages.every(p => p.routed && p.closed));
  assert.equal(disconnected, true);
  assert.deepEqual(JSON.parse(JSON.stringify(result.results)), [
    { url: 'https://example.org/news', title: 'News', snippet: 'Today', engine: 'yandex' },
    { url: 'https://example.org/world', title: 'World', snippet: 'Here', engine: 'google' },
  ]);
});

test('two in-flight CDP target losses trigger one bounded provider recovery instead of empty search', async () => {
  const {result} = await runWorker('official docs', {}, '', '', 'search', null, {
    yandex: [{gotoError: 'page.goto: Target closed at https://yandex.kz/search/?secret=do-not-log'}],
    google: [{gotoError: 'page.goto: Target closed at https://www.google.com/search/?secret=do-not-log'}],
  });
  assert.equal(result.error_code, 'cdp_unavailable');
  assert.equal(result.engine_status.yandex, 'cdp_unavailable');
  assert.equal(result.engine_status.google, 'cdp_unavailable');
  assert.equal(JSON.stringify(result).includes('do-not-log'), false);
});

test('one failed engine does not suppress healthy engine', async () => {
  const { result, pages } = await runWorker('news', {
    google: [{ url: 'https://example.org/ok', title: 'OK', snippet: '' }],
  }, 'yandex');
  assert.equal(result.results.length, 1);
  assert.equal(result.results[0].engine, 'google');
  assert.ok(pages.every(p => p.closed));
});

test('Google opaque goto link is resolved to public destination, not returned as result', async () => {
  const { result } = await runWorker('news', {
    google: [{ url: 'https://www.google.com/goto?url=opaque', title: 'MDN', snippet: '' }],
  }, 'yandex');
  assert.equal(result.results.length, 1);
  assert.equal(result.results[0].url, 'https://developer.mozilla.org/en-US/docs/Web');
});

test('Google goto redirect to another tracking URL is discarded', async () => {
  const { result } = await runWorker('news', {
    google: [{ url: 'https://www.google.com/goto?url=opaque', title: 'Ad' }],
  }, 'yandex', 'https://www.google.com/goto?url=other');
  assert.deepEqual(JSON.parse(JSON.stringify(result.results)), []);
});

test('internal SERP and Yandex ad URLs cannot masquerade as organic results', async () => {
  const { result } = await runWorker('news', {
    yandex: [
      { url: 'https://yandex.com/an/count/abc', title: 'Ad' },
      { url: 'https://yandex.kz/search/?text=other', title: 'Related searches' },
      { url: 'https://example.org/real', title: 'Real source' },
    ],
    google: [
      { url: 'https://www.google.com/search?q=related', title: 'Related searches' },
      { url: 'https://example.net/real', title: 'Other source' },
    ],
  });
  assert.deepEqual(result.results.map(r => r.url), ['https://example.org/real', 'https://example.net/real']);
});

test('Yandex searches the reachable Kazakhstan endpoint rather than challenged ru endpoint', async () => {
  const { pages } = await runWorker('новости', { yandex: [], google: [] });
  assert.ok(pages.some(page => page.navigatedUrl === 'https://yandex.kz/search/?text=' + encodeURIComponent('новости')));
});

test('SERP waits for meaningful organic or explicit no-match state before parsing', async () => {
  const flow = {
    yandex: [{rows: [{url: 'https://example.org/one', title: 'One'}]}],
    google: [{rows: [{url: 'https://example.org/two', title: 'Two'}]}],
  };
  const {result, pages} = await runWorker('news', {}, '', '', 'search', null, flow);
  assert.equal(result.results.length, 2);
  assert.ok(pages.every(p => p.readyWaits === 1));
});

test('an empty Google search container is not a ready SERP', async () => {
  const {pages} = await runWorker('news', {}, '', '', 'search', null, {
    google: [{shellOnly: true, body: 'Loading'}],
    yandex: [{body: 'Nothing found'}],
  });
  const google = pages.find(p => p.engine === 'google');
  assert.equal(google.readyWaits, 1);
  assert.equal(google.prematureReady, false);
});

test('a result container with no parsed organic rows is parser_gap, not a genuine no-match', async () => {
  const {result} = await runWorker('news', {}, '', '', 'search', null, {
    yandex: [{body: 'Web results available', resultContainer: true}],
    google: [{body: 'Your search did not match any documents.'}],
  });
  assert.equal(result.engine_status.yandex, 'parser_gap');
  assert.equal(result.engine_status.google, 'no-match');
});

test('Google explicit no-results wording is no-match and a site-path retry is bounded', async () => {
  const query = 'rare phrase site:docs.example.org/deep/path';
  const {result, pages} = await runWorker(query, {}, '', '', 'search', null, {
    yandex: [{body: 'Nothing useful', resultContainer: true}],
    google: [{body: 'No results found for rare phrase'}, {body: 'No results found for rare phrase'}],
  });
  assert.equal(result.engine_status.yandex, 'parser_gap');
  assert.equal(result.engine_status.google, 'no-match');
  assert.equal(pages.filter(p => p.engine === 'google').length, 2);
  assert.equal(pages.filter(p => p.engine === 'yandex').length, 1);
  assert.equal(result.searched_query, 'rare phrase site:docs.example.org');
});

test('two legitimate no-match pages are not reported as browser challenges', async () => {
  const { result } = await runWorker('site:docs.python.org/3.14/whatsnew/ Python 3.14', {}, '', '', 'search', null, {
    yandex: [{ title: 'Яндекс: ничего не найдено', body: 'По вашему запросу ничего не нашлось' }],
    google: [{ title: 'Google Search', body: 'Your search - Python 3.14 - did not match any documents.' }],
  });
  assert.deepEqual(JSON.parse(JSON.stringify(result.results)), []);
  assert.notEqual(result.challenge, true);
});

test('one bounded domain-preserving variation recovers exact site-path no-match', async () => {
  const query = "Python 3.14 what's new official documentation site:docs.python.org/3.14/whatsnew/";
  const flow = {
    yandex: [{ title: 'Яндекс: ничего не найдено', body: 'По вашему запросу ничего не нашлось' },
             { rows: [] }],
    google: [{ title: 'Google Search', body: 'Your search did not match any documents.' },
             { rows: [{ url: 'https://docs.python.org/3.14/whatsnew/3.14.html', title: "What's New in Python 3.14" }] }],
  };
  const { result, pages } = await runWorker(query, {}, '', '', 'search', null, flow);
  assert.equal(pages.length, 4);
  assert.ok(pages.every(p => p.closed));
  assert.deepEqual(pages.filter(p => p.attempt === 1).map(p => new URL(p.navigatedUrl).searchParams.get(p.engine === 'google' ? 'q' : 'text')).sort(),
    ["Python 3.14 what's new official documentation site:docs.python.org", "Python 3.14 what's new official documentation site:docs.python.org"]);
  assert.equal(result.results[0].engine, 'google');
  assert.equal(result.results[0].url, 'https://docs.python.org/3.14/whatsnew/3.14.html');
  assert.equal(result.searched_query, "Python 3.14 what's new official documentation site:docs.python.org");
});

test('a challenged engine is not retried; the healthy no-match engine can recover alone', async () => {
  const query = 'официальная документация Python 3.14 whatsnew site:docs.python.org/3.14/whatsnew/';
  const { result, pages } = await runWorker(query, {}, '', '', 'search', null, {
    yandex: [{ title: 'Яндекс: ничего не найдено', body: 'По вашему запросу ничего не нашлось' },
             { rows: [{ url: 'https://docs.python.org/3.14/whatsnew/3.14.html', title: 'Python docs' }] }],
    google: [{ title: 'Verify you are human', body: 'Checking your browser' }],
  });
  assert.equal(pages.filter(p => p.engine === 'google').length, 1);
  assert.equal(pages.filter(p => p.engine === 'yandex').length, 2);
  assert.equal(result.results[0].engine, 'yandex');
  assert.notEqual(result.challenge, true);
});

test('recovery challenge after a no-match remains an honest challenge', async () => {
  const { result, pages } = await runWorker('Python site:docs.python.org/3.14/whatsnew/', {}, '', '', 'search', null, {
    yandex: [{ body: 'По вашему запросу ничего не нашлось' },
             { title: 'Verify you are human' }],
    google: [{ body: 'Your search did not match any documents.' },
             { title: 'Checking your browser' }],
  });
  assert.equal(pages.length, 4);
  assert.deepEqual(JSON.parse(JSON.stringify(result.results)), []);
  assert.equal(result.challenge, true);
});

test('challenge on one engine cannot hide an organic result from the other', async () => {
  const { result, pages } = await runWorker('news', {}, '', '', 'search', null, {
    yandex: [{ title: 'Verify you are human' }],
    google: [{ rows: [{ url: 'https://example.org/news', title: 'News' }] }],
  });
  assert.equal(pages.length, 2);
  assert.equal(result.results[0].engine, 'google');
  assert.deepEqual(JSON.parse(JSON.stringify(result.engine_status)), { yandex: 'challenge', google: 'ok' });
  assert.notEqual(result.challenge, true);
});

test('two challenged engines fail honestly without variation or results', async () => {
  const { result, pages } = await runWorker('site:docs.python.org/3.14/whatsnew/ Python', {}, '', '', 'search', null, {
    yandex: [{ title: 'Verify you are human' }],
    google: [{ title: 'Checking your browser' }],
  });
  assert.equal(pages.length, 2);
  assert.deepEqual(JSON.parse(JSON.stringify(result.results)), []);
  assert.equal(result.challenge, true);
});

test('Reddit title read recovers once after same-thread client navigation', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible body',
    titleNavigationError: true, evidence: {commentCount: 1, replies: [
      {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible body'}]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible body'}}]}},
    ]};
  const {result, pages} = await runWorker('https://www.reddit.com/r/programming/comments/abc123/story/',
    {}, '', '', 'extract', flow);
  assert.equal(result.coverage, 'full', JSON.stringify({result, titleReads: flow.titleReads, loadWaits: flow.loadWaits}));
  assert.equal(flow.titleReads, 2);
  assert.equal(flow.loadWaits, 1);
  assert.equal(pages.length, 1);
  assert.ok(pages[0].closed);
});

test('Reddit title recovery refuses navigation to a different thread', async () => {
  const flow = {titleNavigationError: true,
    canonicalUrl: 'https://www.reddit.com/r/programming/comments/other/story/'};
  const {result} = await runWorker('https://www.reddit.com/r/programming/comments/abc123/story/',
    {}, '', '', 'extract', flow);
  assert.equal(result.error_code, 'navigation_error');
  assert.equal(flow.titleReads, 1);
});

test('Reddit title recovery handles two sequential same-thread navigation races', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible body',
    titleNavigationError: true, titleFailures: 2,
    evidence: {commentCount: 1, replies: [
      {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible body'}]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible body'}}]}},
    ]};
  const {result} = await runWorker('https://www.reddit.com/r/programming/comments/abc123/story/',
    {}, '', '', 'extract', flow);
  assert.equal(result.coverage, 'full');
  assert.equal(flow.titleReads, 3);
  assert.equal(flow.loadWaits, 2);
});

test('Reddit title recovery stops after two retries with typed navigation error', async () => {
  const flow = {titleNavigationError: true, titleFailures: 3};
  const {result} = await runWorker('https://www.reddit.com/r/programming/comments/abc123/story/',
    {}, '', '', 'extract', flow);
  assert.equal(result.error_code, 'navigation_error');
  assert.equal(flow.titleReads, 3);
  assert.equal(flow.loadWaits, 2);
});

test('extraction keeps one tab and visible-text return shape', async () => {
  const { result, pages, disconnected } = await runWorker('https://example.org/page', {}, '', '', 'extract');
  assert.equal(pages.length, 1);
  assert.ok(pages[0].closed && pages[0].routed && disconnected);
  assert.deepEqual(JSON.parse(JSON.stringify(result)), {
    url: 'https://example.org/page', final_url: 'https://example.org/page',
    title: 'Search results', content: 'Visible full text', coverage: 'unverified',
  });
});

test('ordinary page remains unverified while a ready bounded article with matching heading has full coverage', async () => {
  const plain = await runWorker('https://example.org/page', {}, '', '', 'extract', {title: 'Story', body: 'A'.repeat(800)});
  assert.equal(plain.result.coverage, 'unverified');
  const flow = {title: 'Story | Example', body: 'Story\n' + 'A'.repeat(800) + ' END',
    article: {heading: 'Story', length: 800, beginning: 'A'.repeat(30), ending: 'END', paginated: false, expandable: false}};
  const {result} = await runWorker('https://example.org/story', {}, '', '', 'extract', flow);
  assert.equal(flow.readinessWaits, 1);
  assert.equal(result.coverage, 'full');
});

test('schema.org BlogPosting headline beats unrelated site h1 for article identity', async () => {
  const heading = 'Introducing the Elephant-Goldfish Model plugin';
  const articleText = 'Beginning of the article. ' + 'body '.repeat(100) + 'ARTICLE_END';
  const article = {innerText: articleText,
    querySelector: () => null, closest: () => schema};
  const schema = {querySelector: selector => selector.includes('headline') ? {innerText: heading} : null};
  const siteHeading = {innerText: 'opensource.google.com'};
  const blogDocument = {
    querySelector: selector => selector.includes('articleBody') ? article :
      selector === 'h1' ? siteHeading : null,
    querySelectorAll: () => [],
  };
  const flow = {title: heading + ' | Google Open Source Blog',
    body: heading + '\n' + articleText, blogDocument};
  const {result} = await runWorker('https://example.org/blog/post', {}, '', '', 'extract', flow);
  assert.equal(result.coverage, 'full');
});

test('CFTC release with a number h1 and a second matching headline is certified full', async () => {
  const heading = 'CFTC Files Lawsuit Against Arkansas';
  const articleText = 'Release Number 9325-26\n' + heading + '\n' +
    'WASHINGTON — ' + 'A complete paragraph. '.repeat(30) + '\n-CFTC-';
  const article = {
    innerText: articleText,
    querySelector: selector => selector === 'h1' ? {innerText: 'Release Number 9325-26'} : null,
    querySelectorAll: selector => selector === 'h1' ?
      [{innerText: 'Release Number 9325-26'}, {innerText: heading}] : [],
    closest: () => null,
  };
  const blogDocument = {
    title: heading + ' | CFTC',
    querySelector: selector => selector.includes('article') ? article : null,
    querySelectorAll: selector => selector.includes('article') ? [article] : [],
  };
  const {result} = await runWorker('https://www.cftc.gov/PressRoom/PressReleases/9325-26',
    {}, '', '', 'extract', {title: blogDocument.title, body: articleText, blogDocument});
  assert.equal(result.coverage, 'full');
  assert.match(result.content, /-CFTC-$/);
});

test('SEC press release without an article tag certifies its bounded news body', async () => {
  const heading = 'SEC Proposes Executive and Director Compensation Disclosure Reforms';
  const articleText = 'The Securities and Exchange Commission today proposed rule amendments. ' +
    'Details of the proposal. '.repeat(25) + '\nThe public comment period will remain open for 60 days.';
  const newsRoot = {querySelector: selector => selector === 'h1' ? {innerText: heading} : null};
  const newsBody = {
    innerText: articleText,
    querySelector: () => null,
    closest: selector => selector === '.node--type-news' ? newsRoot : null,
  };
  const blogDocument = {
    title: 'SEC.gov | ' + heading,
    querySelector: selector => selector.includes('.node--type-news .field--name-body') ? newsBody : null,
    querySelectorAll: selector => selector.includes('.node--type-news .field--name-body') ? [newsBody] : [],
  };
  const {result} = await runWorker('https://www.sec.gov/newsroom/press-releases/2026-114-news',
    {}, '', '', 'extract', {title: blogDocument.title,
      body: heading + '\n' + articleText, blogDocument});
  assert.equal(result.coverage, 'full');
  assert.match(result.content, /public comment period will remain open for 60 days\.$/);
});

test('article evidence skips sidebar articles and covers the matching story with its discussion', async () => {
  const heading = 'Anthropic Bans AI Game Clones and Reverse Engineering With Claude';
  const articleText = 'Article opening. ' + 'Details '.repeat(70) +
    '17 Comments\n#1 Alice\nFirst reply\n#2 Bob\nSecond reply\nARTICLE_END';
  const sidebar = {innerText: 'Sidebar item '.repeat(70),
    querySelector: selector => selector.includes('h1') ? {innerText: 'LatestGPU Drivers'} : null,
    closest: () => null};
  const story = {innerText: articleText,
    querySelector: selector => selector.includes('h1') ? {innerText: heading} : null,
    closest: () => null};
  const blogDocument = {title: heading + ' | TechPowerUp',
    querySelector: selector => selector.includes('article') ? sidebar : null,
    querySelectorAll: selector => selector.includes('article') ? [sidebar, story] : [],
  };
  const flow = {title: blogDocument.title, body: heading + '\n' + articleText,
    blogDocument};
  const {result} = await runWorker('https://example.org/news/story', {}, '', '', 'extract', flow);
  assert.equal(result.coverage, 'full');
  assert.match(result.content, /First reply/);
});

test('article with pagination or collapsed content cannot be attested as full', async () => {
  for (const flag of ['paginated', 'expandable']) {
    const flow = {title: 'Story', body: 'Story\n' + 'A'.repeat(800) + ' END',
      article: {heading: 'Story', length: 800, beginning: 'A'.repeat(30), ending: 'END', [flag]: true}};
    const {result} = await runWorker('https://example.org/story', {}, '', '', 'extract', flow);
    assert.equal(result.coverage, 'partial');
  }
});

test('public page beyond worker limit exposes a bounded first segment and declared total', async () => {
  const url = 'https://example.org/large-report';
  const body = 'P'.repeat(500000) + ' NEEDLE ' + 'Q'.repeat(4000) + ' PUBLIC_END';
  const first = await runWorker(url, {}, '', '', 'extract', {body});
  assert.equal(first.result.content.length, 400000);
  assert.equal(first.result.content_offset, 0);
  assert.equal(first.result.content_total_chars, body.length);
  assert.equal(first.result.next_text_url, undefined);
  assert.equal(first.result.coverage, 'unverified');
});

test('public article body beyond 40k reaches the worker suffix without an unlimited transfer', async () => {
  const body = 'A'.repeat(44000) + ' ARTICLE_END';
  const {result} = await runWorker('https://example.org/story', {}, '', '', 'extract', {body});
  assert.match(result.content, /ARTICLE_END$/);
  assert.ok(result.content.length <= 500000);
});

test('HTTP 400 /showcaptcha with no visible challenge is not an actionable CAPTCHA', async () => {
  const { result } = await runWorker('погода', { yandex: [], google: [{ url: 'https://example.org/forecast', title: 'Forecast' }] }, '', '', 'search', null, {
    yandex: [{ status: 400, url: 'https://yandex.kz/showcaptcha', title: '400', body: 'Yandex 400 Bad Request' }],
  });
  assert.equal(result.engine_status.yandex, 'error');
  assert.equal(result.engine_human_action, undefined);
  assert.equal(result.results[0].engine, 'google');
});

test('search with a visible CAPTCHA signals an actionable human intervention', async () => {
  const { result } = await runWorker('погода', { yandex: [], google: [{ url: 'https://example.org/forecast', title: 'Forecast' }] }, '', '', 'search', null, {
    yandex: [{ status: 403, url: 'https://yandex.kz/showcaptcha', title: 'Verify you are human', body: 'Complete CAPTCHA', controls: { captcha: 1 } }],
  });
  assert.equal(result.engine_status.yandex, 'challenge');
  assert.equal(result.engine_human_action.yandex, 'captcha');
  assert.equal(result.results[0].engine, 'google');
});

test('explicit CAPTCHA form returns a typed human action and closes its tab', async () => {
  const flow = { title: 'Verify you are human', body: 'Please complete the CAPTCHA',
    controls: { captcha: 1 } };
  const { result, pages } = await runWorker('https://www.ozon.ru/product/123', {}, '', '', 'extract', flow);
  assert.equal(result.human_action, 'captcha');
  assert.match(result.error, /challenge/i);
  assert.ok(pages[0].closed);
});

test('login form and one-time-code shell emit separate typed human actions', async () => {
  const login = await runWorker('https://passport.yandex.ru/auth', {}, '', '', 'extract', {
    title: 'Вход в аккаунт', body: 'Вход\nУкажите телефон', controls: { identifier: 1 },
  });
  assert.equal(login.result.human_action, 'login_required');
  const code = await runWorker('https://market.yandex.ru/', {}, '', '', 'extract', {
    title: 'Подтвердите вход', body: 'Введите код подтверждения', controls: { otp: 1 },
  });
  assert.equal(code.result.human_action, 'verification_required');
});

test('captcha label and Russian Войти form are actionable without an English challenge title', async () => {
  const captcha = await runWorker('https://www.avito.ru/item/123', {}, '', '', 'extract', {
    title: 'CAPTCHA', body: 'Введите символы с картинки', controls: { captcha: 1 },
  });
  assert.equal(captcha.result.human_action, 'captcha');
  const login = await runWorker('https://market.yandex.ru/login', {}, '', '', 'extract', {
    title: 'Войти', body: 'Телефон', controls: { identifier: 1 },
  });
  assert.equal(login.result.human_action, 'login_required');
});

test('HTTP 403 with visible CAPTCHA is actionable, ordinary 403 is not', async () => {
  const captcha = await runWorker('https://www.ozon.ru/product/123', {}, '', '', 'extract', {
    status: 403, title: 'Verify you are human', body: 'Complete CAPTCHA', controls: { captcha: 1 },
  });
  assert.equal(captcha.result.human_action, 'captcha');
  assert.match(captcha.result.error, /challenge/i);
  const plain = await runWorker('https://www.ozon.ru/product/123', {}, '', '', 'extract', {
    status: 403, title: 'Forbidden', body: 'Access denied',
  });
  assert.equal(plain.result.human_action, undefined);
  assert.match(plain.result.error, /HTTP 403/);
});

test('hidden CAPTCHA and login fields never produce a human ticket', async () => {
  const hidden = await runWorker('https://www.ozon.ru/product/123', {}, '', '', 'extract', {
    title: 'Product', body: 'Описание товара про CAPTCHA. ' + 'Обычная страница. '.repeat(100),
    controls: { captcha: 1, identifier: 1 }, visible: { captcha: false, identifier: false },
  });
  assert.equal(hidden.result.human_action, undefined);
  const short = await runWorker('https://www.ozon.ru/product/123', {}, '', '', 'extract', {
    title: 'Вход', body: 'Телефон', controls: { identifier: 1 }, visible: { identifier: false },
  });
  assert.equal(short.result.human_action, undefined);
});

test('ordinary marketplace content with a Войти navigation link is not an intervention', async () => {
  const { result } = await runWorker('https://www.ozon.ru/product/123', {}, '', '', 'extract', {
    title: 'Product', body: 'Каталог\nВойти\nМини ПК\n' + 'Описание товара. '.repeat(100),
  });
  assert.equal(result.human_action, undefined);
  assert.match(result.content, /Мини ПК/);
});

test('sponsored Google result with a public destination is not organic', async () => {
  const { result } = await runWorker('news', {
    google: [{ url: 'https://example.org/ad', title: 'Commercial', snippet: 'Sponsored\nCommercial' }],
  }, 'yandex');
  assert.deepEqual(JSON.parse(JSON.stringify(result.results)), []);
});

const thread = 'https://www.reddit.com/r/programming/comments/abc123/story/';
test('displayed Reddit counter is metadata, not a DOM coverage denominator', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0,
    evidence: {commentCount: 525, replies: [
      {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Rendered observation'},
      {id: 'two', parent_id: 't3_abc123', author: '[deleted]', body: ''},
    ]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 525}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Rendered observation'}},
        {kind: 't1', data: {id: 'two', parent_id: 't3_abc123', author: '[deleted]', body: '[deleted]'}},
      ]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_comment_count, 525);
  assert.equal(result.reddit_ui_comment_nodes, 2);
  assert.equal(result.reddit_json_comment_nodes, 2);
  assert.equal(result.coverage, 'full');
});
test('hidden ID-backed Reddit card is included in the raw DOM census when JSON accounts for it', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0,
    evidence: {commentCount: 525, domIds: ['one', 'two'], replies: [
      {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'},
    ]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 525}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 't1', data: {id: 'two', parent_id: 't3_abc123', author: '[deleted]', body: '[deleted]'}},
      ]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_ui_comment_nodes, 2);
  assert.equal(result.reddit_tombstone_count, 1);
  assert.equal(result.coverage, 'full');
});

test('one pending signed-in UI loader forbids full even when all current bodies were read', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0,
    evidence: {commentCount: 1, pendingLoaders: 1, replies: [
      {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'},
    ]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.ok(result.reddit_ui_remaining_controls > 0, 'actionable cursorless loader remains unresolved');
  assert.equal(result.coverage, 'partial');
});
test('empty UI census does not certify a nonempty JSON thread', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, cursorSteps: [[]],
    evidence: {commentCount: 2, replies: []},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'A reply'}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_ui_comment_nodes, 0);
  assert.equal(result.coverage, 'partial');
});
test('active rendered card lacking body remains partial, but a JSON tombstone is accounted for', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0,
    evidence: {commentCount: 3, replies: [
      {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'A rendered reply'},
      {id: 'two', parent_id: 't3_abc123', author: 'reader', body: ''},
      {id: 'three', parent_id: 't3_abc123', author: '[deleted]', body: ''},
    ]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 3}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'A rendered reply'}},
        {kind: 't1', data: {id: 'two', parent_id: 't3_abc123', author: 'reader', body: ''}},
        {kind: 't1', data: {id: 'three', parent_id: 't3_abc123', author: '[deleted]', body: '[deleted]'}},
      ]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_ui_missing_bodies, 1);
  assert.equal(result.reddit_ui_comment_nodes, 3);
  assert.equal(result.coverage, 'partial');
});
test('rendered body repairs empty active JSON row without duplicating its ID', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0,
    evidence: {commentCount: 1, replies: [
      {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Readable media caption'},
    ]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: ''}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_comments.length, 1);
  assert.equal(result.reddit_comments[0].body, 'Readable media caption');
  assert.equal(result.reddit_reply_count, 1);
  assert.equal(result.coverage, 'full');
});
test('signed-in Reddit thread uses authenticated JSON for comments absent from rendered DOM', async () => {
  const comment = (id, author, body, replies = []) => ({kind: 't1', data: {
    id, author, body, replies: replies.length ? {data: {children: replies}} : '',
  }});
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible reply', buttons: 0,
    evidence: {replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}], commentCount: 3},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 3}}]}},
      {data: {children: [comment('one', 'reader', 'Visible reply', [
        comment('two', 'another', 'Hidden nested substantive reply'),
      ]), comment('three', 'third', 'Another reply not in the DOM')]}},
    ],
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.jsonRequests, 1);
  assert.match(flow.jsonUrl, /^https:\/\/www\.reddit\.com\/r\/programming\/comments\/abc123\.json\?/);
  assert.equal(result.reddit_reply_count, 3);
  assert.match(result.content, /Hidden nested substantive reply/);
  assert.equal(result.coverage, 'full');
});

test('authenticated Reddit yields ID-addressable post and comment observations', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible reply', buttons: 0,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', selftext: 'Full post', author: 'poster', edited: 100, num_comments: 2}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'A useful reply', created_utc: 90, edited: false,
        replies: {data: {children: [{kind: 't1', data: {id: 'two', parent_id: 't1_one', author: '[deleted]', body: '[deleted]', created_utc: 91, edited: false, replies: ''}}]}}}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_post.body, 'Full post');
  assert.equal(result.reddit_post.edited_at, 100);
  assert.equal(result.reddit_comments[0].id, 'one');
  assert.equal(result.reddit_comments[0].parent_id, 't3_abc123');
  assert.equal(result.reddit_comments[0].body, 'A useful reply');
  assert.equal(result.reddit_comments[1].id, 'two');
  assert.equal(result.reddit_comments[1].state, 'deleted');
  assert.equal(result.reddit_comments[1].body, '');
});

test('deleted account with surviving comment body is not a deletion tombstone', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible reply', buttons: 0,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible reply', replies: ''}},
        {kind: 't1', data: {id: 'two', author: '[deleted]', body: 'Still public content', replies: ''}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_comments[1].state, 'active');
  assert.equal(result.reddit_comments[1].body, 'Still public content');
  assert.equal(result.reddit_comments[1].author, '');
});

test('all-deleted thread still returns authenticated tombstones for reconciliation', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\n1 Comment', buttons: 0,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: '[deleted]', body: '[deleted]', replies: ''}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_source, 'authenticated-json');
  assert.equal(result.reddit_comments[0].state, 'deleted');
  assert.equal(result.reddit_reply_count, 0);
  assert.equal(result.reddit_tombstone_count, 1);
});

test('empty fullname placeholder is unresolved, not a comment that invalidates valid observations', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible reply', buttons: 0, partialStatus:403,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply', replies: ''}},
        {kind: 't1', data: {id: 't1_19rfw7yafyme9', author: '', body: '', replies: ''}},
      ]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.deepEqual(result.reddit_comments.map(row => row.id), ['one']);
  assert.equal(result.reddit_json_comment_nodes, 1);
  assert.equal(result.reddit_reply_count, 1);
  assert.equal(result.reddit_json_unresolved, 1);
  assert.ok(result.remaining_more_replies >= 1);
  assert.equal(result.coverage, 'partial');
});

test('authenticated Reddit expands a more stub through the page cursor protocol before marking a thread full', async () => {
  // The legacy GET /api/morechildren is never called: Reddit's network security blocks it.
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nA visible comment', buttons: 1,
    evidence: {commentCount: 2, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'A visible comment'}]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', author: 'reader', body: 'A visible comment', replies: ''}},
        {kind: 'more', data: {count: 1, children: ['two']}},
      ]}},
    ],
    uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'another', body: 'Hidden reply'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  assert.equal(flow.partialPosts, 1);
  assert.equal(result.reddit_reply_count, 2);
  assert.equal(result.remaining_more_replies, 0);
  assert.match(result.content, /Hidden reply/);
  assert.equal(result.coverage, 'full');
});

test('a stub reply is recovered through the signed-in UI cursor protocol; the blocked legacy endpoint is never called', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible reply', buttons: 1,
    canonicalUrl: 'https://www.reddit.com/r/programming/comments/abc123/canonical-story/',
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply', replies: ''}},
        {kind: 'more', data: {count: 1, children: ['two']}},
      ]}},
    ], moreStatus: 403, moreResponse: {},
    uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'another', body: 'UI-only reply'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  assert.equal(flow.partialPosts, 1);
  assert.deepEqual(flow.sortRequests || [], []);
  assert.equal(result.coverage, 'full');
  assert.equal(result.reddit_partial_failures, undefined);
  assert.deepEqual(result.reddit_comments.map(x => x.id), ['one', 'two']);
  assert.match(result.content, /UI-only reply/);
});

test('signed-in Reddit structured read does not depend on either body locator or full layout', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, bodyLayoutTimeout: true, bodyLocatorTimeout: true,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
      ]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.error_code, undefined, JSON.stringify(result));
  assert.equal(flow.jsonRequests, 1);
  assert.equal(flow.bodyReads ?? 0, 0);
  assert.equal(result.coverage, 'full');
  assert.equal(result.reddit_comments[0].body, 'Visible reply');
});

for (const transient of [null, 'page.evaluate: Protocol error (Runtime.callFunctionOn): Cannot find context with specified id']) {
test(`Reddit shell recovers one ${transient ? 'CDP context failure' : 'same-thread navigation'} without repeating HTTP`, async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, shellReadNavigationRace: true, shellReadTransientError: transient,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Fixture reply'}},
      ]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.coverage, 'full');
  assert.equal(flow.shellReads, 2);
  assert.equal(flow.jsonRequests, 1);
});
}

test('Reddit waits for the main document body to appear even when its load event already fired', async () => {
  const flow = {title:'Story', body:'Comments Section', buttons:0, emptyShellReads:2,
    jsonResponse:[{data:{children:[{kind:'t3',data:{id:'abc123',title:'Story',num_comments:1}}]}},
      {data:{children:[{kind:'t1',data:{id:'one',parent_id:'t3_abc123',author:'reader',body:'Fixture reply'}}]}}]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.coverage, 'full');
  assert.equal(flow.jsonRequests, 1);
});

test('Reddit shell timeout exits as a typed failure, without starting a JSON request', async () => {
  const flow = {title: 'Story', shellReadTimeout: true};
  const {result, exitCode} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(exitCode, 1);
  assert.equal(result.error_code, 'parser_timeout');
  assert.equal(result.error_stage, 'reddit_shell');
  assert.equal(flow.jsonRequests, undefined);
});

test('Reddit worker uses the same deadline for navigation and cursor reads, keeping the prefix', async () => {
  const two = {id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'First cursor reply'};
  const three = {id: 'three', parent_id: 't3_abc123', author: 'reader', body: 'Second cursor reply'};
  const flow = {title: 'Story', body: 'Comments Section', buttons: 1,
    advanceClockOnNavigation: 60000, advanceClockOnFirstPartial: 122000,
    cursorSteps: [[two], [three]],
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 3}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Verified JSON reply'}},
        {kind: 'more', data: {count: 2, children: ['two', 'three']}},
      ]}},
    ]};
  const {result, pages} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 1);
  assert.equal(result.coverage, 'partial');
  assert.equal(result.reddit_deadline_exhausted, true);
  assert.deepEqual(result.reddit_comments.map(row => row.id), ['one', 'two']);
  assert.ok(result.reddit_continuation?.queue.length);
  assert.ok(pages.every(page => page.closed));
});

test('Reddit worker distinguishes CDP attach timeout and loss of its tab', async () => {
  const attach = await runWorker(thread, {}, '', '', 'extract', {attachError: 'browserType.connectOverCDP: Timeout 15000ms exceeded'});
  assert.equal(attach.result.error_code, 'cdp_unavailable');
  assert.equal(attach.result.error_stage, 'cdp_attach');
  const target = await runWorker(thread, {}, '', '', 'extract', {gotoError: 'page.goto: Target page, context or browser has been closed'});
  assert.equal(target.result.error_code, 'cdp_unavailable');
  assert.equal(target.result.error_stage, 'cdp_target_closed');
});

test('signed-in UI resolves IDs a legacy expansion would have withheld', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section', buttons: 1,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 1, parent_id: 't1_one', children: ['two']}},
      ]}},
    ], targetParent: 't1_one',
    uiOnClick: {id: 'two', parent_id: 't1_one', author: 'another', body: 'UI expansion body'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  assert.equal(flow.partialPosts, 1);
  assert.equal(result.reddit_comments.find(x => x.id === 'two')?.body, 'UI expansion body');
  assert.equal(result.remaining_more_replies, 0);
  assert.equal(result.coverage, 'full');
});

test('a stub reply the page cursor does not deliver stays unresolved: no blocked endpoint, no sort variation', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, moreStatus: 403, moreResponse: {},
    evidence: {commentCount: 2, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 1, children: ['two']}},
      ]}},
    ], sortedResponses: {new: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story'}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply',
          replies: {data: {children: [
            {kind: 't1', data: {id: 'two', parent_id: 't1_one', author: 'another', body: 'Fresh sort reply'}},
          ]}}}},
      ]}},
    ]}};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  // The page's own cursor was used once and delivered nothing new; no legacy call, no sort variation.
  assert.equal(flow.partialPosts, 1);
  assert.deepEqual(flow.sortRequests || [], []);
  assert.equal(result.coverage, 'partial');
  assert.equal(result.reddit_partial_failures.denialStatus, undefined);
  assert.equal(result.reddit_partial_failures.undeliveredStubs, 1);
  assert.equal(result.reddit_comments.length, 1);
});

test('a stub reply absent from the page stays unresolved without calling the blocked endpoint or varying sorts', async () => {
  const post = {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}};
  const comment = (id, body) => ({kind: 't1', data: {id, parent_id: 't3_abc123', author: 'reader', body}});
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, moreStatus: 403, moreResponse: {},
    evidence: {commentCount: 2, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Known reply'}]},
    jsonResponse: [post, {data: {children: [comment('one', 'Known reply'),
      {kind: 'more', data: {count: 1, children: ['two']}}]}}],
    sortedResponses: {
      new: [post, {data: {children: [comment('one', 'Known reply')]}}],
      old: [post, {data: {children: [comment('one', 'Known reply')]}}],
      top: [post, {data: {children: [comment('two', 'Top-sort reply')]}}],
      controversial: [post, {data: {children: []}}],
    }};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  assert.equal(flow.partialPosts, 1);
  assert.deepEqual(flow.sortRequests || [], []);
  assert.equal(result.coverage, 'partial');
  assert.equal(result.reddit_partial_failures.denialStatus, undefined);
  assert.equal(result.reddit_partial_failures.undeliveredStubs, 1);
  assert.equal(result.reddit_comments.length, 1);
});

test('a denied page cursor stops further same-thread requests and is never retried in that fire', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 20, stalled: true, partialStatus:403,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 4}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 3, children: ['two']}},
      ]}},
    ], sortedResponses: {new: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story'}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'Recovered reply'}},
      ]}},
    ]}};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  assert.equal(flow.partialPosts, 1);
  assert.deepEqual(flow.sortRequests || [], []);
  assert.equal(result.coverage, 'partial');
  assert.equal(result.reddit_partial_failures.denialStatus, 403);
  assert.equal(result.reddit_comments.length, 1);
});

test('an archive cursor budget caps the page protocol POSTs and leaves the rest for the next run', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section', buttons: 1, cursorBranches: true,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 3}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 2, children: ['two', 'three']}}]}},
    ], uiOnClick: [{id: 'two', parent_id: 't3_abc123', author: 'another', body: 'Reply two'},
      {id: 'three', parent_id: 't3_abc123', author: 'another', body: 'Reply three'}]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow, null, null, {maxRequests: 1});
  assert.equal(result.error, undefined);
  assert.equal(result.coverage, 'partial');
  assert.equal(result.reddit_partial_requests, 1);
  assert.ok(result.reddit_continuation);
  assert.equal(result.reddit_continuation.queue.length, 1);
  assert.equal(result.reddit_partial_failures.undeliveredStubs, 1);
  assert.equal(result.content_offset, 0);
});

test('opaque Reddit more stub uses signed-in UI even when legacy API had no child IDs', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 1,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 1, children: []}},
      ]}},
    ], uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'Expanded through Reddit UI'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 1);
  assert.match(result.content, /Expanded through Reddit UI/);
  assert.equal(result.reddit_reply_count, 2);
  assert.equal(result.remaining_more_replies, 0);
  assert.equal(result.coverage, 'full');
});

test('opaque Reddit stub count stays diagnostic when complete UI cards are accounted for', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 1,
    evidence: {commentCount: 2, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 3, children: []}},
      ]}},
    ], uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'One expanded reply'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 1);
  assert.match(result.content, /One expanded reply/);
  assert.equal(result.reddit_json_unresolved, 3);
  assert.equal(result.reddit_ui_comment_nodes, 2);
  assert.equal(result.coverage, 'full');
  assert.equal(result.remaining_more_replies, 0);
});

test('Reddit UI reveals a hidden reply when JSON more is zero-count but post counter has a gap', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 1,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 0, children: []}},
      ]}},
    ], uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'Visible only after UI click'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 1);
  assert.match(result.content, /Visible only after UI click/);
  assert.equal(result.reddit_reply_count, 2);
  assert.equal(result.coverage, 'full');
});

test('signed-in partial cursor recovers a second top-level comment before certification', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, topButtons: 1,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First comment'}},
      ]}},
    ],
    topOnClick: {id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'Second top-level comment'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 1);
  assert.equal(result.reddit_reply_count, 2);
  assert.equal(result.coverage, 'full');
  assert.match(result.content, /Second top-level comment/);
});

test('long top-level Reddit thread traverses more than eight sequential cursors within worker budget', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, topButtons: 1, topChain: 24,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 525}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'One reply'}}]}},
    ],
    evidence: {commentCount: 525, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'One reply'}]},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 24);
  assert.equal(flow.bodyReads ?? 0, 0, 'structured expansion does not require full body.innerText');
  assert.equal(result.reddit_ui_remaining_controls, 0);
  assert.equal(result.reddit_comment_count, 525);
});

test('long reply forest traverses 88 chained cursors without repeated full-body reads', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, batchedButtons: 88,
    evidence: {commentCount: 525, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Original reply'}]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 525}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Original reply'}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 88);
  assert.equal(result.reddit_ui_comment_nodes, 1);
  assert.equal(result.reddit_comment_count, 525);
});

test('late Reddit reply in a partial response is retained after initial UI scan', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 1,
    evidence: {commentCount: 525, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First reply'}]},
    cursorSteps: [[{id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'Late reply'}]],
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 525}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First reply'}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_ui_comment_nodes, 2);
  assert.match(result.content, /Late reply/);
});

test('Reddit scroll reveals a late expandable branch before certifying the UI census', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, scrollButtons: 1,
    evidence: {commentCount: 525, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First reply'}]},
    uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'Scrolled reply'},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 525}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First reply'}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.ok(flow.scrolls > 0);
  assert.equal(flow.partialPosts, 1);
  assert.match(result.content, /Scrolled reply/);
});

test('long Reddit thread follows six cursor waves without a four-wave cutoff', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, scrollWaves: 6,
    evidence: {commentCount: 525, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First reply'}]},
    uiOnClick: Array.from({length: 6}, (_, i) => ({id: `wave${i}`, parent_id: 't3_abc123',
      author: 'reader', body: `Scroll wave ${i} reply`})),
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 525}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First reply'}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 6);
  assert.equal(result.reddit_ui_comment_nodes, 7);
});

test('a 161-request chain is not stopped by the former internal request budget', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, scrollWaves: 12,
    cursorSteps: Array.from({length: 161}, () => []),
    evidence: {commentCount: 525, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First reply'}]},
    uiOnClick: Array.from({length: 12}, (_, i) => ({id: `wave${i}`, parent_id: 't3_abc123',
      author: 'reader', body: `Scroll wave ${i} reply`})),
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 525}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'First reply'}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 161);
  assert.equal(result.reddit_ui_remaining_controls, 0);
  assert.equal(result.coverage, 'full');
});

test('opaque Reddit branches with live UI progress can expand beyond sixteen controls', async () => {
  const missing = Array.from({length: 24}, (_, i) => ({
    id: `reply${i}`, parent_id: 't3_abc123', author: 'reader', body: `Expanded reply ${i} through UI`,
  }));
  const flow = {title: 'Story', body: 'Comments Section', buttons: 24,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 25}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 24, children: []}},
      ]}},
    ], uiOnClick: missing,
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 24);
  assert.equal(result.reddit_reply_count, 25);
  assert.equal(result.remaining_more_replies, 0);
  assert.match(result.content, /Expanded reply 23 through UI/);
  assert.equal(result.coverage, 'full');
});

test('signed-in cursor preserves a missing JSON comment parent and refuses a denied next branch', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 2,
    targetParent: 't1_one', uiBlockedIndices: [0],
    cursorSteps: [[{id:'two',parent_id:'t1_one',author:'another',body:'Targeted reply'}],[]],
    partialStatus: index => index === 1 ? 403 : 0,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
      ]}},
    ], uiOnClick: {id: 'two', parent_id: 't1_one', author: 'another', body: 'Targeted reply'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 2);
  assert.match(result.content, /Targeted reply/);
  assert.equal(result.reddit_comments.find(x => x.id === 'two').parent_id, 't1_one');
  assert.equal(result.reddit_ui_remaining_controls, 1);
  assert.equal(result.coverage, 'partial');
});

test('UI expansion navigation failure preserves already authenticated JSON comments', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 1, moreStatus: 403,
    redirect: true,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Verified reply'}},
        {kind: 'more', data: {count: 1, children: ['two']}},
      ]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.deepEqual(result.reddit_comments.map(x => x.id), ['one']);
  assert.equal(result.coverage, 'partial');
  assert.ok(result.remaining_more_replies >= 1);
});

test('a denied partial cursor stops the remaining queued branches', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section', buttons: 2,
    uiBlockedIndices: [0], cursorBranches:true,
    cursorSteps: [[], [{id:'two',parent_id:'t3_abc123',author:'reader',body:'Second control reply'}]],
    partialStatus: index => index === 0 ? 403 : 0,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
      ]}},
    ], uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'reader', body: 'Second control reply'},
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 1);
  assert.doesNotMatch(result.content, /Second control reply/);
  assert.ok(result.reddit_ui_remaining_controls > 0);
  assert.equal(result.coverage, 'partial');
  assert.equal(result.reddit_partial_failures.denialStatus,403);
});

test('cursor traversal continues past eight requests when required IDs remain', async () => {
  const hidden = Array.from({length: 9}, (_, i) => `extra${i}`);
  const flow = {title: 'Story', body: 'Story\nComments Section', buttons: 9,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 10}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}},
      ]}},
    ],
    uiOnClick: hidden.map(id => ({id, parent_id: 't3_abc123', author: 'reader', body: `Reply ${id}`})),
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.partialPosts, 9);
  assert.equal(result.remaining_more_replies, 0);
  assert.equal(result.reddit_comments.length, 10);
  assert.equal(result.coverage, 'full');
});

test('stub batches the page cursor cannot deliver stay unresolved; the blocked legacy endpoint is not called', async () => {
  const ids = Array.from({length: 100}, (_, i) => `a${i + 1}`);
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 2}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 100, children: ids}},
        {kind: 'more', data: {count: 1, children: ['last']}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  assert.equal(flow.partialPosts, 1);
  assert.equal(result.coverage, 'partial');
  assert.equal(result.reddit_partial_failures.undeliveredStubs, 101);
  assert.equal(result.reddit_json_unresolved, 101);
  assert.equal(result.reddit_partial_failures.denialStatus, undefined);
  assert.ok(result.remaining_more_replies >= 100);
});

test('more stub count exceeding listed IDs remains unresolved even if post counter matches nodes', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, partialStatus:403,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 3, children: ['one']}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.coverage, 'partial');
  assert.ok(result.remaining_more_replies >= 1);
  assert.equal(flow.moreRequests, undefined);
});

test('more stub referring only to an already seen ID remains unresolved', async () => {
  const flow = {title: 'Story', body: 'Comments Section', buttons: 0, partialStatus:403,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible reply'}},
        {kind: 'more', data: {count: 1, children: ['one']}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.coverage, 'partial');
  assert.ok(result.remaining_more_replies > 0);
  assert.equal(flow.moreRequests, undefined);
});

test('a stub reply the page protocol does not deliver keeps the thread partial', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible reply', buttons: 1,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 3}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible reply', replies: ''}},
        {kind: 'more', data: {count: 2, children: ['two', 'three']}}]}},
    ], uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'another', body: 'Reply two'}};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  assert.equal(flow.partialPosts, 1);
  assert.match(result.content, /Reply two/);
  assert.equal(result.reddit_json_unresolved, 1);
  assert.equal(result.reddit_partial_failures.undeliveredStubs, 1);
  assert.ok(result.remaining_more_replies >= 1);
  assert.equal(result.coverage, 'partial');
});

test('an opaque more stub does not block other resolvable branches', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible reply', buttons: 1,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 3}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible reply', replies: ''}},
        {kind: 'more', data: {count: 1, children: []}},
        {kind: 'more', data: {count: 1, children: ['two']}}]}},
    ], uiOnClick: {id: 'two', parent_id: 't3_abc123', author: 'another', body: 'Second reply'}};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.moreRequests, undefined);
  assert.equal(flow.partialPosts, 1);
  assert.equal(result.reddit_reply_count, 2);
  assert.equal(result.reddit_json_unresolved, 1);
  assert.equal(result.coverage, 'full');
});

test('DOM-only signed-in Reddit fallback keeps the millionth character through offset transfer', async () => {
  const reply = 'A'.repeat(1000100) + ' FINAL_REDDIT_REPLY';
  const flow = {title: 'Story', body: `Story\nComments Section\nu/reader\n${reply}`, buttons: 0,
    jsonStatus: 403,
    evidence: {commentCount: 1, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: reply}]}};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.content_offset, 0);
  assert.equal(result.content_total_chars, flow.body.length);
  assert.equal(result.content.length, 1000000);
  assert.equal(result.coverage, 'full');
});

test('authenticated Reddit preserves long post and every readable comment for archiving', async () => {
  const body = 'A'.repeat(44000) + ' THE_END';
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nVisible reply', buttons: 0,
    evidence: {commentCount: 1, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'Visible reply'}]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', selftext: body, num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'Visible reply', replies: ''}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.match(result.content, /THE_END/);
  assert.match(result.content, /Visible reply/);
  assert.equal(result.partial, false);
});

test('Reddit refuses navigation when the durable browser login cookie is missing', async () => {
  const flow = {cookies: [{name: 'token_v2'}], buttons: 0};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.human_action, 'login_required');
  assert.equal(flow.visited, undefined);
  assert.equal(flow.jsonRequests, undefined);
});

test('Reddit refreshes a missing short-lived token by visiting with its existing login cookie', async () => {
  const flow = {cookies: [{name: 'reddit_session'}], refreshOnVisit: true,
    title: 'Story', body: 'Story\nComments Section\nu/reader\nA visible comment', buttons: 0,
    evidence: {commentCount: 1, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader', body: 'A visible comment'}]},
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'A visible comment', replies: ''}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.visited, true);
  assert.equal(flow.jsonRequests, 1);
  assert.equal(result.human_action, undefined);
  assert.equal(result.reddit_source, 'authenticated-json');
  assert.equal(result.coverage, 'full');
});

test('Reddit avoids a false login ticket if a stale session cannot be verified after navigation', async () => {
  const flow = {cookies: [{name: 'reddit_session'}], title: 'Story',
    body: 'Story\nComments Section\nu/reader\nA visible comment', buttons: 0};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.visited, true);
  assert.equal(result.human_action, undefined);
  assert.match(result.error, /session not verified/i);
  assert.equal(flow.jsonRequests, undefined);
});

test('Reddit recognizes a visible account control after navigation when token refresh is delayed', async () => {
  const flow = {cookies: [{name: 'reddit_session'}], signedInIndicator: true,
    title: 'Story', body: 'Story\nComments Section\nu/reader\nA visible comment', buttons: 0,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 1}}]}},
      {data: {children: [{kind: 't1', data: {id: 'one', author: 'reader', body: 'A visible comment', replies: ''}}]}},
    ]};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.jsonRequests, 1);
  assert.equal(result.reddit_source, 'authenticated-json');
});

test('authenticated JSON with unresolved branches remains partial instead of claiming all comments', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nA visible comment', buttons: 0, partialStatus:403,
    jsonResponse: [
      {data: {children: [{kind: 't3', data: {id: 'abc123', title: 'Story', num_comments: 12}}]}},
      {data: {children: [
        {kind: 't1', data: {id: 'one', author: 'reader', body: 'A visible comment', replies: ''}},
        {kind: 'more', data: {count: 11, children: ['two', 'three']}},
      ]}},
    ],
  };
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_source, 'authenticated-json');
  assert.equal(result.reddit_reply_count, 1);
  assert.equal(result.reddit_json_unresolved, 11);
  assert.ok(result.remaining_more_replies >= 11);
  assert.equal(result.coverage, 'partial');
});

test('cursor resume refuses a changed durable Reddit session before posting', async () => {
  const flow={title:'Story',body:'Story\nComments Section\nu/reader\nFirst body',
    cookies:[{name:'reddit_session',value:'different-session'}, {name:'token_v2'}],
    evidence:{commentCount:2,replies:[{id:'one',parent_id:'t3_abc123',author:'reader',body:'First body'}]},
    jsonResponse:[
      {data:{children:[{kind:'t3',data:{id:'abc123',title:'Story',num_comments:2}}]}},
      {data:{children:[{kind:'t1',data:{id:'one',parent_id:'t3_abc123',author:'reader',body:'First body'}}]}}]};
  const state={route:'/svc/shreddit/more-comments/r/programming/t3_abc123',
    queue:[{src:'/svc/shreddit/more-comments/r/programming/t3_abc123',cursor:'fixture-0'}],
    visited:[], comments:[], missingCursors:[], sessionFingerprint:'0'.repeat(64)};
  const {result}=await runWorker(thread,{},'','','extract',flow,null,state);
  assert.equal(result.error_code,'auth_unverified');
  assert.equal(flow.partialPosts,undefined);
});

test('initial JSON refusal is terminal: denied JSON with browser-visible cursor still yields every signed-in UI comment', async () => {
  const flow={title:'Story',body:'Story\nComments Section\nu/reader\nFirst body',
    jsonStatus:403,cursorDespiteJsonDenial:true,
    evidence:{commentCount:2,replies:[{id:'one',parent_id:'t3_abc123',author:'reader',body:'First body'}]},
    cursorSteps:[[{id:'two',parent_id:'t3_abc123',author:'other',body:'Final body'}]],
    jsonResponse:[
      {data:{children:[{kind:'t3',data:{id:'abc123',title:'Story',num_comments:2}}]}},
      {data:{children:[{kind:'t1',data:{id:'one',parent_id:'t3_abc123',author:'reader',body:'First body'}}]}}]};
  const {result}=await runWorker(thread,{},'','','extract',flow);
  assert.equal(flow.jsonRequests,1);
  assert.equal(flow.partialPosts || 0,0);
  assert.ok(result.error);
  assert.equal(result.error_code,'publisher_denied');
});

test('initial JSON refusal is terminal: rejected authenticated JSON falls back only to the signed-in browser DOM', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nu/reader\nA visible comment', buttons: 0,
    evidence: {replies: [{author: 'reader', body: 'A visible comment'}], commentCount: 2},
    jsonStatus: 403, jsonResponse: []};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.jsonRequests,1);
  assert.equal(flow.partialPosts || 0,0);
  assert.ok(result.error);
  assert.equal(result.error_code,'publisher_denied');
});

test('DOM-only Reddit fallback certifies visible cards instead of the displayed count', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nreader\nA complete visible comment body',
    buttons: 0, jsonStatus: 403,
    evidence: {commentCount: 525, replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader',
      body: 'A complete visible comment body'}]}};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_comment_count, 525);
  assert.equal(result.reddit_ui_comment_nodes, 1);
  assert.equal(result.coverage, 'full');
});

test('DOM-only fallback does not certify a hidden card without an authenticated body', async () => {
  const flow = {title: 'Story', body: 'Story\nComments Section\nreader\nA complete visible comment body',
    buttons: 0, jsonStatus: 403,
    evidence: {commentCount: 525, domIds: ['one', 'two'], replies: [{id: 'one', parent_id: 't3_abc123', author: 'reader',
      body: 'A complete visible comment body'}]}};
  const {result} = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.reddit_ui_comment_nodes, 2);
  assert.equal(result.coverage, 'partial');
});

test('Reddit thread expands only matching reply controls with a bounded click budget', async () => {
  const flow = { title: 'Story : r/programming', body: 'Story\nComments Section\nu/reader\nA visible comment\n12 more replies', buttons: 12,
    evidence: { replies: [{ author: 'reader', body: 'A visible comment' }], commentCount: 12 } };
  const { result, pages } = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(flow.clicks, 8);
  assert.equal(result.partial, true);
  assert.equal(result.remaining_more_replies, 4);
  assert.equal(result.expanded_replies_controls, 8);
  assert.match(result.content, /A newly expanded reply/);
  assert.ok(pages[0].closed);
});

test('Reddit stops on no progress and labels remaining replies partial', async () => {
  const flow = { title: 'Story : r/programming', body: 'Comments Section\nu/reader\nA visible comment', buttons: 2, stalled: true,
    evidence: { replies: [{ author: 'reader', body: 'A visible comment' }], commentCount: 2 } };
  const { result } = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.ok(flow.clicks <= 2);
  assert.equal(result.partial, true);
  assert.equal(result.remaining_more_replies, 2);
});

test('Reddit login shell and HTTP error are not successful extractions', async () => {
  const login = await runWorker(thread, {}, '', '', 'extract', { title: 'Welcome to Reddit', body: 'Log In\nSign Up', buttons: 0 });
  assert.match(login.result.error, /login|comments/i);
  const forbidden = await runWorker('https://example.org/story', {}, '', '', 'extract', { title: 'Forbidden', body: 'Access denied', status: 403 });
  assert.match(forbidden.result.error, /HTTP 403/i);
});

test('navigation HTTP response failure is classified using a bounded HEAD status', async () => {
  const { result, pages } = await runWorker('https://example.org/status/403', {}, '', '', 'extract', {
    gotoError: 'page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE', headStatus: 403,
  });
  assert.match(result.error, /HTTP 403/i);
  assert.ok(pages[0].closed);
});

test('Reddit reply click navigating away is rejected', async () => {
  const flow = { title: 'Story : r/programming', body: 'Comments Section\nu/reader\nA visible comment', buttons: 1, redirect: true,
    evidence: { replies: [{ author: 'reader', body: 'A visible comment' }], commentCount: 1 } };
  const { result } = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.match(result.error, /redirect|navigate|thread/i);
});

test('Reddit heading alone after all reply engines fail is not content', async () => {
  const { result } = await runWorker(thread, {}, '', '', 'extract', {
    title: 'Story : r/programming', body: 'Story\nComments Section\nSomething went wrong loading comments',
    buttons: 0, evidence: { replies: [], commentCount: 14 },
  });
  assert.match(result.error, /comments|replies/i);
  assert.equal(result.content, undefined);
});

test('Reddit deleted reply and more-replies controls are not substantive bodies', async () => {
  const { result } = await runWorker(thread, {}, '', '', 'extract', {
    title: 'Story', body: 'Story\nComments Section\nu/reader\n12 more replies', buttons: 0,
    evidence: { replies: [{ author: 'reader', body: '12 more replies' }], commentCount: 12 },
  });
  assert.match(result.error, /reply|comments/i);
});

test('Reddit identifiable substantive reply is visible but bounded hidden replies are partial', async () => {
  const flow = { title: 'Story', body: 'Story\nComments Section\nu/reader\nA detailed reply about the article', buttons: 2, stalled: true,
    evidence: { replies: [{ author: 'reader', body: 'A detailed reply about the article' }], commentCount: 3 } };
  const { result } = await runWorker(thread, {}, '', '', 'extract', flow);
  assert.equal(result.error, undefined);
  assert.equal(result.partial, true);
  assert.equal(result.coverage, 'partial');
});

test('Reddit zero comments requires explicit count and no reply controls', async () => {
  const zero = await runWorker(thread, {}, '', '', 'extract', { title: 'Story', body: 'Story\n0 Comments\nComments Section', buttons: 0,
    evidence: { replies: [], commentCount: 0 } });
  assert.equal(zero.result.error, undefined);
  assert.equal(zero.result.coverage, 'full');
  const uncorroborated = await runWorker(thread, {}, '', '', 'extract', { title: 'Story', body: 'Story\n0 Comments\nComments Section', buttons: 0,
    evidence: { replies: [], commentCount: null } });
  assert.match(uncorroborated.result.error, /comments|replies/i);
});
