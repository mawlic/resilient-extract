// Connect to the existing Firecrawl Playwright Chromium binary's persistent local process.
// Each invocation creates its own tab and closes it; existing agent-owned noVNC tabs remain.
const { chromium } = require(process.env?.HERMES_PLAYWRIGHT_MODULE || 'playwright');
const fs = require('node:fs');
const net = require('node:net');
const dns = require('node:dns').promises;
const crypto = require('node:crypto');

async function recordOwnedPage(page) {
  const lease = process.env.HERMES_WEB_TAB_LEASE;
  if (!lease) return;
  const cdp = await page.context().newCDPSession(page);
  try {
    const { targetInfo } = await cdp.send('Target.getTargetInfo');
    const id = targetInfo?.targetId;
    if (!/^[0-9a-f]{32}$/i.test(id || '')) throw new Error('Could not identify worker-owned tab');
    // Parent created this private file before spawning us. Record the tab BEFORE
    // navigation; even a killed worker leaves an exact ID for the janitor.
    fs.appendFileSync(lease, id + '\n', { encoding: 'ascii' });
  } finally {
    await cdp.detach();
  }
}

function privateHost(host) {
  const h = host.toLowerCase().replace(/^\[|\]$/g, '');
  if (h === 'localhost' || h.endsWith('.localhost') || h.endsWith('.local') || h.endsWith('.internal')) return true;
  if (net.isIP(h) === 4) {
    const p = h.split('.').map(Number);
    return p[0] === 0 || p[0] === 10 || p[0] === 127 || p[0] >= 224 ||
      (p[0] === 100 && p[1] >= 64 && p[1] <= 127) ||
      (p[0] === 169 && p[1] === 254) || (p[0] === 172 && p[1] >= 16 && p[1] <= 31) ||
      (p[0] === 192 && p[1] === 168) || (p[0] === 198 && (p[1] === 18 || p[1] === 19));
  }
  if (net.isIP(h) === 6) return h === '::1' || h === '::' || h.startsWith('fc') || h.startsWith('fd') || h.startsWith('fe80:') || h.startsWith('::ffff:') || h.startsWith('2001:2:');
  return false;
}

async function publicUrl(value) {
  let u;
  try { u = new URL(value); } catch { return false; }
  if (!['http:', 'https:'].includes(u.protocol) || u.username || u.password || privateHost(u.hostname)) return false;
  try {
    const records = await dns.lookup(u.hostname, { all: true });
    return records.length > 0 && records.every(r => !privateHost(r.address) || (
      (((process.env?.HERMES_BROWSER_FAKE_IP_RANGES || '').split(',').includes('198.18.0.0/15') &&
        net.isIP(r.address) === 4 && /^198\.(18|19)\./.test(r.address)) ||
       ((process.env?.HERMES_BROWSER_FAKE_IP_RANGES || '').split(',').includes('2001:2::/48') &&
        net.isIP(r.address) === 6 && r.address.toLowerCase().startsWith('2001:2:')))));
  } catch { return false; }
}

function challenge(title, body) {
  return /just a moment|checking your browser|verify you are human|you've been blocked|подтвердите, что запросы отправляли вы/i.test(`${title} ${body.slice(0, 1000)}`);
}

function organicUrl(value) {
  let u;
  try { u = new URL(value); } catch { return false; }
  const host = u.hostname.toLowerCase();
  const pathname = u.pathname.toLowerCase();
  if (/^(yabs|an)\.yandex\./.test(host)) return false;
  if (/^(?:[^.]+\.)*yandex\.(?:ru|kz|com)$/.test(host) &&
      /^\/(?:an|clck|search)(?:\/|$)/.test(pathname)) return false;
  if (/^(?:[^.]+\.)*google\.(?:com|ru)$/.test(host) &&
      /^\/(?:aclk|url|goto|search)(?:\/|$)/.test(pathname)) return false;
  return true;
}

async function guardNavigation(page) {
  await page.route('**/*', async route => {
    const req = route.request();
    if (req.isNavigationRequest() && !await publicUrl(req.url())) return route.abort('blockedbyclient');
    return route.continue();
  });
}

async function searchEngine(context, engine, query) {
  let page;
  try {
    page = await context.newPage();
    await recordOwnedPage(page);
    await guardNavigation(page);
    const url = engine === 'yandex'
      ? 'https://yandex.kz/search/?text=' + encodeURIComponent(query)
      : 'https://www.google.com/search?hl=en&num=20&q=' + encodeURIComponent(query);
    const response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    if (response?.status() < 400 && typeof page.waitForFunction === 'function') {
      await page.waitForFunction(() => {
        const body = (document.body?.innerText || '').slice(0, 4000);
        return Boolean(document.querySelector('li.serp-item, .Organic, a:has(h3)')) ||
          /ничего не нашлось|ничего не найдено|did not match any documents|no results found for|verify you are human|captcha/i.test(body);
      }, null, { timeout: 3500 }).catch(() => {});
    }
    const title = await page.title();
    const body = await page.locator('body').innerText({ timeout: 8000 });
    const status = response?.status();
    const authOrigin = engine === 'google' ? 'https://accounts.google.com' : 'https://passport.yandex.ru';
    if (new URL(page.url()).origin === authOrigin) {
      const action = await pageHumanAction(page, page.url(), title, body);
      if (action === 'login_required' || action === 'verification_required')
        return { results: [], status: action };
    }
    const challengePage = challenge(title, body) || /google\.com\/sorry|captcha/i.test(page.url());
    if (challengePage && !await publicUrl(page.url())) return { results: [], status: 'error' };
    if (challengePage) {
      let action = null;
      try { action = await pageHumanAction(page, page.url(), title, body); } catch {}
      if (status >= 400 && action !== 'captcha') return { results: [], status: 'error' };
      return { results: [], status: 'challenge', ...(action === 'captcha' ? { human_action: 'captcha' } : {}) };
    }
    if (status >= 400) return { results: [], status: 'error' };
    const rows = engine === 'yandex'
      ? await page.evaluate(() => [...document.querySelectorAll('li.serp-item, .Organic')].map(li => {
          const a = li.querySelector('a.OrganicTitle-Link, h2 a, a:has(h2)');
          if (!a || /^(Реклама|Ad\b|Sponsored\b)/i.test((li.innerText || '').trim())) return null;
          const snip = li.querySelector('.OrganicTextContentSpan, .Organic-ContentWrapper');
          return { url: a.href, title: (a.innerText || '').trim(), snippet: (snip?.innerText || '').trim() };
        }).filter(Boolean))
      : await page.evaluate(() => [...document.querySelectorAll('a:has(h3)')].map(a => ({
          url: a.href, title: (a.querySelector('h3')?.innerText || '').trim(),
          snippet: (a.closest('div.MjjYud')?.innerText || '').trim().slice(0, 300),
        })));
    const resolved = await Promise.all(rows.slice(0, 20).map(async r => {
      const isGoogleGoto = engine === 'google' && /^https:\/\/www\.google\.com\/goto\?/.test(r.url || '');
      if (!r.url || !r.title || (!isGoogleGoto && !organicUrl(r.url))) return null;
      if (/^(Sponsored\b|Ad\b|Реклама\b)/i.test((r.snippet || '').trim())) return null;
      let destination = r.url;
      if (isGoogleGoto) {
        try {
          const response = await page.request.get(destination, { maxRedirects: 0, timeout: 3500 });
          if (response.status() !== 302) return null;
          destination = response.headers().location || '';
        } catch { return null; }
      }
      if (!organicUrl(destination) || !await publicUrl(destination)) return null;
      return { url: destination, title: r.title.slice(0, 180), snippet: (r.snippet || '').slice(0, 300), engine };
    }));
    const results = [];
    for (const r of resolved) {
      if (!r || results.some(x => x.url === r.url)) continue;
      results.push(r);
      if (results.length >= 10) break;
    }
    const noMatch = /ничего не нашлось|ничего не найдено|did not match any documents|no results found for/i.test(`${title} ${body}`);
    const resultContainer = !results.length && !noMatch && await page.evaluate(() => Boolean(
      document.querySelector('li.serp-item, .Organic, #search .MjjYud, #search a:has(h3)')));
    return { results, status: results.length ? 'ok' : noMatch ? 'no-match' : resultContainer ? 'parser_gap' : 'empty' };
  } catch (error) {
    // A SERP tab lost during concurrent search participates in the bounded
    // CDP readiness recovery only when both engines fail that way.
    const code = /Target closed/i.test(String(error)) ? 'cdp_unavailable' : classifyWorkerError(error);
    process.stderr.write(`${engine} search: ${code}\n`);
    return { results: [], status: code === 'cdp_unavailable' ? code : 'error' };
  } finally {
    if (page) await page.close().catch(() => {});
  }
}

function broaderQuery(query) {
  // Keep a site's domain constraint; only drop an over-specific path.
  const varied = query.replace(/(^|\s)site:([a-z0-9.-]+\.[a-z]{2,})\/[^\s]*/i, '$1site:$2');
  return varied === query ? null : varied;
}

async function search(context, query) {
  const selected = process.env?.HERMES_BROWSER_SEARCH_ENGINES;
  const engines = selected ? [...new Set(selected.split(',').map(x => x.trim()))] : ['yandex', 'google'];
  if (!engines.length || engines.some(e => !['google','yandex'].includes(e)))
    return {error:'Invalid browser search engines configuration', results:[], engine_status:{}};
  const first = await Promise.all(engines.map(engine => searchEngine(context, engine, query)));
  const engine_status = Object.fromEntries(engines.map((engine, i) => [engine, first[i].status]));
  const engine_human_action = Object.fromEntries(engines.flatMap((engine, i) =>
    first[i].human_action === 'captcha' ? [[engine, 'captcha']] : []));
  let results = first.flatMap(x => x.results);
  let searchedQuery;
  let second = [];
  const varied = !results.length && first.some(x => x.status === 'no-match') && broaderQuery(query);
  if (varied) {
    // One recovery round at most, and never re-query a challenged engine.
    const eligible = engines.filter((_, i) => first[i].status === 'no-match');
    second = await Promise.all(eligible.map(engine => searchEngine(context, engine, varied)));
    eligible.forEach((engine, i) => {
      engine_status[engine] = second[i].status;
      if (second[i].human_action === 'captcha') engine_human_action[engine] = 'captcha';
    });
    results = second.flatMap(x => x.results);
    searchedQuery = varied;
  }
  if (!results.length && engines.every(engine => engine_status[engine] === 'cdp_unavailable'))
    return { error: 'Local browser search failed: cdp_unavailable', error_code: 'cdp_unavailable',
      results: [], engine_status };
  return { results, engine_status, ...(Object.keys(engine_human_action).length ? { engine_human_action } : {}),
    ...(searchedQuery ? { searched_query: searchedQuery } : {}),
    ...(!results.length && [...first, ...second].some(x => x.status === 'challenge') ? { challenge: true } : {}) };
}

