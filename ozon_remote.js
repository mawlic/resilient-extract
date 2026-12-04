'use strict';
// Sent by the KZ plugin over SSH to node -e; only per-tab lease files are written on rpi5.
const fs = require('node:fs');
const path = require('node:path');
const LEASE_ROOT = process.env.HERMES_OZON_REMOTE_LEASE_DIR || path.join(require('node:os').homedir(), '.cache', 'hermes-ozon-tabs');
// Dedicated Hermes profile; never attach the user's Oleg browser on :9224.
const CDP_ENDPOINT = 'http://127.0.0.1:9226';
const validLease = lease => typeof lease === 'string' && /^[0-9a-f]{32}$/.test(lease);
const validTarget = id => typeof id === 'string' && /^[0-9a-fA-F]{1,64}$/.test(id);
const validContext = id => typeof id === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(id);
const marker = lease => 'about:blank#hermes-ozon-' + lease;
function leasePath(lease, options = {}) {
  if (!validLease(lease)) throw Error('invalid_lease');
  return path.join(options.leaseDir || LEASE_ROOT, lease + '.json');
}
function saveLease(lease, id, options) {
  const file = leasePath(lease, options);
  fs.mkdirSync(path.dirname(file), {recursive: true, mode: 0o700});
  const fd = fs.openSync(file, 'wx', 0o600);
  try { fs.writeSync(fd, JSON.stringify(options.local ? {lease, contextId:id} : {lease, targetId:id})); fs.fsyncSync(fd); }
  finally { fs.closeSync(fd); }
  const dir = fs.openSync(path.dirname(file), 'r');
  try { fs.fsyncSync(dir); } finally { fs.closeSync(dir); }
}

function seedCookies(seedPath) {
  const file = seedPath || process.env.HERMES_OZON_PUBLIC_SEED || path.join(require('node:os').homedir(), '.browser-agent', 'ozon-public-seed.json');
  const stat = fs.lstatSync(file);
  if (!stat.isFile() || (stat.mode & 0o077) !== 0) throw Error('unsafe_seed');
  const seed = JSON.parse(fs.readFileSync(file, 'utf8'));
  const names = ['__Secure-ETC','xcid','__Secure-ext_xcid','__Secure-ab-group','abt_data'];
  if (!Array.isArray(seed.cookies) || seed.cookies.length !== names.length ||
      !names.every(name => seed.cookies.filter(cookie => cookie.name === name &&
        cookie.domain === '.ozon.ru' && cookie.path === '/' &&
        typeof cookie.value === 'string' && cookie.value.length > 0 &&
        !cookie.url).length === 1)) throw Error('unsafe_seed');
  return seed.cookies;
}

async function cleanupLocal(lease, suppliedId, chromium, options) {
  if (suppliedId && !validContext(suppliedId)) throw Error('invalid_context');
  const file = leasePath(lease, options);
  let recorded = '';
  try {
    const record = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (record.lease !== lease || !validContext(record.contextId) ||
        (suppliedId && suppliedId !== record.contextId)) throw Error('lease_mismatch');
    recorded = record.contextId;
  } catch (error) { if (error.code !== 'ENOENT') throw error; }
  const browser = await chromium.connectOverCDP(options.cdpEndpoint, {timeout:5000});
  const session = await browser.newBrowserCDPSession();
  let id = recorded;
  if (!id) {
    // Recover a crash after marking the page but before persisting the context ID.
    const {targetInfos} = await session.send('Target.getTargets');
    const marked = targetInfos.filter(info => info.type === 'page' && info.url === marker(lease));
    if (marked.length > 1) throw Error('ambiguous_marker');
    id = marked[0] && marked[0].browserContextId;
    if (marked.length && !validContext(id)) throw Error('invalid_context');
    if (id && suppliedId && id !== suppliedId) throw Error('lease_mismatch');
  }
  const {browserContextIds} = await session.send('Target.getBrowserContexts');
  if (!recorded && !id && suppliedId && browserContextIds.includes(suppliedId))
    throw Error('lease_mismatch');
  if (id && browserContextIds.includes(id))
    await session.send('Target.disposeBrowserContext', {browserContextId:id});
  if (recorded) fs.unlinkSync(file);
  return {closed:true};
}

