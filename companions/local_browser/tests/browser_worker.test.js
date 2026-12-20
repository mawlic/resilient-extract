process.env.HERMES_BROWSER_ACCOUNT_EMAIL='assistant@example.invalid';
const { test, mock } = require('node:test');
// Unit fixtures never depend on live DNS or this host's router FakeDNS.
mock.method(require('node:dns').promises, 'lookup', async host => { if (host.endsWith('.test')) throw Error('fixture NXDOMAIN'); return [{address:'93.184.215.14'}]; });
const assert = require('node:assert/strict');
const { classifyWorkerError, searchEngine, extract } = require('../browser_worker.js');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('worker records and closes only popups of its own page, including nested popups', async () => {
  const {watchOwnedPopups} = require('../browser_worker.js');
  const {EventEmitter} = require('node:events');
  const closed = [], recorded = [];
  const page = name => Object.assign(new EventEmitter(), {name, close: async () => closed.push(name)});
  const parent = page('parent'), child = page('child'), grandchild = page('grandchild'), other = page('other');
  const finish = watchOwnedPopups(parent, p => recorded.push(p.name));
  parent.emit('popup', child);
  child.emit('popup', grandchild);
  other.emit('popup', page('unrelated'));
  await finish();
  assert.deepEqual(recorded, ['child', 'grandchild']);
  assert.deepEqual(closed, ['grandchild', 'child']);
  assert.equal(parent.listenerCount('popup'), 0);
});

test('Reddit DOM evidence does not attribute a nested reply body to its parent', async () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'browser_worker.js'), 'utf8');
  const sandbox = {require, module: {exports: {}}, process, URL};
  vm.runInNewContext(source + '\n;globalThis.testEvidence=redditEvidence;', sandbox);
  const bodyNode = (owner, text) => ({innerText: text, getClientRects: () => [1],
    closest: selector => selector.includes('shreddit-comment') ? owner : null});
  const makeComment = (id, author) => ({
    getAttribute: key => ({thingid: `t1_${id}`, parentid: 't3_abc123', author})[key],
    getClientRects: () => [1], closest: () => null,
    querySelector: () => null, querySelectorAll: () => [],
  });
  const parent = makeComment('parent', 'reader');
  const child = makeComment('child', 'other');
  const parentText = bodyNode(parent, 'Parent statement');
  const childText = bodyNode(child, 'Child response');
  parent.querySelectorAll = () => [parentText, childText];
  child.querySelectorAll = () => [childText];
  const document = {
    querySelectorAll: () => [parent, child],
    querySelector: () => null,
  };
  const page = {evaluate: async fn => vm.runInNewContext(`(${fn.toString()})()`, {document})};
  const evidence = await sandbox.testEvidence(page);
  assert.equal(evidence.replies.find(reply => reply.id === 'parent').body, 'Parent statement');
  assert.equal(evidence.replies.find(reply => reply.id === 'child').body, 'Child response');
});

test('Reddit DOM census includes ID-backed cards without an author attribute', async () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'browser_worker.js'), 'utf8');
  const sandbox = {require, module: {exports: {}}, process, URL};
  vm.runInNewContext(source + '\n;globalThis.testEvidence=redditEvidence;', sandbox);
  const tombstone = {getAttribute: key => ({thingid: 't1_deleted', parentid: 't3_abc123'}[key] || null),
    getClientRects: () => [1], closest: () => null, querySelector: () => null,
    querySelectorAll: () => []};
  const document = {querySelectorAll: selector => selector.startsWith('shreddit-comment') &&
    !selector.includes('[author]') ? [tombstone] : [], querySelector: () => null};
  const page = {evaluate: async fn => vm.runInNewContext(`(${fn.toString()})()`, {document})};
  const evidence = await sandbox.testEvidence(page);
  assert.equal(evidence.replies.length, 1);
  assert.equal(evidence.replies[0].id, 'deleted');
  assert.equal(evidence.replies[0].body, '');
});

test('raw Reddit DOM census retains distinct hidden card IDs for reconciliation', async () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'browser_worker.js'), 'utf8');
  const sandbox = {require, module: {exports: {}}, process, URL};
  vm.runInNewContext(source + '\n;globalThis.testEvidence=redditEvidence;', sandbox);
  const hidden = {getAttribute: key => key === 'thingid' ? 't1_hidden' : null,
    getClientRects: () => [], closest: () => null};
  const document = {querySelectorAll: selector => selector.includes('shreddit-comment[thingid]') ? [hidden] : [],
    querySelector: () => null};
  const page = {evaluate: async fn => vm.runInNewContext(`(${fn.toString()})()`, {document})};
  const evidence = await sandbox.testEvidence(page);
  assert.equal(evidence.replies.length, 0);
  assert.deepEqual(Array.from(evidence.domIds), ['hidden']);
});

