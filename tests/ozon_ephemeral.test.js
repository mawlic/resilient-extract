'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const ephemeral = require('../ozon_ephemeral.js');

const cookies = ['__Secure-ETC', 'xcid', '__Secure-ext_xcid', '__Secure-ab-group', 'abt_data']
  .map(name => ({name, value: 'fixture', domain: '.ozon.ru', path: '/'}));

test('disposable local browser extracts a product without attaching to persistent CDP', async () => {
  const actions = [];
  const mainFrame = {};
  let routeHandler;
  const page = {
    mainFrame: () => mainFrame,
    route: async (_, handler) => { routeHandler = handler; },
    goto: async (url, options) => {
      assert.equal(options.waitUntil, 'domcontentloaded');
      assert.ok(url.endsWith('/product/sku-2732119014/'));
      await routeHandler({request: () => ({url: () => url, method: () => 'GET',
        isNavigationRequest: () => true, frame: () => mainFrame}),
        fetch: async () => ({status: () => 200, headers: () => ({}), body: async () => Buffer.from('ok')}),
        fulfill: async () => { actions.push('fulfilled'); }, abort: async () => { throw Error('unexpected abort'); }});
      return {status: () => 200};
    },
    waitForTimeout: async () => {},
    url: () => 'https://www.ozon.ru/product/sku-2732119014/?__rr=1',
    evaluate: async () => ({title: 'GMKtec M6 Ultra', content: 'GMKtec M6 Ultra 32 GB'}),
  };
  const chromium = {
    launch: async options => {
      assert.equal(options.proxy.server, 'socks5://127.0.0.1:18888');
      assert.equal(options.headless, false);
      actions.push('launch');
      return {
        newContext: async options => {
          assert.equal(options.serviceWorkers, 'block');
          return {addCookies: async given => assert.deepEqual(given, cookies),
            newPage: async () => page, close: async () => actions.push('context_closed')};
        },
        close: async () => actions.push('browser_closed'),
      };
    },
    connectOverCDP: () => { throw Error('persistent CDP must not be touched'); },
  };
  const result = await ephemeral.run('https://www.ozon.ru/product/sku-2732119014/',
    {chromium, cookies, display: ':95', proxy: 'socks5://127.0.0.1:18888'});
  assert.equal(result.status, 200);
  assert.equal(result.content, 'GMKtec M6 Ultra 32 GB');
  assert.deepEqual(actions, ['launch', 'fulfilled', 'context_closed', 'browser_closed']);
});

test('disposable browser blocks unrelated requests and closes on failure', async () => {
  let handler;
  const actions = [];
  const main = {};
  const page = {mainFrame: () => main, route: async (_, fn) => { handler = fn; },
    goto: async () => {
      await handler({request: () => ({url: () => 'https://evil.test/collect', method: () => 'GET',
        isNavigationRequest: () => false}), abort: async () => actions.push('aborted')});
      throw Error('navigation_failed');
    }};
  const chromium = {launch: async () => ({newContext: async () => ({addCookies: async () => {},
    newPage: async () => page, close: async () => actions.push('context_closed')}),
    close: async () => actions.push('browser_closed')})};
  await assert.rejects(ephemeral.run('https://www.ozon.ru/product/sku-2732119014/',
    {chromium, cookies, display: ':95', proxy: 'socks5://127.0.0.1:18888'}), /navigation_failed/);
  assert.deepEqual(actions, ['aborted', 'context_closed', 'browser_closed']);
});