function isRedditThread(value) {
  try {
    const u = new URL(value);
    return /^(www\.)?reddit\.com$/i.test(u.hostname) && /^\/r\/[^/]+\/comments\/[^/]+/i.test(u.pathname);
  } catch { return false; }
}

function xPostIdentity(value) {
  try {
    const u = new URL(value);
    const match = /^\/([^/]+)\/status\/(\d+)\/?$/i.exec(u.pathname);
    return u.protocol === 'https:' && ['x.com', 'www.x.com', 'twitter.com', 'www.twitter.com'].includes(u.hostname) &&
      !u.search && match ? {author: match[1].toLowerCase(), id: match[2]} : null;
  } catch { return null; }
}

// Scope to the top-level discussion list; a nested quote or sidebar is not a reply.
function scanXDiscussionFrame(expectedId) {
  const main = document.querySelector('main');
  const list = main?.querySelector('ul');
  const cards = [], hidden_ids = [];
  let invalid_cards = 0, unrelated_cards = 0;
  for (const li of list?.children || []) {
    if (li.tagName !== 'LI') continue;
    const article = [...li.querySelectorAll('article')].find(a => a.closest('li') === li);
    if (!article) continue;
    const links = [...article.querySelectorAll('a[href]')].filter(a => a.closest('article') === article);
    const ids = links.map(a => /^\/([^/]+)\/status\/(\d+)\/?$/.exec(a.getAttribute('href') || '')).filter(Boolean);
    const match = cards.length === 0 ? ids.find(m => m[2] === expectedId) : ids[0];
    if (!match) { unrelated_cards++; continue; }
    const body = [...article.querySelectorAll('div[dir="auto"].whitespace-pre-wrap')]
      .find(el => el.closest('article') === article)?.innerText?.trim() || '';
    const card = {id: match[2], author: match[1], body};
    if (!article.getClientRects().length) hidden_ids.push(card.id);
    else { cards.push(card); if (!body) invalid_cards++; }
  }
  const text = main?.innerText || '';
  const gate = [...(main?.querySelectorAll('a[href]') || [])].find(a =>
    /continue to x/i.test(a.innerText || '') &&
    /^\/i\/jf\/onboarding\/web\?/.test(a.getAttribute('href') || '') &&
    (a.getAttribute('href') || '').includes(expectedId));
  const counter = main?.querySelector('[role="group"][aria-label*="repl" i]')?.getAttribute('aria-label') || '';
  return {cards, hidden_ids, invalid_cards, unrelated_cards,
    gated: /see all the replies/i.test(text) && Boolean(gate),
    gate_url: gate?.getAttribute('href') || null,
    displayed_replies: Number(/^\s*(\d+)\s+repl/i.exec(counter)?.[1]) || null,
    actionable: [...(main?.querySelectorAll('button') || [])].filter(el =>
      /^(?:show|load|view|see)\s+(?:more\s+)?replies$/i.test((el.innerText || '').trim()) &&
      el.getClientRects().length).length,
    pending: /\bloading (?:replies|posts)\b/i.test(text) ? 1 : 0,
    at_bottom: window.scrollY + window.innerHeight >= document.body.scrollHeight - 5};
}

async function collectXDiscussion(page, requested) {
  const expected = xPostIdentity(requested);
  if (!expected) return {cards: [], certified: false};
  const seen = new Map(), hidden = new Set();
  let last = null, stable = 0, invalid = false;
  for (let pass = 0; pass < 8; pass++) {
    const current = xPostIdentity(page.url());
    if (!current || current.id !== expected.id || current.author !== expected.author) {
      invalid = true; break;
    }
    const frame = await page.evaluate(scanXDiscussionFrame, expected.id);
    if (!frame || !Array.isArray(frame.cards) || !Array.isArray(frame.hidden_ids)) { invalid = true; break; }
    for (const card of frame.cards) {
      if (!/^\d+$/.test(card.id || '') || !/^[\w-]+$/.test(card.author || '') ||
          typeof card.body !== 'string' || !card.body.trim()) invalid = true;
      else seen.set(card.id, card);
    }
    for (const id of frame.hidden_ids) hidden.add(id);
    if (frame.invalid_cards || frame.unrelated_cards || frame.pending || frame.actionable) invalid = true;
    if (frame.at_bottom && last?.at_bottom && seen.size === last.count) stable++;
    else stable = 0;
    last = {...frame, count: seen.size};
    if (stable >= 2) break;
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await page.waitForTimeout(500);
  }
  const final = xPostIdentity(page.url());
  const cards = [...seen.values()];
  const certified = !invalid && stable >= 2 && last?.gated === true &&
    final?.id === expected.id && final?.author === expected.author &&
    cards[0]?.id === expected.id && cards[0]?.author.toLowerCase() === expected.author &&
    [...hidden].every(id => seen.has(id));
  return {cards, certified: Boolean(certified), displayed_replies: last?.displayed_replies || null,
    login_gated_omitted_conversation: Boolean(last?.gated),
    remaining_controls: last?.actionable || 0, unseen_hidden_cards: [...hidden].filter(id => !seen.has(id)).length};
}

async function articleEvidence(page) {
  // Only wait on pages that actually expose an article; generic shells do not
  // incur a fixed readiness delay or become 'full' by virtue of body text.
  const candidate = await page.evaluate(() => Boolean(
    document.querySelector('article, [itemprop="articleBody"], .node--type-news .field--name-body, meta[property="og:type"][content="article"]')));
  if (!candidate) return null;
  await page.waitForFunction(() => {
    const article = document.querySelector('[itemprop="articleBody"], article, .node--type-news .field--name-body');
    return article && (article.innerText || '').trim().length >= 300;
  }, null, { timeout: 4500 }).catch(() => {});
  return page.evaluate(() => {
    const candidates = [...document.querySelectorAll('[itemprop="articleBody"], article, .node--type-news .field--name-body')];
    const pageTitle = (document.title || '').trim().toLowerCase();
    const matchingHeading = node => {
      const schema = node.closest('[itemscope][itemtype*="schema.org/BlogPosting"], ' +
        '[itemscope][itemtype*="schema.org/Article"], [itemscope][itemtype*="schema.org/NewsArticle"]');
      const news = node.closest('.node--type-news');
      const headings = [...(node.querySelectorAll?.('h1') || [])].map(el => (el.innerText || '').trim());
      const match = headings.find(text => text.length >= 5 && pageTitle.includes(text.toLowerCase()));
      return match || (node.querySelector('h1')?.innerText ||
        schema?.querySelector('[itemprop="headline"], h1, h2, h3')?.innerText ||
        news?.querySelector('h1')?.innerText || '').trim();
    };
    const article = candidates.find(node => {
      const heading = matchingHeading(node);
      return heading.length >= 5 && pageTitle.includes(heading.toLowerCase()) &&
        (node.innerText || '').trim().length >= 300;
    }) || document.querySelector('[itemprop="articleBody"], article, .node--type-news .field--name-body');
    if (!article) return null;
    const text = (article.innerText || '').trim();
    const heading = (matchingHeading(article) || document.querySelector('h1')?.innerText || '').trim();
    const links = [...document.querySelectorAll('a[href]')];
    const paginated = Boolean(document.querySelector('link[rel="next"], a[rel="next"], [aria-label*="next page" i]')) ||
      links.some(a => {
        try {
          const dest = new URL(a.href);
          return dest.origin === location.origin && dest.pathname === location.pathname &&
            [...dest.searchParams.keys()].some(key => /^(?:page|p|start|offset)$/i.test(key)) &&
            dest.search !== location.search;
        } catch { return false; }
      });
    const expandable = [...document.querySelectorAll('button, [role="button"], summary')].some(el =>
      /^(?:read|show|load|view)\s+more(?:\s+(?:article|content|text))?$|^(?:читать|показать|загрузить)\s+(?:далее|ещё|еще|полностью)$/i.test((el.innerText || '').trim()) &&
      el.getClientRects().length > 0) || Boolean(article.querySelector('[hidden], details:not([open])'));
    return { heading, length: text.length, beginning: text.slice(0, 30), ending: text.slice(-80), paginated, expandable };
  });
}

function loginOrConsentShell(title, content) {
  return content.length < 1200 && /^(welcome to reddit|log in to x|sign in to x|log in|sign in|consent required|cookie consent)\b/i.test(title.trim());
}

// Only a visible intervention, not a generic nav-bar "Войти" or 403, asks the
// person to act. Never return form values or page text with this signal.
function humanIntervention(finalUrl, title, content, fields) {
  const short = content.length < 2000;
  const top = `${title} ${content.slice(0, 500)}`;
  if (fields.captcha && /verify you are human|captcha|я не робот|вы не робот|smartcaptcha|проверка, что вы человек/i.test(top)) return 'captcha';
  if (short && fields.otp && /код подтверждения|одноразов|подтвердите вход|письмо с кодом|two.factor|2fa|verification code|one.time code|code from email/i.test(top)) return 'verification_required';
  let path = '';
  try { path = new URL(finalUrl).pathname; } catch {}
  if (short && (fields.password || fields.identifier) &&
      (/войти|вход|авторизац|log in|sign in|sign-in/i.test(title) || /^\/(?:auth|login|signin)(?:\/|$)/i.test(path))) return 'login_required';
  return null;
}

async function visibleControl(page, selector) {
  const locator = page.locator(selector);
  const count = Math.min(await locator.count(), 4);
  for (let index = 0; index < count; index++) {
    if (await locator.nth(index).isVisible()) return true;
  }
  return false;
}

async function pageHumanAction(page, finalUrl, title, content) {
  const top = `${title} ${content.slice(0, 500)}`;
  if (!(challenge(title, content) || /captcha|я не робот|вы не робот|smartcaptcha/i.test(top) ||
        (content.length < 2000 && /войти|вход|авторизац|sign in|log in|код подтверждения|verification code|двухфакторн|одноразов/i.test(top)))) return null;
  const fields = {
    captcha: await visibleControl(page, 'iframe[src*="recaptcha"],iframe[src*="hcaptcha"],iframe[src*="smartcaptcha"],iframe[src*="challenges.cloudflare.com"],[data-sitekey]'),
    otp: await visibleControl(page, 'input[autocomplete="one-time-code"],input[name*="otp" i],input[id*="otp" i],input[aria-label*="code" i]'),
    password: await visibleControl(page, 'input[type="password"]'),
    identifier: await visibleControl(page, 'input[type="email"],input[type="tel"],input[autocomplete="username"]'),
  };
  return humanIntervention(finalUrl, title, content, fields);
}