test('Reddit thread extraction refuses to navigate without signed-in browser cookies', async () => {
  let navigated=false;
  const page={context:()=>({cookies:async()=>[]}),goto:async()=>{navigated=true;throw Error('anonymous request');}};
  const result=await extract(page,'https://www.reddit.com/r/LocalLLaMA/comments/abc123/story/');
  assert.equal(result.human_action,'login_required');
  assert.equal(navigated,false);
});

test('navigation timeout has a safe structured category', () => {
  const code = classifyWorkerError(new Error('page.goto: Timeout 30000ms exceeded at https://example.org/?token=secret'));
  assert.equal(code, 'navigation_timeout');
  assert.equal(code.includes('secret'), false);
});

test('CDP connection failure is distinct from a page failure', () => {
  assert.equal(classifyWorkerError(new Error('browserType.connectOverCDP: connect ECONNREFUSED 127.0.0.1:9224')), 'cdp_unavailable');
});

test('navigation errors remain a safe generic category', () => {
  assert.equal(classifyWorkerError(new Error('page.goto: net::ERR_CONNECTION_RESET at https://example.org/?token=secret')), 'navigation_error');
});

test('body read timeout is a typed parser failure rather than generic worker error', () => {
  assert.equal(classifyWorkerError(new Error('locator.innerText: Timeout 10000ms exceeded at https://example.org/?token=secret')), 'parser_timeout');
  assert.equal(classifyWorkerError(new Error('locator.evaluate: Timeout 10000ms exceeded at https://example.org/?token=secret')), 'parser_timeout');
});

test('page target closure is not confused with CDP connection loss', () => {
  assert.equal(classifyWorkerError(new Error('page.goto: Target closed at https://example.org/?token=secret')), 'navigation_error');
});

test('unclassified errors do not echo their sensitive message', () => {
  assert.equal(classifyWorkerError(new Error('unexpected at https://example.org/?token=secret')), 'worker_error');
});

test('search redirect to the real Google sign-in form is a typed login event', async () => {
  let closed = false;
  const page = {
    route: async () => {},
    goto: async () => ({ status: () => 200 }),
    waitForTimeout: async () => {},
    title: async () => 'Sign in - Google Accounts',
    url: () => 'https://accounts.google.com/v3/signin/identifier',
    close: async () => { closed = true; },
    locator(selector) {
      if (selector === 'body') return { innerText: async () => 'Sign in to your Google Account' };
      const visible = selector.includes('input[type="email"]');
      return { count: async () => visible ? 1 : 0, nth: () => ({ isVisible: async () => true }) };
    },
  };
  const result = await searchEngine({ newPage: async () => page }, 'google', 'original query');
  assert.deepEqual(result, { results: [], status: 'login_required' });
  assert.equal(closed, true);
});

test('Yandex email-code redirect is verification-required, not an empty SERP', async () => {
  const page = {
    route: async () => {},
    goto: async () => ({ status: () => 200 }),
    waitForTimeout: async () => {},
    title: async () => 'Авторизация',
    url: () => 'https://passport.yandex.ru/pwl-yandex/auth/challenges/email-code',
    close: async () => {},
    locator(selector) {
      if (selector === 'body') return { innerText: async () => 'Мы отправили письмо с кодом на адрес' };
      const visible = selector.includes('input[aria-label*="code" i]');
      return { count: async () => visible ? 1 : 0, nth: () => ({ isVisible: async () => true }) };
    },
    evaluate: async () => [],
  };
  const result = await searchEngine({ newPage: async () => page }, 'yandex', 'исходный запрос');
  assert.equal(result.status, 'verification_required');
});

test('a SERP header Sign in is not a login event without a visible form', async () => {
  const page = {
    route: async () => {},
    goto: async () => ({ status: () => 200 }),
    waitForTimeout: async () => {},
    title: async () => 'Search',
    url: () => 'https://www.google.com/search?q=example',
    close: async () => {},
    locator(selector) {
      if (selector === 'body') return { innerText: async () => 'Sign in Search results' };
      return { count: async () => 0 };
    },
    evaluate: async fn => String(fn).includes('#search .MjjYud') ? false : [],
  };
  const result = await searchEngine({ newPage: async () => page }, 'google', 'example');
  assert.equal(result.status, 'empty');
});