async function cleanup(lease, suppliedId, chromium, options = {}) {
  if (options.local) return cleanupLocal(lease, suppliedId, chromium, options);
  const file = leasePath(lease, options);
  if (suppliedId && !validTarget(suppliedId)) throw Error('invalid_target');
  const browser = await chromium.connectOverCDP(options.cdpEndpoint || CDP_ENDPOINT, {timeout: 5000});
  const session = await browser.newBrowserCDPSession();
  let recorded = '';
  try {
    const record = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (record.lease !== lease || !validTarget(record.targetId) ||
        (suppliedId && suppliedId !== record.targetId)) throw Error('lease_mismatch');
    recorded = record.targetId;
  } catch (error) { if (error.code !== 'ENOENT') throw error; }
  const {targetInfos} = await session.send('Target.getTargets');
  const target = recorded
    ? targetInfos.find(info => info.targetId === recorded && info.type === 'page')
    : targetInfos.find(info => info.type === 'page' && info.url === marker(lease));
  if (target) {
    // Never close a supplied ID without a matching on-disk remote lease.
    const result = await session.send('Target.closeTarget', {targetId: target.targetId});
    if (!result.success) throw Error('close_failed');
  }
  if (recorded) fs.unlinkSync(file);
  return {closed: true};
}

function allowed(raw) {
  if (typeof raw !== 'string' || !raw.length || raw.length > 2048 ||
      /[^\x21-\x7e]|\\|%(?![0-9a-fA-F]{2})/.test(raw) || !raw.startsWith('https://')) return false;
  try {
    const url = new URL(raw);
    return (url.hostname === 'ozon.ru' || url.hostname === 'www.ozon.ru') &&
      !url.username && !url.password && (url.port === '' || url.port === '443') &&
      /^https:\/\/(?:www\.)?ozon\.ru(?::443)?(?:[/?#]|$)/.test(raw);
  } catch (_) { return false; }
}

function allowedResource(raw) {
  if (typeof raw !== 'string' || !raw.length || raw.length > 2048 ||
      /[^\x21-\x7e]|\\|%(?![0-9a-fA-F]{2})/.test(raw) || !raw.startsWith('https://')) return false;
  try {
    const url = new URL(raw);
    return ['ozon.ru', 'www.ozon.ru', 'xapi.ozon.ru', 'ir.ozone.ru', 'st.ozone.ru']
      .includes(url.hostname) && !url.username && !url.password &&
      (url.port === '' || url.port === '443') &&
      /^https:\/\/(?:ozon\.ru|www\.ozon\.ru|xapi\.ozon\.ru|ir\.ozone\.ru|st\.ozone\.ru)(?::443)?(?:[/?#]|$)/.test(raw);
  } catch (_) { return false; }
}

async function run(url, chromium, lease, options = {}) {
  if (!allowed(url)) throw Error('url_refused');
  if (!validLease(lease)) throw Error('invalid_lease');
  const cookies = options.local ? seedCookies(options.seedPath) : null;
  // Connect to loopback ONLY; never inspect the user's default profile in local mode.
  const browser = await chromium.connectOverCDP(options.cdpEndpoint || CDP_ENDPOINT, {timeout: 5000});
  const context = options.local ? await browser.newContext({serviceWorkers:'block'}) : browser.contexts()[0];
  if (!context) throw Error('existing_context_unavailable');
  let page;
  let targetId;
  let contextId;
  try {
    if (options.local) {
      await context.addCookies(cookies);
      page = await context.newPage();
      await page.goto(marker(lease));
      const session = await context.newCDPSession(page);
      const info = (await session.send('Target.getTargetInfo')).targetInfo;
      contextId = info && info.browserContextId;
      if (!validContext(contextId)) throw Error('invalid_context');
      saveLease(lease, contextId, options);
      process.stderr.write('OZON_CONTEXT:' + contextId + '\n');
    } else {
    const session = await browser.newBrowserCDPSession();
    // Atomic owner marker at target creation: recovery works even if killed
    // between createTarget and writing the target ID to the remote lease.
    ({targetId} = await session.send('Target.createTarget', {url: marker(lease)}));
    if (!validTarget(targetId)) throw Error('invalid_target');
    saveLease(lease, targetId, options);
    process.stderr.write('OZON_TARGET:' + targetId + '\n');
    if (options.onTarget) options.onTarget(targetId);
    // The Playwright page event can fire while CDP still reports about:blank;
    // polling the unique marker avoids missing that one-shot event.
    const attachedBy = Date.now() + 5000;
    while (!page && Date.now() < attachedBy) {
      page = context.pages().find(p => p.url() === marker(lease));
      if (!page) await new Promise(resolve => setTimeout(resolve, 50));
    }
    if (!page) throw Error('owner_page_unavailable');
    }
    await page.route('**/*', async route => {
      const request = route.request();
      if (!['GET', 'HEAD'].includes(request.method())) return route.abort();
      // Check every intercepted request, not just the main frame.
      if (!request.isNavigationRequest()) {
        return allowedResource(request.url()) ? route.continue() : route.abort();
      }
      let isMain = false;
      try { isMain = request.frame() === page.mainFrame(); } catch (_) {
        // Initial navigation's frame may not exist yet: fail closed.
        return route.abort();
      }
      if (!isMain) return allowed(request.url()) && request.method() === 'GET'
        ? route.continue() : route.abort();
      if (!allowed(request.url()) || request.method() !== 'GET') return route.abort();
      try {
        // maxRedirects=0 makes redirects visible BEFORE the browser follows them;
        // fulfilling the 30x causes a fresh intercepted main-frame request.
        const response = await route.fetch({maxRedirects: 0, timeout: 10000});
        const status = response.status();
        if (status >= 300 && status < 400) {
          const location = response.headers()['location'];
          if (!location || !allowed(new URL(location, request.url()).href)) return route.abort();
        }
        const body = await response.body();
        if (body.length > 2000000) return route.abort();
        return route.fulfill({response, body});
      } catch (_) { return route.abort(); }
    });
    const response = await page.goto(url, {waitUntil: 'domcontentloaded', timeout: 14000});
    if (!response || response.status() !== 200 || !allowed(page.url())) throw Error('navigation_failed');
    // Ozon renders asynchronously; do not wait indefinitely for network idle.
    await page.waitForTimeout(1000);
    if (!allowed(page.url())) throw Error('navigation_refused');
    const payload = await page.evaluate(() => ({
      title: (document.title || '').slice(0, 1000),
      content: ((document.body && document.body.innerText) || '').slice(0, 100001),
    }));
    if (!payload.content.trim()) throw Error('empty_content');
    const opening = (payload.title + ' ' + payload.content.slice(0, 500)).toLowerCase();
    if (['captcha', 'вы не робот', 'подтвердите, что запросы отправляли вы',
         'проверка безопасности', 'доступ ограничен', 'just a moment',
         'verify you are human', 'err_connection', "site can't be reached",
         'не удается получить доступ к сайту'].some(word => opening.includes(word))) {
      throw Error('captcha_or_connection');
    }
    const result = {url: page.url(), title: payload.title, content: payload.content.slice(0, 100000),
                    partial: payload.content.length > 100000, status: response.status()};
    while (Buffer.byteLength(JSON.stringify(result), 'utf8') > 120000) {
      result.content = result.content.slice(0, Math.floor(result.content.length * 0.8));
      result.partial = true;
    }
    return result;
  } finally {
    if (options.local) {
      if (contextId) await cleanup(lease, contextId, chromium, options);
      else await context.close(); // only the newly-created context
    } else if (targetId) await cleanup(lease, targetId, chromium, options);
  }
}

module.exports = {run, allowed, allowedResource, cleanup, seedCookies};
if (!module.parent) {
  // SSH's 27s deadline must not race an unbounded remote CDP operation.
  // The parent owns the durable retry if this hard exit skips finally.
  setTimeout(() => process.exit(124), 20000);
  (async () => {
    try {
      const input = JSON.parse(fs.readFileSync(0, 'utf8'));
      if (input.mode && input.mode !== 'kz-local') throw Error('url_refused');
      const local = input.mode === 'kz-local';
      const {chromium} = require(process.env.HERMES_PLAYWRIGHT_MODULE || 'playwright');
      const options = local ? {
        local: true,
        cdpEndpoint: 'http://127.0.0.1:9228',
        leaseDir: path.join(require('node:os').homedir(), '.browser-agent', 'ozon-kz-leases'),
      } : {};
      if (input.action === 'cleanup') {
        process.stdout.write(JSON.stringify(await cleanup(input.lease, local ? input.contextId : input.targetId, chromium, options)) + '\n',
          () => process.exit(0));
      } else {
        if (!allowed(input.url)) throw Error('url_refused');
        process.stdout.write(JSON.stringify(await run(input.url, chromium, input.lease, options)) + '\n',
          () => process.exit(0));
      }
    } catch (error) {
      // Only fixed error codes leave the node; no URLs, cookies or page text.
      const message = String(error && error.message || '');
      const code = ['captcha_or_connection', 'navigation_failed', 'empty_content', 'url_refused']
        .includes(message) ? message : /ERR_CONNECTION|ERR_NAME_NOT_RESOLVED|net::ERR|Timeout/i.test(message)
          ? 'connection_failed' : 'remote_failure';
      process.stdout.write(JSON.stringify({error: code}) + '\n', () => process.exit(1));
    }
  })();
}