async function expandRedditReplies(page, threadUrl, { maxClicks = 8, maxMillis = 8500,
  maxBody = 35000, skipStalled = false, prioritizeParents = [] } = {}) {
  // Reddit duplicates each control in an aria-hidden button. getByRole skips
  // those clones and cannot match login/subscribe buttons by accident.
  const controls = page.getByRole('button', { name: /^\d+\s+more\s+repl(?:y|ies)$/i });
  const expected = new URL(threadUrl);
  const thread = /^\/r\/([a-z0-9_]+)\/comments\/([a-z0-9]+)/i.exec(expected.pathname);
  const topControls = thread ? page.locator(
    `faceplate-partial[src*="/svc/shreddit/more-comments/r/${thread[1]}/t3_${thread[2]}"][src*="top-level=1"]`)
    .getByRole('button', { name: /^View more comments$/i }) : null;
  const start = Date.now();
  let clicks = 0;
  let stalled = 0;
  let cursor = 0;
  // Full body.innerText at every step grows quadratically on large threads.
  const progress = () => page.evaluate(() => document.querySelectorAll('shreddit-comment[thingid]').length +
    (document.body?.textContent?.length || 0));
  while (topControls && clicks < maxClicks && Date.now() - start < maxMillis &&
         await topControls.count()) {
    const count = await topControls.count();
    const before = await progress();
    try { await topControls.first().click({ timeout: 2200 }); } catch { break; }
    clicks++;
    await page.waitForTimeout(150);
    await page.waitForFunction(previous => document.querySelectorAll('shreddit-comment[thingid]').length +
      (document.body?.textContent?.length || 0) > previous, before, { timeout: 1400 }).catch(() => {});
    const current = new URL(page.url());
    if (current.origin !== expected.origin || current.pathname !== expected.pathname)
      return { error: 'Reddit top-level click navigated away from thread' };
    const after = await progress();
    if ((after <= before && await topControls.count() >= count) || after >= maxBody) break;
  }
  for (const parent of prioritizeParents) {
    if (!/^t1_[a-z0-9]+$/i.test(parent)) continue;
    if (clicks >= maxClicks || Date.now() - start >= maxMillis) break;
    const target = page.locator(`shreddit-comment[thingid="${parent}"]`).getByRole('button',
      { name: /^\d+\s+more\s+repl(?:y|ies)$/i });
    let tries = 0;
    while (tries++ < 3 && await target.count() && clicks < maxClicks && Date.now() - start < maxMillis) {
      const before = await progress();
      try { await target.first().click({ timeout: 2200 }); } catch { break; }
      clicks++;
      await page.waitForTimeout(150);
      const current = new URL(page.url());
      if (current.origin !== expected.origin || current.pathname !== expected.pathname)
        return { error: 'Reddit reply click navigated away from thread' };
      const after = await progress();
      if (after <= before || after >= maxBody) break;
    }
  }
  if (maxClicks >= 80) {
    let stalledBatches = 0;
    while (clicks < maxClicks && Date.now() - start < maxMillis) {
      const before = await progress();
      const batch = await page.evaluate(() => {
        const buttons = [...document.querySelectorAll('shreddit-comment[thingid] button')]
          .filter(button => button.getClientRects().length &&
            !button.closest('[aria-hidden="true"], [hidden]') &&
            /^\d+\s+more\s+repl(?:y|ies)$/i.test((button.textContent || '').trim()));
        const parents = new Set();
        let clicked = 0;
        for (const button of buttons) {
          const parent = button.closest('shreddit-comment[thingid]')?.getAttribute('thingid');
          if (!/^t1_[a-z0-9]+$/i.test(parent || '') || parents.has(parent)) continue;
          parents.add(parent);
          button.click();
          if (++clicked >= 8) break;
        }
        return clicked;
      });
      if (!Number.isSafeInteger(batch) || batch <= 0) break;
      clicks += Math.min(batch, maxClicks - clicks);
      await page.waitForTimeout(550);
      await page.waitForFunction(previous => document.querySelectorAll('shreddit-comment[thingid]').length +
        (document.body?.textContent?.length || 0) > previous, before, {timeout: 2200}).catch(() => {});
      const current = new URL(page.url());
      if (current.origin !== expected.origin || current.pathname !== expected.pathname)
        return {error: 'Reddit reply click navigated away from thread'};
      const after = await progress();
      if (after >= maxBody || ++stalledBatches >= 3 && after <= before) break;
      if (after > before) stalledBatches = 0;
    }
  }
  while (clicks < maxClicks && Date.now() - start < maxMillis && await controls.count()) {
    const count = await controls.count();
    if (cursor >= count) break;
    const before = await progress();
    try {
      await (skipStalled ? controls.nth(cursor) : controls.first()).click({ timeout: 2200 });
    } catch {
      if (!skipStalled) break;
      cursor++;
      continue;
    }
    clicks++;
    await page.waitForTimeout(150);
    const current = new URL(page.url());
    const expected = new URL(threadUrl);
    if (current.origin !== expected.origin || current.pathname !== expected.pathname) {
      return { error: 'Reddit reply click navigated away from thread' };
    }
    const after = await progress();
    const countAfter = await controls.count();
    const progressed = after > before || countAfter < count;
    if (skipStalled) cursor = progressed ? 0 : cursor + 1;
    else stalled = !progressed ? stalled + 1 : 0;
    if ((!skipStalled && stalled >= 2) || after >= maxBody) break;
  }
  return { expanded_replies_controls: clicks,
    remaining_more_replies: await controls.count() + (topControls ? await topControls.count() : 0) };
}