function accountPage(account = 'assistant@example.invalid', options = {}) {
  const visits = [];
  let current = '';
  return {
    visits,
    route: async () => {},
    context: () => ({}),
    goto: async url => { visits.push(url); current = url; return { status: () => options.status ?? 200 }; },
    waitForTimeout: async () => {},
    url: () => options.finalUrl && visits.length === 1 ? options.finalUrl : current,
    title: async () => options.title ?? 'Account',
    evaluate: async () => null,
    locator(selector) {
      if (selector === 'body') return { innerText: async () => options.body ?? 'Account home' };
      if (selector === 'a[aria-label^="Google Account:"]') return {
        all: async () => [{ getAttribute: async () => `Google Account: User (${account})` }],
      };
      if (selector === '[data-testid="profile-card"]') return {
        innerText: async () => options.card ?? `H T\n${account}\nДобавить телефон`,
      };
      return { count: async () => options.login && selector.includes('input[type="email"]') ? 1 : 0,
        nth: () => ({ isVisible: async () => true }) };
    },
  };
}

test('publisher HTTP denial is typed distinctly from navigation and worker failures', async () => {
  const p = accountPage('', {status: 403, body: 'Access restricted by publisher'});
  const row = await extract(p, 'https://example.org/article');
  assert.equal(row.error_code, 'publisher_denied');
  assert.equal(row.content, undefined);
});

test('public Google Cloud documentation does not require account attestation', async () => {
  const url = 'https://docs.cloud.google.com/vpc/network-pricing';
  const page = accountPage('', {body: 'Public pricing document'});
  const row = await extract(page, url);
  assert.deepEqual(page.visits, [url]);
  assert.equal(row.content, 'Public pricing document');
  assert.equal(row.authenticated, undefined);
  assert.equal(row.human_action, undefined);
});

test('public Google Cloud documentation redirect to Google account is refused before reading body', async () => {
  const url = 'https://docs.cloud.google.com/vpc/network-pricing';
  const page = accountPage('', {finalUrl: 'https://accounts.google.com/v3/signin/identifier'});
  let bodyRead = false;
  page.title = async () => { throw Error('redirect title must not be read'); };
  page.locator = () => { bodyRead = true; throw Error('redirect body must not be read'); };
  const row = await extract(page, url);
  assert.deepEqual(page.visits, [url]);
  assert.equal(row.error_code, 'auth_unverified');
  assert.equal(row.content, undefined);
  assert.equal(bodyRead, false);
});

test('protected long page transfers contiguous Unicode offsets under 40k without fragment URLs', async () => {
  const body = 'A'.repeat(39999) + '😀 MIDDLE_MARK ' + 'B'.repeat(31000) + ' DOCUMENT_END';
  const url = 'https://cloud.google.com/vpc/network-pricing';
  let offset = 0;
  const chunks = [];
  do {
    const page = accountPage('assistant@example.invalid', {body});
    const row = await extract(page, url, null, offset);
    assert.deepEqual(page.visits, [url]);
    assert.equal(row.content_offset, offset);
    assert.equal(row.content_total_chars, Array.from(body).length);
    assert.ok(Array.from(row.content).length <= 40000);
    assert.equal(row.next_text_url, undefined);
    chunks.push(row.content);
    offset += Array.from(row.content).length;
  } while (offset < Array.from(body).length);
  assert.equal(chunks.join(''), body);
});

test('same-length page mutation changes the segment snapshot identifier', async () => {
  const url = 'https://docs.cloud.google.com/vpc/network-pricing';
  const a = await extract(accountPage('', {body: 'A'.repeat(49000)}), url);
  const b = await extract(accountPage('', {body: 'B'.repeat(49000)}), url, null, 40000);
  assert.match(a.content_snapshot, /^[a-f0-9]{64}$/);
  assert.notEqual(a.content_snapshot, b.content_snapshot);
  assert.equal(a.content_total_chars, b.content_total_chars);
});

test('Google extract attests exact signed-in account on fresh official page before target', async () => {
  const page = accountPage();
  const url = 'https://www.google.com/search?q=test';
  const row = await extract(page, url);
  assert.deepEqual(page.visits, ['https://myaccount.google.com/', url]);
  assert.equal(row.authenticated, true);
  assert.equal(row.content, 'Account home');
});

test('Yandex and Market use Yandex ID for exact-account attestation', async () => {
  for (const url of ['https://yandex.ru/news', 'https://yandex.kz/news', 'https://ya.ru/', 'https://market.yandex.ru/card/product']) {
    const page = accountPage();
    const row = await extract(page, url);
    assert.equal(page.visits[0], 'https://id.yandex.ru/');
    assert.equal(page.visits[1], url);
    assert.equal(row.authenticated, true);
  }
});

