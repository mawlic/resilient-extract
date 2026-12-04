'use strict';
// Disposable KZ Chromium for Ozon extraction. No persistent CDP attach or profile changes.
const fs = require('node:fs');
const {allowed, allowedResource} = require('./ozon_remote.js');
const CHROME = process.env.HERMES_OZON_CHROME || '/usr/bin/google-chrome';
const PROXY = process.env.HERMES_OZON_PROXY || '';

async function run(url, {chromium, cookies, display = process.env.DISPLAY || ':98', proxy = PROXY}) {
  if (!allowed(url) || !Array.isArray(cookies) || cookies.length !== 5) throw Error('url_refused');
  process.env.DISPLAY = display;
  const browser = await chromium.launch({executablePath: CHROME, headless: false,
    ...(proxy ? {proxy: {server: proxy}} : {}), chromiumSandbox: true, timeout: 12000});
  let context;
  try {
    context = await browser.newContext({serviceWorkers: 'block'});
    await context.addCookies(cookies);
    const page = await context.newPage();
    await page.route('**/*', async route => {
      const request = route.request();
      if (!['GET', 'HEAD'].includes(request.method())) return route.abort();
      if (!request.isNavigationRequest())
        return allowedResource(request.url()) ? route.continue() : route.abort();
      let main = false;
      try { main = request.frame() === page.mainFrame(); } catch (_) { return route.abort(); }
      if (!main) return allowed(request.url()) && request.method() === 'GET'
        ? route.continue() : route.abort();
      if (!allowed(request.url()) || request.method() !== 'GET') return route.abort();
      try {
        const response = await route.fetch({maxRedirects: 0, timeout: 8000});
        if (response.status() >= 300 && response.status() < 400) {
          const location = response.headers()['location'];
          if (!location || !allowed(new URL(location, request.url()).href)) return route.abort();
        }
        const body = await response.body();
        if (body.length > 2000000) return route.abort();
        return route.fulfill({response, body});
      } catch (_) { return route.abort(); }
    });
    const response = await page.goto(url, {waitUntil: 'domcontentloaded', timeout: 16000});
    if (!response || response.status() !== 200 || !allowed(page.url()))
      throw Error('navigation_failed');
    await page.waitForTimeout(1000);
    if (!allowed(page.url())) throw Error('url_refused');
    const payload = await page.evaluate(() => ({
      title: (document.title || '').slice(0, 1000),
      content: ((document.body && document.body.innerText) || '').slice(0, 100001),
    }));
    if (!payload.content.trim()) throw Error('empty_content');
    const opening = (payload.title + ' ' + payload.content.slice(0, 500)).toLowerCase();
    if (['captcha', 'вы не робот', 'подтвердите, что запросы отправляли вы',
         'проверка безопасности', 'доступ ограничен', 'just a moment',
         'verify you are human', 'err_connection', "site can't be reached",
         'не удается получить доступ к сайту'].some(word => opening.includes(word)))
      throw Error('captcha_or_connection');
    const result = {url: page.url(), title: payload.title,
      content: payload.content.slice(0, 100000),
      partial: payload.content.length > 100000, status: response.status()};
    while (Buffer.byteLength(JSON.stringify(result), 'utf8') > 120000) {
      result.content = result.content.slice(0, Math.floor(result.content.length * 0.8));
      result.partial = true;
    }
    return result;
  } finally {
    if (context) await context.close();
    await browser.close();
  }
}

module.exports = {run};
if (!module.parent) {
  (async () => {
    try {
      const input = JSON.parse(fs.readFileSync(0, 'utf8'));
      if (!allowed(input.url)) throw Error('url_refused');
      const {chromium} = require(process.env.HERMES_PLAYWRIGHT_MODULE || 'playwright');
      const {seedCookies: loadLocalSeed} = require('./ozon_remote.js');
      process.stdout.write(JSON.stringify(await run(input.url, {chromium, cookies: loadLocalSeed()})) + '\n');
    } catch (error) {
      const message = String(error && error.message || '');
      const code = ['captcha_or_connection', 'navigation_failed', 'empty_content', 'url_refused']
        .includes(message) ? message : /ERR_CONNECTION|ERR_NAME_NOT_RESOLVED|net::ERR|Timeout/i.test(message)
          ? 'connection_failed' : 'remote_failure';
      process.stdout.write(JSON.stringify({error: code}) + '\n');
      process.exitCode = 1;
    }
  })();
}