async function redditEvidence(page) {
  return page.evaluate(() => {
    const visible = el => Boolean(el && el.getClientRects().length &&
      !el.closest('[aria-hidden="true"], [hidden]'));
    const replies = [...document.querySelectorAll('shreddit-comment[thingid], article[data-testid="comment"]')]
      .filter(visible).map(el => {
        const author = (el.getAttribute('author') || el.querySelector('[data-testid="comment_author_link"]')?.textContent || '').trim().replace(/^u\//i, '');
        const body = [...el.querySelectorAll('[slot="comment"], [data-testid="comment-body"], [data-testid="comment-content"], .md')]
          .filter(node => visible(node) &&
            node.closest('shreddit-comment[thingid], article[data-testid="comment"]') === el)
          .map(node => node.innerText || '').join(' ').trim();
        return { id: (el.getAttribute('thingid') || '').replace(/^t1_/i, '').toLowerCase(),
          parent_id: (el.getAttribute('parentid') || '').toLowerCase(), author, body };
      });
    const post = document.querySelector('shreddit-post[comment-count]');
    const raw = post?.getAttribute('comment-count');
    const commentCount = raw != null && /^\d+$/.test(raw) ? Number(raw) : null;
    const domIds = [...document.querySelectorAll('shreddit-comment[thingid]')]
      .map(el => String(el.getAttribute('thingid') || '').replace(/^t1_/i, '').toLowerCase());
    const pendingLoaders = [...document.querySelectorAll('faceplate-partial[src*="/svc/shreddit/more-comments/"]')]
      .filter(el => visible(el) && /loading|pending/i.test(el.getAttribute('status') || '')).length;
    return { replies, domIds, commentCount, pendingLoaders };
  });
}

// This function runs in the page as well as in fixture tests. It does not move
// credentials or raw partial HTML outside the owned browser worker.
function scanRedditPartials(source) {
  const doc = typeof source === 'string' ? new DOMParser().parseFromString(source, 'text/html') : (source || document);
  const comments = [...doc.querySelectorAll('shreddit-comment[thingid]')].map(el => {
    const id = String(el.getAttribute('thingid') || '').toLowerCase();
    const author = String(el.getAttribute('author') || '').trim();
    const parent_id = String(el.getAttribute('parentid') || '').toLowerCase();
    const body = [...el.querySelectorAll('[slot="comment"], [data-testid="comment-body"], [data-testid="comment-content"], .md')]
      .filter(node => node.closest('shreddit-comment[thingid]') === el)
      .map(node => node.textContent || '').join(' ').trim();
    const tombstone = /^\[(deleted|removed)\]$/i.exec(author) || /^\[(deleted|removed)\]$/i.exec(body);
    const media = el.querySelector('img, video, shreddit-media-lightbox, gallery-carousel');
    const state = tombstone ? tombstone[1].toLowerCase() :
      !body && media?.closest('shreddit-comment[thingid]') === el ? 'media' : 'active';
    return {id, parent_id, author: state === 'active' ? author : '',
      body: state === 'active' ? body : '', state};
  });
  const partials = [...doc.querySelectorAll('faceplate-partial[src][method="post"]')]
    .filter(el => String(el.getAttribute('src') || '').includes('/svc/shreddit/more-comments/'))
    .map(el => ({src: el.getAttribute('src'), cursor: el.querySelector('input[name="cursor"]')?.value || '',
      actionable: /^(?:\d+\s+more\s+repl(?:y|ies)|View more comments)$/i.test(
        (el.querySelector('button')?.textContent || '').trim())}));
  return {comments, partials};
}

// Reddit can render a slotted reply button that Playwright's accessibility
// role locator cannot see, even though it is visible and clickable in the DOM.
// Click only an actionable loader belonging to the verified current thread.
function clickRedditMore(routePath) {
  for (const partial of document.querySelectorAll('faceplate-partial[src][method="post"]')) {
    let target;
    try { target = new URL(partial.getAttribute('src'), location.origin); }
    catch { continue; }
    if (target.origin !== location.origin || target.pathname.toLowerCase() !== routePath) continue;
    for (const button of partial.querySelectorAll('button')) {
      if (button.getClientRects().length &&
          !button.closest('[aria-hidden="true"], [hidden]') &&
          /^\d+\s+more\s+repl(?:y|ies)$/i.test((button.textContent || '').trim())) {
        button.click();
        return true;
      }
    }
  }
  return false;
}

// Exact same-thread UI partials, under the SAME cookie-sharing CDP context.
// Every incomplete/ambiguous branch prevents certification; no comment-count heuristic.
async function traverseRedditPartials(page, url, {maxRequests = Infinity, maxMillis = 130000,
  maxTotalHtml = 64000000, knownBodies = new Map(), resume = null} = {}) {
  const thread = /^\/r\/([a-z0-9_]+)\/comments\/([a-z0-9]+)(?:\/|$)/i.exec(new URL(url).pathname);
  if (!thread) return {complete: false, comments: [], ids: [], requests: 0, remaining: 1, error: true};
  const route = `/svc/shreddit/more-comments/r/${thread[1].toLowerCase()}/t3_${thread[2].toLowerCase()}`;
  const origin = 'https://www.reddit.com';
  const comments = new Map(), queue = [], visited = new Set(), missingCursors = new Set();
  let error = false, requests = 0, captured = null, settled = false, totalHtml = 0;
  let pagePlaceholderCards = 0, fragmentPlaceholderCards = 0;
  const failureKinds = {invalidCard: 0, placeholderOverlap: 0, invalidCursor: 0, csrf: 0,
    statusOrType: 0, oversized: 0, exception: 0};
  const started = Date.now();
  const sameThread = () => {
    try {
      const current = new URL(page.url());
      return current.origin === origin &&
        /^\/r\/([a-z0-9_]+)\/comments\/([a-z0-9]+)(?:\/|$)/i.exec(current.pathname)?.slice(1,3)
          .every((part, index) => part.toLowerCase() === thread[index + 1].toLowerCase());
    } catch { return false; }
  };
  const validTarget = src => {
    try {
      const target = new URL(src, origin);
      return target.origin === origin && target.pathname.toLowerCase() === route &&
        !target.username && !target.password && !target.hash ? target.href : null;
    } catch { return null; }
  };
  if (resume) {
    // Resume state is kept only in the provider process's private memory and
    // returned to this worker over stdin. No CSRF/cookies are persisted: a
    // fresh genuine UI click re-captures CSRF in this new owned tab.
    if (resume.route !== route || !Array.isArray(resume.queue) || !Array.isArray(resume.visited) ||
        !Array.isArray(resume.comments) || !Array.isArray(resume.missingCursors) ||
        resume.queue.length > 100000 || resume.visited.length > 100000 || resume.comments.length > 100000 ||
        resume.queue.some(p => !validTarget(p.src) || !p.cursor || p.cursor.length > 8192) ||
        resume.visited.some(key => typeof key !== 'string' || key.length > 10000 ||
          !validTarget(key.split('|')[0])) ||
        resume.comments.some(row => !/^[a-z0-9]+$/.test(row.id || ''))) {
      return {complete: false, comments: [], ids: [], requests: 0, remaining: 1, error: true};
    }
    queue.push(...resume.queue);
    resume.visited.forEach(key => visited.add(key));
    resume.comments.forEach(row => comments.set(row.id, row));
    resume.missingCursors.forEach(key => missingCursors.add(key));
    pagePlaceholderCards = resume.pagePlaceholderCards || 0;
    fragmentPlaceholderCards = resume.fragmentPlaceholderCards || 0;
    totalHtml = 0; // The response-byte budget resets for each bounded segment.
  }
  const ingest = (batch, fromPage = false) => {
    // Before the first POST each page scan is a complete current DOM snapshot.
    // A transient cursorless loader can acquire its cursor after scrolling;
    // do not retain that obsolete page-only ambiguity. Fragment ambiguities
    // (after requests begin) are never cleared by a later page snapshot.
    if (fromPage && requests === 0 && !resume) missingCursors.clear();
    let snapshotPlaceholders = 0;
    for (const row of batch.comments || []) {
      if (row.id === 't1_deleted' || row.id === 't1_removed') {
        if (fromPage) snapshotPlaceholders++;
        else fragmentPlaceholderCards++;
        continue;
      }
      if (!/^t1_[a-z0-9]+$/.test(row.id) || (row.parent_id && !/^(?:t1|t3)_[a-z0-9]+$/.test(row.parent_id))) {
        error = true; failureKinds.invalidCard++; continue;
      }
      const id = row.id.slice(3), previous = comments.get(id);
      if (!previous || (!previous.body && row.body) || (previous.state === 'active' && row.state !== 'active'))
        comments.set(id, {id, parent_id: row.parent_id, author: row.author, body: row.body, state: row.state});
    }
    if (fromPage) pagePlaceholderCards = Math.max(pagePlaceholderCards, snapshotPlaceholders);
    for (const partial of batch.partials || []) {
      const target = validTarget(partial.src);
      if (!target || partial.cursor.length > 8192) {
        error = true; failureKinds.invalidCursor++;
      } else if (!partial.cursor) {
        if (partial.actionable) missingCursors.add(target);
      } else queue.push(partial);
    }
  };
  const onRequest = request => {
    if (request.method() !== 'POST' || !validTarget(request.url())) return;
    const form = new URLSearchParams(request.postData() || '');
    const csrf = form.get('csrf_token');
    if (csrf && csrf.length <= 4096 && form.get('cursor'))
      captured = {csrf, version: request.headers()['x-reddit-client-version'] || ''};
  };
  page.on?.('request', onRequest);
  try {
    // The genuine UI click supplies its current CSRF and client-version headers.
    // The top-level loader appears only after scrolling beyond the first batch.
    ingest(await page.evaluate(scanRedditPartials), true);
    const button = page.getByRole('button', {name: /^\d+\s+more\s+repl(?:y|ies)$/i});
    if (await button.count()) {
      try { await button.first().click({timeout: 5000}); await page.waitForTimeout(500); }
      catch { error = true; }
    }
    for (let pass = 0; pass < 4; pass++) {
      await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
      await page.waitForTimeout(500);
      if (!sameThread()) {
        error = true; failureKinds.exception++; break;
      }
      ingest(await page.evaluate(scanRedditPartials), true);
    }
    // A reply control may arrive only after scrolling. Acquire CSRF from the
    // real same-tab UI before POSTing the now-visible cursor; never synthesize it.
    if (!captured && !error && await button.count()) {
      try {
        await button.first().click({timeout: 5000});
        await page.waitForTimeout(500);
        if (!sameThread()) {error = true; failureKinds.exception++;}
        else ingest(await page.evaluate(scanRedditPartials), true);
      } catch { error = true; }
    }
    if (!captured && !error && (queue.length || missingCursors.size)) {
      for (let pass = 0; pass < 4 && !captured; pass++) {
        const clicked = await page.evaluate(clickRedditMore, route);
        if (clicked) {
          await page.waitForTimeout(500);
          if (!sameThread()) {error = true; failureKinds.exception++;}
          else ingest(await page.evaluate(scanRedditPartials), true);
          break;
        }
        await page.waitForTimeout(500);
      }
    }
    if (!captured || !captured.csrf || error) {
      // A signed-in, fully rendered small thread may have no "more" control to
      // click. After the bottom-scroll census, no cursor means there is no POST
      // requiring CSRF; all observed ID-backed cards still need their own body.
      const rows = [...comments.values()];
      const missingBodies = rows.filter(row => row.state === 'active' && !row.body &&
        !(typeof knownBodies.get(row.id) === 'string' && knownBodies.get(row.id).trim())).length;
      const noControls = !resume && !captured && !error && !queue.length && !missingCursors.size &&
        !missingBodies && sameThread();
      if (!captured?.csrf && !noControls) failureKinds.csrf++;
      return {complete: noControls, comments: rows, ids: [...comments.keys()],
        cardCount: comments.size + pagePlaceholderCards, placeholderCards: pagePlaceholderCards,
        cardCensusCertified: noControls,
        requests, missingBodies, missingCursors: missingCursors.size,
        remaining: noControls ? 0 : Math.max(1, queue.length + missingBodies),
        error: !noControls, failureKinds};
    }
    while (queue.length && requests < maxRequests && Date.now() - started < maxMillis) {
      if (!sameThread()) {error = true; failureKinds.exception++; break;}
      const partial = queue.shift();
      const target = validTarget(partial.src);
      if (!target || !partial.cursor) { error = true; continue; }
      const key = target + '|' + partial.cursor;
      if (visited.has(key)) continue;
      visited.add(key);
      try {
        const res = await page.context().request.post(target, {form: {cursor: partial.cursor, csrf_token: captured.csrf},
          headers: {accept: 'text/vnd.reddit.partial+html, text/html;q=0.9',
            ...(captured.version ? {'x-reddit-client-version': captured.version} : {})},
          timeout: 10000, maxRedirects: 0});
        requests++;
        if (res.status() !== 200 || !/^text\/vnd\.reddit\.partial\+html\b/i.test(res.headers()['content-type'] || '')) {
          error = true; failureKinds.statusOrType++; continue;
        }
        const html = await res.text();
        totalHtml += html.length;
        if (html.length > 12000000) {
          error = true; failureKinds.oversized++; break;
        }
        ingest(await page.evaluate(scanRedditPartials, html));
        // The just-read fragment is already ingested. Resume any remaining
        // queue in a fresh call instead of labelling byte-budget exhaustion
        // an irreparable incomplete thread.
        if (totalHtml >= maxTotalHtml) break;
      } catch { error = true; failureKinds.exception++; }
      if (queue.length) await page.waitForTimeout(80);
    }
    queue.splice(0, queue.length, ...queue.filter(p => !visited.has(validTarget(p.src) + '|' + p.cursor)));
    // A placeholder in both the page and a cursor fragment may be the same
    // physical card. Keep the verified ID-backed bodies, but do not claim a
    // physical card count when these unkeyed placeholders cannot be de-overlapped.
    if (pagePlaceholderCards && fragmentPlaceholderCards) failureKinds.placeholderOverlap++;
    settled = !queue.length && !missingCursors.size && !error && sameThread() &&
      (requests > 0 || visited.size > 0);
  } catch { error = true; failureKinds.exception++; }
  finally { page.off?.('request', onRequest); }
  const rows = [...comments.values()];
  const missingBodies = rows.filter(row => row.state === 'active' && !row.body &&
    !(typeof knownBodies.get(row.id) === 'string' && knownBodies.get(row.id).trim())).length;
  const placeholderCards = pagePlaceholderCards + fragmentPlaceholderCards;
  const cardCensusCertified = !failureKinds.placeholderOverlap;
  return {complete: settled && !missingBodies && rows.length > 0, comments: rows,
    ids: [...comments.keys()],
    cardCount: cardCensusCertified ? comments.size + placeholderCards : null,
    placeholderCards: cardCensusCertified ? placeholderCards : null,
    cardCensusCertified, requests, missingCursors: missingCursors.size,
    remaining: queue.length + missingCursors.size + (error ? 1 : 0) + missingBodies,
    missingBodies, error, failureKinds,
    ...(!error && queue.length ? {continuation: {route, queue, visited: [...visited], comments: rows,
      missingCursors: [...missingCursors], pagePlaceholderCards, fragmentPlaceholderCards}} : {})};
}

// Text offsets are Unicode codepoints, matching Python len()/slicing in the
// public tool. JS String.length/slice use UTF-16 units and silently lose emoji
// at chunk boundaries.
function pageTextSegment(content, offset, protectedOrigin) {
  const characters = Array.from(content);
  if (!Number.isSafeInteger(offset) || offset < 0 ||
      (offset && offset >= characters.length)) return null;
  const size = protectedOrigin ? 40000 : 400000;
  const segmented = offset > 0 || characters.length > (protectedOrigin ? 40000 : 500000);
  return segmented ? {content: characters.slice(offset, offset + size).join(''),
    content_offset: offset, content_total_chars: characters.length,
    content_snapshot: crypto.createHash('sha256').update(content).digest('hex')} : {content};
}
function redditTextSegment(content, offset) {
  const characters = Array.from(content);
  if (!Number.isSafeInteger(offset) || offset < 0 || offset >= characters.length) return null;
  return {content: characters.slice(offset, offset + 1000000).join(''),
    content_offset: offset, content_total_chars: characters.length,
    content_snapshot: crypto.createHash('sha256').update(content).digest('hex')};
}

// The CDP context's APIRequestContext shares the signed-in browser cookie jar.
// Do not create an anonymous request context or copy cookie values to Node.
async function authenticatedRedditComments(page, url, {resume = null, maxRequests = Infinity,
  maxMillis = 130000, contentOffset = 0} = {}) {
  const path = new URL(url).pathname;
  const match = /^\/r\/([a-z0-9_]+)\/comments\/([a-z0-9]+)(?:\/|$)/i.exec(path);
  if (!match) return null;
  const endpoint = new URL(`https://www.reddit.com/r/${match[1]}/comments/${match[2]}.json`);
  endpoint.searchParams.set('limit', '500');
  let response, data;
  try {
    response = await page.context().request.get(endpoint.href, {timeout: 16000, maxRedirects: 0});
    if (response.status() !== 200 || !/^application\/json\b/i.test(response.headers()['content-type'] || '')) return null;
    data = await response.json();
  } catch { return null; }
  const post = data?.[0]?.data?.children?.[0];
  const roots = data?.[1]?.data?.children;
  if (post?.kind !== 't3' || post.data?.id?.toLowerCase() !== match[2].toLowerCase() || !Array.isArray(roots)) return null;
  const lines = [post.data.title || '', post.data.selftext || '', 'Comments Section'];
  const postState = /^\[(?:deleted|removed)\]$/i.test(post.data.selftext || '') ?
    (post.data.selftext.toLowerCase() === '[deleted]' ? 'deleted' : 'removed') : 'active';
  const redditPost = {id: match[2].toLowerCase(), title: post.data.title || '',
    author: postState === 'active' ? (post.data.author || '') : '',
    body: postState === 'active' ? (post.data.selftext || '') : '',
    edited_at: Number.isFinite(post.data.edited) && post.data.edited > 0 ? post.data.edited : null,
    state: postState};
  const comments = [];
  const seen = new Set();
  const pending = [];
  const moreParents = new Map();
  let opaque = 0;
  let replyCount = 0, nodes = 0;
  function walk(children, collectMore = true) {
    for (const item of children) {
      if (item?.kind === 'more') {
        if (!collectMore) continue;
        const ids = item.data?.children;
        if (Array.isArray(ids) && ids.length) {
          const valid = ids.filter(id => typeof id === 'string' && /^[a-z0-9]+$/i.test(id));
          pending.push(...valid);
          if (/^t1_[a-z0-9]+$/i.test(item.data?.parent_id || ''))
            moreParents.set(item.data.parent_id.toLowerCase(), valid);
          if (valid.length !== ids.length) opaque += ids.length - valid.length;
          if (valid.length && valid.every(id => seen.has(id))) opaque++;
          if (Number.isSafeInteger(item.data?.count) && item.data.count > ids.length)
            opaque += item.data.count - ids.length;
        } else if (Number.isSafeInteger(item.data?.count) && item.data.count > 0) {
          // An opaque stub can stand for several replies. One UI body must not
          // erase a declared multi-reply gap merely because the post counter agrees.
          opaque += item.data.count;
        }
        continue;
      }
      if (item?.kind !== 't1' || typeof item.data?.id !== 'string') continue;
      if (seen.has(item.data.id)) {
        // Alternate sorts can attach new descendants to a parent already seen
        // in the first listing. Skip its duplicate body, not its reply tree.
        const nested = item.data.replies?.data?.children;
        if (Array.isArray(nested)) walk(nested, collectMore);
        continue;
      }
      // Reddit occasionally emits an empty t1 fullname with no parent instead of a comment.
      // Keep it unresolved; never pass a fabricated ID to the archive or claim full coverage.
      if (/^t1_[a-z0-9]+$/i.test(item.data.id) && !item.data.parent_id &&
          !item.data.author && !item.data.body && !item.data.replies) {
        opaque++;
        continue;
      }
      seen.add(item.data.id);
      nodes++;
      const author = item.data.author;
      const body = item.data.body;
      const state = body === '[deleted]' ? 'deleted' : body === '[removed]' ? 'removed' : 'active';
      comments.push({id: item.data.id.toLowerCase(),
        parent_id: typeof item.data.parent_id === 'string' ? item.data.parent_id.toLowerCase() : '',
        author: state === 'active' && author !== '[deleted]' ? (author || '') : '',
        body: state === 'active' && typeof body === 'string' ? body : '',
        created_at: Number.isFinite(item.data.created_utc) ? item.data.created_utc : null,
        edited_at: Number.isFinite(item.data.edited) && item.data.edited > 0 ? item.data.edited : null,
        state});
      if (state === 'active' && /^[\w-]{2,30}$/.test(author || '') && typeof body === 'string' && body.trim()) {
        lines.push(`u/${author}\n${body.trim()}`);
        replyCount++;
      }
      const replies = item.data.replies?.data?.children;
      if (Array.isArray(replies)) walk(replies, collectMore);
    }
  }
  walk(roots);
  // Reddit allows one /api/morechildren request at a time, up to 100 IDs.
  // Hard API failure stops traversal; withheld IDs remain unresolved while
  // independent queued branches can proceed within the same request/time budget.
  let requests = 0;
  let apiDenied = false;
  const attempted = new Set();
  const unresolvedIds = new Set();
  const start = Date.now();
  while (pending.length && requests < 16 && Date.now() - start < 42000) {
    const ids = pending.splice(0, 100);
    const unresolved = [...new Set(ids.filter(id => !seen.has(id) && !attempted.has(id)))];
    if (!unresolved.length) continue;
    unresolved.forEach(id => attempted.add(id));
    const moreUrl = new URL('https://www.reddit.com/api/morechildren');
    moreUrl.searchParams.set('api_type', 'json');
    moreUrl.searchParams.set('link_id', `t3_${match[2]}`);
    moreUrl.searchParams.set('children', unresolved.join(','));
    moreUrl.searchParams.set('limit_children', 'true');
    let expanded;
    try {
      const res = await page.context().request.get(moreUrl.href, {timeout: 12000, maxRedirects: 0});
      if (res.status() !== 200 || !/^application\/json\b/i.test(res.headers()['content-type'] || '')) {
        pending.unshift(...unresolved); apiDenied = true; break;
      }
      expanded = await res.json();
    } catch { pending.unshift(...unresolved); apiDenied = true; break; }
    if (expanded?.json?.errors?.length || !Array.isArray(expanded?.json?.data?.things)) {
      pending.unshift(...unresolved); apiDenied = true; break;
    }
    walk(expanded.json.data.things);
    requests++;
    const missing = unresolved.filter(id => !seen.has(id));
    missing.forEach(id => unresolvedIds.add(id));
    // A withheld ID is not retried. Other queued branches may still resolve.
    if (pending.length) await page.waitForTimeout(1100);
  }
  // An alternate sort of the same authenticated thread may expose comments
  // hidden behind the legacy endpoint's denied `more` stubs. Reuse this exact
  // cookie-sharing context and verify post identity; never count new stubs from
  // another sort as recovered bodies.
  if (apiDenied && pending.length) {
    // Fetch independent signed-in listings concurrently; sequential 16s waits
    // would consume the one worker's UI-expansion budget on a long thread.
    const alternatives = await Promise.all(['new', 'old', 'top', 'controversial'].map(async sort => {
      const alternative = new URL(endpoint.href);
      alternative.searchParams.set('sort', sort);
      try {
        const res = await page.context().request.get(alternative.href,
          {timeout: 16000, maxRedirects: 0});
        if (res.status() !== 200 || !/^application\/json\b/i.test(res.headers()['content-type'] || '')) return null;
        return await res.json();
      } catch { return null; }
    }));
    for (const alternate of alternatives) {
      const alternatePost = alternate?.[0]?.data?.children?.[0];
      const alternateRoots = alternate?.[1]?.data?.children;
      if (alternatePost?.kind !== 't3' ||
          alternatePost.data?.id?.toLowerCase() !== match[2].toLowerCase() ||
          !Array.isArray(alternateRoots)) continue;
      walk(alternateRoots, false);
    }
  }
  // Signed-in UI partial POSTs expose recursive cursors, including the loader
  // below the first page. They are much faster than hundreds of visible clicks.
  const fast = await traverseRedditPartials(page, url, {knownBodies: new Map(comments
    .filter(row => row.state === 'active' && row.body.trim()).map(row => [row.id, row.body])),
    resume, maxRequests, maxMillis});
  for (const row of fast.comments) {
    const existing = comments.find(comment => comment.id === row.id);
    if (existing) {
      if (existing.state === 'active' && !existing.body && row.body) {
        existing.body = row.body;
        existing.author ||= row.author;
        if (/^[\w-]{2,30}$/.test(existing.author)) {
          lines.push(`u/${existing.author}\n${row.body}`);
          replyCount++;
        }
      }
      if (existing.state === 'active' && !existing.body && row.state !== 'active') existing.state = row.state;
      continue;
    }
    seen.add(row.id);
    nodes++;
    comments.push({...row, created_at: null, edited_at: null});
    if (row.state === 'active' && /^[\w-]{2,30}$/.test(row.author) && row.body) {
      lines.push(`u/${row.author}\n${row.body}`);
      replyCount++;
    }
  }
  const fastMissing = fast.ids.filter(id => {
    const row = comments.find(comment => comment.id === id);
    return !row || (row.state === 'active' && !row.body.trim());
  });
  // No fixed target based on Reddit's displayed count: deleted/removed records
  // and UI media cards are distinct from readable textual replies.
  if (fast.complete && !fastMissing.length &&
      (replyCount || comments.some(row => row.state !== 'active') ||
       (!fast.ids.length && nodes === 0 && fast.cardCount === 0))) {
    const content = lines.join('\n\n');
    const segment = redditTextSegment(content, contentOffset);
    if (!segment) return {error: 'Reddit text offset exceeds authenticated body length'};
    return {url, final_url: url, title: post.data.title || '', authenticated: true,
      ...segment,
      reddit_reply_count: replyCount,
      reddit_comment_count: Number.isSafeInteger(post.data.num_comments) ? post.data.num_comments : null,
      reddit_json_comment_nodes: nodes,
      reddit_tombstone_count: comments.filter(row => ['deleted','removed'].includes(row.state)).length,
      reddit_ui_comment_nodes: fast.ids.length, reddit_ui_card_count: fast.cardCount,
      reddit_ui_placeholder_cards: fast.placeholderCards,
      reddit_ui_card_census_certified: fast.cardCensusCertified, reddit_ui_missing_bodies: 0,
      reddit_ui_remaining_controls: 0, reddit_ui_pending_loaders: 0,
      reddit_ui_certified: true, reddit_json_unresolved: opaque,
      remaining_more_replies: 0, expanded_replies_controls: requests,
      reddit_ui_expanded: 1, reddit_partial_requests: fast.requests,
      reddit_source: 'authenticated-json', reddit_post: redditPost, reddit_comments: comments,
      coverage: 'full', partial: false};
  }
  // A failed/unfinished cursor chain returns the already recovered JSON and UI
  // bodies promptly. Never spend the remaining worker deadline on a second,
  // click-by-click expansion or certify a known failed partial request.
  if (post.data.num_comments !== 0) {
    const content = lines.join('\n\n');
    const segment = redditTextSegment(content, contentOffset);
    if (!segment) return {error: 'Reddit text offset exceeds authenticated body length'};
    const unresolved = new Set([...pending, ...unresolvedIds].filter(id => !seen.has(id))).size + opaque;
    return {url, final_url: url, title: post.data.title || '', authenticated: true,
      ...segment,
      reddit_reply_count: replyCount,
      reddit_comment_count: Number.isSafeInteger(post.data.num_comments) ? post.data.num_comments : null,
      reddit_json_comment_nodes: nodes,
      reddit_tombstone_count: comments.filter(row => ['deleted','removed'].includes(row.state)).length,
      reddit_ui_comment_nodes: fast.ids.length, reddit_ui_card_count: fast.cardCount,
      reddit_ui_placeholder_cards: fast.placeholderCards,
      reddit_ui_card_census_certified: fast.cardCensusCertified,
      reddit_ui_missing_bodies: fastMissing.length,
      reddit_ui_remaining_controls: fast.remaining, reddit_ui_pending_loaders: 0,
      reddit_ui_certified: false, reddit_json_unresolved: unresolved,
      remaining_more_replies: Math.max(1, fast.remaining + unresolved),
      expanded_replies_controls: requests, reddit_ui_expanded: fast.requests ? 1 : 0,
      reddit_partial_requests: fast.requests, reddit_source: 'authenticated-json',
      reddit_partial_failures: fast.failureKinds,
      reddit_partial_missing_cursors: fast.missingCursors,
      reddit_post: redditPost, reddit_comments: comments,
      ...(fast.continuation ? {reddit_continuation: fast.continuation} : {}),
      coverage: 'partial', partial: true};
  }
  // The existing zero-comment corroboration path remains available.
  let uiClicks = 0;
  let uiExpansionError = false;
  const initialEvidence = await redditEvidence(page);
  const rendered = new URL(page.url());
  if (rendered.origin !== endpoint.origin ||
      !rendered.pathname.toLowerCase().startsWith(`/r/${match[1].toLowerCase()}/comments/${match[2].toLowerCase()}/`)) return null;
  const uiControls = page.getByRole('button', { name: /^\d+\s+more\s+repl(?:y|ies)$/i });
  const topControls = page.locator(
    `faceplate-partial[src*="/svc/shreddit/more-comments/r/${match[1]}/t3_${match[2]}"][src*="top-level=1"]`)
    .getByRole('button', { name: /^View more comments$/i });
  const pendingUiRequests = new Set();
  const uiRoute = `/svc/shreddit/more-comments/r/${match[1].toLowerCase()}/t3_${match[2].toLowerCase()}`;
  const onUiRequest = request => {
    try {
      const target = new URL(request.url());
      if (target.origin === endpoint.origin && target.pathname.toLowerCase() === uiRoute)
        pendingUiRequests.add(request);
    } catch {}
  };
  const onUiDone = request => pendingUiRequests.delete(request);
  page.on?.('request', onUiRequest);
  page.on?.('requestfinished', onUiDone);
  page.on?.('requestfailed', onUiDone);
  const explicitMissing = [...pending, ...unresolvedIds].some(id => !seen.has(id));
  const deepGap = explicitMissing || (opaque > 0 && Number.isSafeInteger(post.data.num_comments) &&
    post.data.num_comments - nodes >= 20);
  const hasTopControls = Boolean(await topControls.count());
  const uiBudget = deepGap || hasTopControls ? 160 : opaque ? 16 : 80;
  const uiMillis = deepGap || hasTopControls ? 135000 : opaque ? 25000 : 90000;
  const uiStart = Date.now();
  if (pending.some(id => !seen.has(id)) || [...unresolvedIds].some(id => !seen.has(id)) || opaque ||
      await uiControls.count() || hasTopControls) {
    const expanded = await expandRedditReplies(page, rendered.href,
      { maxClicks: uiBudget, maxMillis: uiMillis,
        maxBody: 1000000, skipStalled: true,
        prioritizeParents: [...moreParents].filter(([_parent, ids]) =>
          ids.some(id => !seen.has(id))).map(([parent]) => parent) });
    if (!expanded.error) {
      uiClicks = expanded.expanded_replies_controls;
    } else uiExpansionError = true;
  }
  // Reddit inserts additional branches only after the viewport reaches them.
  // A zero-control snapshot before scrolling is not a full-page census.
  let uiSettled = false;
  for (let pass = 0; pass < 12 && !uiExpansionError && Date.now() - uiStart < uiMillis; pass++) {
    const beforeScroll = (await redditEvidence(page))?.replies?.length || 0;
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await page.waitForTimeout(550);
    const exposed = await uiControls.count() + await topControls.count();
    if (exposed && uiClicks < uiBudget) {
      const more = await expandRedditReplies(page, rendered.href,
        {maxClicks: Math.min(uiBudget - uiClicks, 80), maxMillis: Math.min(30000, uiMillis - (Date.now() - uiStart)),
          maxBody: 1000000, skipStalled: true});
      if (more.error) { uiExpansionError = true; break; }
      uiClicks += more.expanded_replies_controls;
    }
    const afterScroll = (await redditEvidence(page))?.replies?.length || 0;
    if (afterScroll === beforeScroll && !exposed) { uiSettled = true; break; }
  }
  // A clicked control can vanish before its signed-in partial fetch has
  // finished inserting cards. Wait boundedly for both network and DOM to
  // settle, rather than equating zero buttons with a finished page.
  if (!uiExpansionError && uiClicks) {
    let lastCards = -1, stable = 0;
    const settleStart = Date.now();
    while (Date.now() - settleStart < 12000) {
      await page.waitForTimeout(450);
      const count = (await redditEvidence(page))?.replies?.length || 0;
      stable = count === lastCards && pendingUiRequests.size === 0 ? stable + 1 : 0;
      lastCards = count;
      if (stable >= 2) break;
    }
  }
  const uiEvidence = uiExpansionError ? initialEvidence : await redditEvidence(page);
  page.off?.('request', onUiRequest);
  page.off?.('requestfinished', onUiDone);
  page.off?.('requestfailed', onUiDone);
  for (const reply of uiEvidence?.replies || []) {
        const id = String(reply.id || '').toLowerCase();
        const parent = String(reply.parent_id || '').toLowerCase();
        const author = String(reply.author || '');
        const body = String(reply.body || '').trim();
        if (!/^[a-z0-9]+$/.test(id) || !/^t[13]_[a-z0-9]+$/.test(parent)
            || !/^[\w-]{2,30}$/.test(author) || !body) continue;
        if (seen.has(id)) {
          const row = comments.find(comment => comment.id === id);
          if (row?.state === 'active' && !row.body.trim()) {
            row.body = body;
            row.author ||= author;
            replyCount++;
            lines.push(`u/${row.author}\n${body}`);
          }
          continue;
        }
        seen.add(id);
        nodes++;
        replyCount++;
        comments.push({id, parent_id: parent, author, body, created_at: null,
          edited_at: null, state: 'active'});
        lines.push(`u/${author}\n${body}`);
  }
  const rawUiIds = uiEvidence?.domIds || (uiEvidence?.replies || []).map(reply => reply.id);
  const observedUiIds = [...rawUiIds, ...(uiEvidence?.replies || []).map(reply => reply.id)]
    .map(id => String(id || '').toLowerCase());
  const uiIds = new Set(observedUiIds.filter(id => /^[a-z0-9]+$/.test(id)));
  const missingUiIds = [...uiIds].filter(id => !seen.has(id));
  const missingUiBodies = [...uiIds].filter(id => {
    const row = comments.find(comment => comment.id === id);
    return row && row.state === 'active' && !row.body.trim();
  });
  const uiRemaining = await uiControls.count() + await topControls.count();
  const uiPending = Number(uiEvidence?.pendingLoaders || 0) + pendingUiRequests.size;
  const uiCertified = !uiExpansionError && uiSettled && uiRemaining === 0 && uiPending === 0 &&
    missingUiIds.length === 0 && missingUiBodies.length === 0 &&
    uiIds.size === new Set(observedUiIds).size &&
    rawUiIds.every(id => /^[a-z0-9]+$/i.test(String(id || ''))) &&
    (uiIds.size > 0 || (nodes === 0 && post.data.num_comments === 0));
  if (!replyCount && nodes===0 && post.data.num_comments !== 0) return null;
  const content = lines.join('\n\n');
  const commentCount = Number.isSafeInteger(post.data.num_comments) ? post.data.num_comments : null;
  const jsonRemaining = new Set([...pending, ...unresolvedIds].filter(id => !seen.has(id))).size + opaque;
  const remaining = uiCertified ? 0 : jsonRemaining + uiRemaining + uiPending + missingUiIds.length + missingUiBodies.length;
  const partial = !uiCertified || content.length > 1000000;
  return {url, final_url: url, title: post.data.title || '', authenticated: true,
    content: content.slice(0, 1000000),
    reddit_reply_count: replyCount, reddit_comment_count: commentCount, reddit_json_comment_nodes: nodes,
    reddit_tombstone_count: comments.filter(row => row.state === 'deleted' || row.state === 'removed').length,
    reddit_ui_comment_nodes: uiIds.size, reddit_ui_missing_bodies: missingUiBodies.length,
    reddit_ui_remaining_controls: uiRemaining, reddit_ui_pending_loaders: uiPending,
    reddit_ui_certified: uiCertified, reddit_json_unresolved: jsonRemaining,
    remaining_more_replies: remaining, expanded_replies_controls: requests,
    reddit_ui_expanded: uiClicks, reddit_source: 'authenticated-json',
    reddit_post: redditPost, reddit_comments: comments,
    coverage: partial ? 'partial' : 'full', partial};
}

const ACCOUNT = String(process.env?.HERMES_BROWSER_ACCOUNT_EMAIL || '').trim().toLowerCase();

function publicCloudDocs(url) {
  const host = new URL(url).hostname.toLowerCase();
  return host === 'cloud.google.com' || host === 'docs.cloud.google.com';
}

function attestationSite(url) {
  const u = new URL(url);
  if (u.protocol !== 'https:') return null;
  if (publicCloudDocs(url)) return null;
  const host = u.hostname.toLowerCase();
  if (['google.com', 'google.ru'].some(root => host === root || host.endsWith('.' + root))) return 'google';
  if (['yandex.ru', 'yandex.kz', 'ya.ru'].some(root => host === root || host.endsWith('.' + root))) return 'yandex';
  return null;
}

function protectedSite(url) {
  const site = attestationSite(url);
  if (site) return site;
  try {
    const u = new URL(url);
    if (!['http:', 'https:'].includes(u.protocol)) return null;
    const host = u.hostname.toLowerCase().replace(/\.$/, '');
    for (const [name, roots] of [['google', ['google.com', 'google.ru']],
                                 ['yandex', ['yandex.ru', 'yandex.kz', 'ya.ru']],
                                 ['ozon', ['ozon.ru']]]) {
      if (roots.some(root => host === root || host.endsWith('.' + root))) return name;
    }
  } catch {}
  return null;
}

function accountError(action) {
  return { error: action ? 'Browser account intervention required' : 'Browser signed-in account not verified',
    error_code: action ? `auth_${action}` : 'auth_unverified',
    ...(action ? { human_action: action } : {}) };
}

// Fresh official account page, in the exact persistent context that will load
// the target. Only a scoped account control may attest identity; not page text,
// cookies, a navbar sign-in link, or a successful HTTP response by itself.
async function attestAccount(page, site) {
  if (!ACCOUNT) return accountError(null);
  const official = site === 'google' ? 'https://myaccount.google.com/' : 'https://id.yandex.ru/';
  let response;
  try {
    response = await page.goto(official, { waitUntil: 'domcontentloaded', timeout: 20000 });
    const expected = new URL(official).origin;
    if (new URL(page.url()).origin !== expected || response?.status() >= 400) {
      const title = await page.title();
      const body = await page.locator('body').innerText({ timeout: 2500 });
      const action = await pageHumanAction(page, page.url(), title, body);
      return accountError(action);
    }
    for (let attempt = 0; attempt < 12; attempt++) {
      if (site === 'google') {
        const controls = await page.locator('a[aria-label^="Google Account:"]').all();
        for (const control of controls) {
          const label = await control.getAttribute('aria-label');
          const match = /\(([^()\s]+@[^()\s]+)\)\s*$/.exec(label || '');
          if (match && match[1].toLowerCase() === ACCOUNT) return null;
        }
      } else {
        const card = await page.locator('[data-testid="profile-card"]').innerText({ timeout: 1200 }).catch(() => '');
        if (card.split(/\r?\n/).some(line => line.trim().toLowerCase() === ACCOUNT)) return null;
      }
      if (attempt < 11) await page.waitForTimeout(650);
    }
    const title = await page.title();
    const body = await page.locator('body').innerText({ timeout: 2500 });
    return accountError(await pageHumanAction(page, page.url(), title, body));
  } catch {
    return accountError(null);
  }
}

function browserHttpError(status) {
  return {error: `Browser HTTP ${status}`,
    error_code: status === 404 || status === 410 ? 'not_found' :
      status === 401 || status === 403 ? 'publisher_denied' :
      status === 429 ? 'rate_limited' : 'http_error'};
}

async function extract(page, url, resume = null, contentOffset = 0) {
  if (!await publicUrl(url)) return { error: 'Non-public URL refused' };
  const site = attestationSite(url);
  if (site) {
    const failure = await attestAccount(page, site);
    if (failure) return failure;
  }
  const reddit = ['reddit.com', 'www.reddit.com'].includes(new URL(url).hostname);
  if (reddit) {
    // The durable session proves this is the signed-in browser context. Reddit's
    // short-lived token_v2 can be renewed by a normal page visit; requiring it
    // before navigation falsely tickets an already logged-in account.
    const cookies = await page.context().cookies('https://www.reddit.com/');
    if (!cookies.some(cookie => cookie.name === 'reddit_session')) {
      return { error: 'Reddit signed-in browser session is missing', human_action: 'login_required' };
    }
  }
  if (!Number.isSafeInteger(contentOffset) || contentOffset < 0)
    return {error: 'Invalid page text offset', error_code: 'invalid_continuation'};
  const navigationUrl = url;
  let response;
  try {
    response = await page.goto(navigationUrl, { waitUntil: 'domcontentloaded', timeout: 30000 });
  } catch (error) {
    if (!String(error).includes('ERR_HTTP_RESPONSE_CODE_FAILURE')) throw error;
    // Chromium can throw before Playwright supplies a Response. A bounded HEAD
    // to the same validated URL identifies a blocking HTTP status when possible.
    // A successful HEAD is not proof that the failed GET succeeded.
    let status;
    try {
      const head = await page.request.head(url, { maxRedirects: 0, timeout: 6000 });
      status = head.status();
    } catch {}
    return status >= 400 && status <= 599
      ? {...browserHttpError(status), error: `Browser navigation HTTP ${status} (HEAD after response failure)`}
      : {error: 'Browser navigation HTTP response code failure (status unavailable)',
        error_code: 'navigation_error'};
  }
  const newsArticle = site === 'google' && new URL(url).hostname === 'news.google.com' &&
    /^\/rss\/articles\/[^/]+\/?$/.test(new URL(url).pathname);
  await page.waitForTimeout(2800);
  if (newsArticle && new URL(page.url()).origin === new URL(url).origin &&
      typeof page.waitForURL === 'function') {
    // Google News often serves a blank shell first and navigates to its
    // publisher several seconds later. Do not mistake that shell for a dead URL.
    await page.waitForURL(next => next.origin !== new URL(url).origin,
      { timeout: 9000 }).catch(() => {});
  }
  const status = response?.status();
  if (status && status >= 400 && ![401, 403, 429].includes(status)) return browserHttpError(status);
  const finalUrl = page.url();
  if (!await publicUrl(finalUrl)) return { error: 'Non-public redirect refused' };
  if (newsArticle && new URL(finalUrl).origin !== new URL(url).origin) {
    // The account was attested before navigation. A public publisher redirect
    // is only a URL handoff: never read the destination body in this signed-in
    // context or send Google account content to a public extractor.
    if (status >= 200 && status < 400 && new URL(finalUrl).protocol === 'https:' &&
        !protectedSite(finalUrl)) return { url, resolved_url: finalUrl, authenticated: true };
    return accountError(null);
  }
  // A public target is not authorization to read a signed-in redirect target.
  // Reject before reading even the page title or body; URL alone is not attestation.
  if (publicCloudDocs(url) && !publicCloudDocs(finalUrl)) return accountError(null);
  if (protectedSite(finalUrl) && protectedSite(finalUrl) !== protectedSite(url)) return accountError(null);
  if (site && attestationSite(finalUrl) !== site) return accountError(null);
  const article = !reddit && !xPostIdentity(url) ? await articleEvidence(page) : null;
  let title;
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      title = await page.title();
      break;
    } catch (error) {
      // Observed on live Reddit: its same-thread client navigation can destroy
      // the title execution context twice in succession. Never retry the whole
      // extraction; only this title read, at most twice in the owned tab.
      if (attempt === 2 || !isRedditThread(url) ||
          !/^page\.title: Execution context was destroyed, most likely because of a navigation/.test(String(error?.message || error)))
        throw error;
      const sameThread = () => {
        const expected = /^\/r\/([a-z0-9_]+)\/comments\/([a-z0-9]+)(?:\/|$)/i.exec(new URL(url).pathname);
        const current = new URL(page.url());
        const actual = /^\/r\/([a-z0-9_]+)\/comments\/([a-z0-9]+)(?:\/|$)/i.exec(current.pathname);
        return current.protocol === 'https:' && ['reddit.com', 'www.reddit.com'].includes(current.hostname) &&
          expected && actual && expected[1].toLowerCase() === actual[1].toLowerCase() &&
          expected[2].toLowerCase() === actual[2].toLowerCase();
      };
      if (!sameThread()) return {error: 'Reddit title navigation changed thread', error_code: 'navigation_error'};
      await page.waitForLoadState('domcontentloaded', {timeout: 8000});
      if (!sameThread()) return {error: 'Reddit title navigation changed thread', error_code: 'navigation_error'};
    }
  }
  let content;
  try {
    content = await page.locator('body').innerText({ timeout: status >= 400 ? 2500 : 10000 });
  } catch (error) {
    if (status >= 400) return browserHttpError(status);
    throw error;
  }
  let humanAction = null;
  try { humanAction = await pageHumanAction(page, finalUrl, title, content); } catch {}
  if (humanAction) return { error: humanAction === 'captcha' ? 'Browser challenge page' : 'Browser login or verification shell', human_action: humanAction };
  if (site && attestationSite(finalUrl) !== site) return accountError(null);
  if (status && status >= 400) return browserHttpError(status);
  if (challenge(title, content)) return { error: 'Browser challenge page' };
  if (loginOrConsentShell(title, content)) return { error: 'Browser login or consent shell' };
  if (xPostIdentity(url)) {
    const expected = xPostIdentity(url), actual = xPostIdentity(page.url());
    if (!actual || actual.id !== expected.id || actual.author !== expected.author)
      return {error: 'X post redirected outside requested status', error_code: 'navigation_error'};
    const census = await collectXDiscussion(page, url);
    const cards = census.cards || [];
    if (!cards.length || cards[0].id !== expected.id)
      return {error: 'X post has no verified original card', error_code: 'discussion_unverified'};
    const text = [title, ...cards.map((card, index) =>
      `${index ? 'Reply' : 'Post'} https://x.com/${card.author}/status/${card.id}\n@${card.author}\n${card.body}`),
      `[Hermes: browser-visible X discussion: ${cards.length - 1} ID-backed replies; ` +
      `displayed reply counter: ${census.displayed_replies ?? 'unknown'} (not an accessible-reply count); ` +
      `${census.login_gated_omitted_conversation ? 'further conversation requires login and was not read' : 'conversation completeness unverified'}.]`].join('\n\n');
    const segment = pageTextSegment(text, contentOffset, true);
    if (!segment) return {error: 'Extract text offset is beyond X discussion', error_code: 'invalid_continuation'};
    return {url, final_url: page.url(), title, ...segment,
      x_ui_certified: census.certified, x_ui_post_id: expected.id,
      x_ui_cards: cards, x_ui_reply_count: cards.length - 1,
      x_displayed_replies: census.displayed_replies,
      x_login_gated_omitted_conversation: census.login_gated_omitted_conversation,
      x_ui_remaining_controls: census.remaining_controls,
      x_ui_unseen_hidden_cards: census.unseen_hidden_cards,
      coverage: census.certified ? 'full' : 'partial', partial: !census.certified};
  }
  let redditSessionFingerprint = null;
  if (reddit) {
    const cookies = await page.context().cookies('https://www.reddit.com/');
    const inbox = page.locator('a[aria-label="Open inbox"]');
    const signedInControl = await inbox.count() > 0 && await inbox.nth(0).isVisible();
    const session = cookies.find(cookie => cookie.name === 'reddit_session');
    if (!session || (!cookies.some(cookie => cookie.name === 'token_v2') && !signedInControl)) {
      // A public thread or an expired short token alone cannot prove logout.
      // Do not issue an actionable login ticket without a verified login form.
      return { error: 'Reddit signed-in browser session not verified after navigation' };
    }
    // Bind process-local continuation to the same durable browser session.
    // A fingerprint is not a cookie and is never returned in a tool result.
    redditSessionFingerprint = require('node:crypto').createHash('sha256')
      .update(String(session.value || '')).digest('hex');
    if (resume && resume.sessionFingerprint !== redditSessionFingerprint)
      return {error: 'Reddit browser session changed; restart extraction', error_code: 'auth_unverified'};
  }
  const thread = isRedditThread(url);
  if (thread) {
    const structured = await authenticatedRedditComments(page, url, {resume, contentOffset});
    if (structured) {
      if (structured.reddit_continuation)
        structured.reddit_continuation.sessionFingerprint = redditSessionFingerprint;
      return structured;
    }
    // A denied JSON endpoint does not imply the signed-in browser UI is
    // inaccessible. Try its exact-thread cursor protocol before the older
    // bounded visible-click fallback; only its own full census can certify.
    let hasUiCursor = false;
    try {
      for (let pass = 0; pass < 5 && !hasUiCursor; pass++) {
        if (pass) {
          await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
          await page.waitForTimeout(500);
          const current = new URL(page.url());
          const expected = new URL(url);
          const expectedThread = /^\/r\/([a-z0-9_]+)\/comments\/([a-z0-9]+)(?:\/|$)/i.exec(expected.pathname);
          const currentThread = /^\/r\/([a-z0-9_]+)\/comments\/([a-z0-9]+)(?:\/|$)/i.exec(current.pathname);
          if (current.origin !== expected.origin || !expectedThread || !currentThread ||
              currentThread[1].toLowerCase() !== expectedThread[1].toLowerCase() ||
              currentThread[2].toLowerCase() !== expectedThread[2].toLowerCase())
            return {error: 'Reddit UI navigation changed thread', error_code: 'navigation_error'};
        }
        const pageCursors = await page.evaluate(scanRedditPartials);
        hasUiCursor = Boolean(pageCursors?.partials?.some(partial => partial.cursor || partial.actionable));
      }
    } catch {}
    const ui = hasUiCursor || resume ? await traverseRedditPartials(page, url, {resume}) : null;
    if (ui?.complete || ui?.continuation) {
      const readable = ui.comments.filter(row => row.state === 'active' && row.body.trim());
      const uiText = [title, 'Comments Section', ...readable.map(row =>
        `${/^[\w-]{2,30}$/.test(row.author) ? 'u/' + row.author : 'Comment ' + row.id}\n${row.body}`)].join('\n\n');
      const segment = redditTextSegment(uiText, contentOffset);
      if (!segment) return {error: 'Reddit text offset exceeds authenticated body length'};
      const complete = ui.complete && readable.length > 0;
      const answer = {url, final_url: url, title, authenticated: true,
        ...segment,
        reddit_source: 'authenticated-ui', reddit_reply_count: readable.length,
        reddit_ui_comment_nodes: ui.ids.length, reddit_ui_card_count: ui.cardCount,
        reddit_ui_placeholder_cards: ui.placeholderCards,
        reddit_ui_missing_bodies: ui.missingBodies,
        reddit_ui_remaining_controls: ui.remaining, reddit_ui_pending_loaders: 0,
        reddit_ui_certified: complete, reddit_partial_requests: ui.requests,
        reddit_comments: ui.comments,
        remaining_more_replies: ui.remaining,
        coverage: complete ? 'full' : 'partial', partial: !complete};
      if (ui.continuation) {
        ui.continuation.sessionFingerprint = redditSessionFingerprint;
        answer.reddit_continuation = ui.continuation;
      }
      return answer;
    }
  }
  let expansion = {};
  let replyCount = 0;
  let commentCount = null;
  let domCensus = null;
  if (thread) {
    if (!/comments section|\b0 comments\b|комментарии/i.test(content)) return { error: 'Reddit thread comments missing' };
    expansion = await expandRedditReplies(page, finalUrl);
    if (expansion.error) return { error: expansion.error };
    content = await page.locator('body').innerText({ timeout: 10000 });
    const evidence = await redditEvidence(page);
    commentCount = Number.isSafeInteger(evidence?.commentCount) && evidence.commentCount >= 0 ? evidence.commentCount : null;
    const cards = evidence?.replies || [];
    const rawIds = evidence?.domIds || cards.map(reply => reply.id);
    const ids = new Set([...rawIds, ...cards.map(reply => reply.id)]
      .map(id => String(id || '').toLowerCase())
      .filter(id => /^[a-z0-9]+$/.test(id)));
    const accounted = new Set(cards.filter(reply =>
      /^(?:\[deleted\]|\[removed\])$/i.test(reply.author || '') || String(reply.body || '').trim())
      .map(reply => String(reply.id || '').toLowerCase()));
    const missingBodies = [...ids].filter(id => !accounted.has(id)).length;
    const pendingLoaders = Number(evidence?.pendingLoaders || 0);
    domCensus = {reddit_ui_comment_nodes: ids.size, reddit_ui_missing_bodies: missingBodies,
      reddit_ui_remaining_controls: expansion.remaining_more_replies,
      reddit_ui_pending_loaders: pendingLoaders,
      reddit_ui_certified: rawIds.every(id => /^[a-z0-9]+$/i.test(String(id || ''))) && !missingBodies &&
        !pendingLoaders && expansion.remaining_more_replies === 0 &&
        (ids.size > 0 || commentCount === 0)};
    replyCount = Array.isArray(evidence?.replies) ? evidence.replies.filter(reply =>
      /^[\w-]{2,30}$/.test(reply?.author || '') &&
      typeof reply?.body === 'string' && reply.body.trim().length >= 10 &&
      content.includes(reply.body.trim()) &&
      !/^(?:\[(?:deleted|removed)\]|reply|share|\d+\s+more\s+repl(?:y|ies))$/i.test(reply.body.trim())
    ).length : 0;
    const zero = /(?:^|\n)\s*0\s+comments\b/i.test(content) && commentCount === 0 &&
      !evidence?.replies?.length && expansion.remaining_more_replies === 0;
    if (!replyCount && !zero) return { error: 'Reddit thread has no identifiable reply bodies or corroborated zero comments' };
  }
  // Public text must reach the tool's bounded full-text spill before display truncation.
  // Account origins remain capped in-memory and are never eligible for disk spill.
  const articleHeading = article?.heading?.trim();
  const identified = articleHeading?.length >= 5 && title.toLowerCase().includes(articleHeading.toLowerCase());
  const articleComplete = identified && article.length >= 300 &&
    article.beginning?.length >= 20 && content.includes(article.beginning) &&
    article.ending?.length >= 3 && content.includes(article.ending);
  const articleIncomplete = Boolean(article && (article.paginated || article.expandable));
  const protectedOrigin = Boolean(protectedSite(url) || publicCloudDocs(url) || xPostIdentity(url));
  const segment = thread ? redditTextSegment(content, contentOffset) :
    pageTextSegment(content, contentOffset, protectedOrigin);
  if (!segment) return {error: 'Extract text offset is beyond page body', error_code: 'invalid_continuation'};
  const partial = (thread && !domCensus?.reddit_ui_certified) || articleIncomplete;
  return { url, final_url: page.url(), title, ...segment,
    ...(site || reddit ? { authenticated: true } : {}),
    ...(thread ? { ...expansion, ...domCensus, reddit_reply_count: replyCount, reddit_comment_count: commentCount,
      coverage: partial ? 'partial' : 'full', partial: Boolean(partial) } :
      { coverage: partial ? 'partial' : articleComplete ? 'full' : 'unverified', ...(partial ? { partial: true } : {}) }) };
}