test('account attestation covers configured subdomains but not lookalike hosts', async () => {
  for (const url of ['https://mail.google.com/mail/u/0/', 'https://travel.yandex.ru/']) {
    const page = accountPage();
    const row = await extract(page, url);
    assert.equal(row.authenticated, true);
    assert.equal(page.visits.length, 2);
  }
  const lookalike = accountPage();
  const row = await extract(lookalike, 'https://www.google.com.evil.test/page');
  assert.equal(row.authenticated, undefined);
  assert.equal(lookalike.visits.length, 0); // rejected by public-URL gate, never an account probe.
});

test('wrong Google or Yandex account fails closed before navigating target', async () => {
  for (const url of ['https://google.ru/search?q=test', 'https://market.yandex.ru/card/product']) {
    const page = accountPage('another@example.com');
    const row = await extract(page, url);
    assert.equal(page.visits.length, 1);
    assert.equal(row.authenticated, undefined);
    assert.equal(row.human_action, undefined);
    assert.equal(row.error_code, 'auth_unverified');
  }
});

test('account login form is typed, while generic 403 is not a logout ticket', async () => {
  const url = 'https://www.google.com/search?q=test';
  const login = accountPage('', {finalUrl: 'https://accounts.google.com/v3/signin/identifier',
    title: 'Sign in', body: 'Sign in', login: true});
  const row = await extract(login, url);
  assert.equal(row.human_action, 'login_required');
  assert.equal(login.visits.length, 1);
  const blocked = accountPage('', { status: 403, title: 'Forbidden', body: 'Access denied' });
  const other = await extract(blocked, url);
  assert.equal(other.error_code, 'auth_unverified');
  assert.equal(other.human_action, undefined);
  assert.equal(blocked.visits.length, 1);
});

test('signed-in Google News article redirects to a public publisher as URL-only handoff', async () => {
  const page = accountPage();
  const news = 'https://news.google.com/rss/articles/opaque-token?oc=5';
  const publisher = 'https://example.org/story';
  const originalUrl = page.url;
  page.url = () => page.visits.length > 1 ? publisher : originalUrl();
  page.title = async () => { throw Error('publisher title must not be read during handoff'); };
  const row = await extract(page, news);
  assert.deepEqual(page.visits, ['https://myaccount.google.com/', news]);
  assert.deepEqual(row, { url: news, resolved_url: publisher, authenticated: true });
});

test('Google News waits for a delayed publisher redirect before reading an empty shell', async () => {
  const page = accountPage();
  const news = 'https://news.google.com/rss/articles/opaque-token?oc=5';
  const publisher = 'https://example.org/story';
  let redirected = false;
  const originalUrl = page.url;
  page.url = () => redirected ? publisher : originalUrl();
  page.waitForURL = async (predicate, options) => {
    assert.ok(options.timeout <= 10000);
    redirected = true;
    assert.equal(predicate(new URL(publisher)), true);
  };
  page.title = async () => { throw Error('empty Google News shell should not be read'); };
  const row = await extract(page, news);
  assert.equal(row.resolved_url, publisher);
});

test('Google News cannot hand off to protected, insecure or non-public redirects', async () => {
  const news = 'https://news.google.com/rss/articles/opaque-token?oc=5';
  for (const destination of ['https://mail.google.com/private', 'http://example.org/story',
                             'https://127.0.0.1/private']) {
    const page = accountPage();
    const originalUrl = page.url;
    page.url = () => page.visits.length > 1 ? destination : originalUrl();
    page.title = async () => { throw Error('redirect body must not be read'); };
    const row = await extract(page, news);
    assert.ok(row.error);
    assert.equal(row.resolved_url, undefined);
    assert.equal(row.content, undefined);
  }
});

test('public extract redirected to an account origin refuses body without pre-attestation', async () => {
  for (const finalUrl of ['https://mail.google.com/mail/u/0/',
                          'https://market.yandex.ru/my/orders', 'https://www.ozon.ru/my/orders',
                          'http://www.ozon.ru/my/orders']) {
    let bodyRead = false;
    const page = {
      goto: async () => ({ status: () => 200 }),
      waitForTimeout: async () => {},
      url: () => finalUrl,
      title: async () => { throw Error('account title read'); },
      locator: () => { bodyRead = true; throw Error('account body read'); },
    };
    const row = await extract(page, 'https://example.org/redirect');
    assert.equal(row.error_code, 'auth_unverified');
    assert.equal(row.content, undefined);
    assert.equal(bodyRead, false);
    assert.equal(row.authenticated, undefined);
  }
});