function classifyWorkerError(error) {
  const message = String(error);
  if (/page\.goto.*(?:Timeout|timed out)/is.test(message)) return 'navigation_timeout';
  if (/page\.title: Execution context was destroyed, most likely because of a navigation/.test(message))
    return 'navigation_error';
  if (/page\.goto|ERR_HTTP_RESPONSE_CODE_FAILURE/i.test(message)) return 'navigation_error';
  if (/(?:locator\.innerText|page\.evaluate|page\.waitForFunction).*?(?:Timeout|timed out)/is.test(message))
    return 'parser_timeout';
  if (/connectOverCDP|browser\.newContext|Target closed/i.test(message)) return 'cdp_unavailable';
  return 'worker_error';
}

module.exports = { classifyWorkerError, searchEngine, extract, scanRedditPartials, traverseRedditPartials,
  authenticatedRedditComments, collectXDiscussion, scanXDiscussionFrame };

if (require.main === module) (async () => {
  const [action, value] = process.argv.slice(2);
  if (!['search', 'extract'].includes(action) || !value) throw new Error('usage: browser_worker.js search|extract VALUE');
  const browser = await chromium.connectOverCDP('http://127.0.0.1:9224', { timeout: 15000 });
  const context = browser.contexts()[0];
  if (!context) throw new Error('persistent Chromium context absent');
  let page;
  try {
    if (action === 'extract') {
      page = await context.newPage();
      await recordOwnedPage(page);
      await guardNavigation(page);
    }
    const raw = action === 'extract' && ['resume','options'].includes(process.argv[4])
      ? JSON.parse(require('node:fs').readFileSync(0, 'utf8')) : null;
    const resume = process.argv[4] === 'options' ? raw?.resume : raw;
    const contentOffset = process.argv[4] === 'options' ? raw?.contentOffset : 0;
    const result = action === 'search' ? await search(context, value) :
      await extract(page, value, resume, contentOffset);
    process.stdout.write(JSON.stringify(result));
  } finally {
    if (page) await page.close().catch(() => {});
    await browser.close().catch(() => {}); // CDP disconnect only; persistent browser stays alive.
  }
})().catch(error => {
  const error_code = classifyWorkerError(error);
  process.stdout.write(JSON.stringify({ error: error_code, error_code }));
  process.exitCode = 1;
});
