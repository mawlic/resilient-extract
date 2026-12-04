'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {spawnSync} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const remote = require('../ozon_remote.js');
const LOCAL = {local:true, cdpEndpoint:'http://127.0.0.1:9228'};
const anonymousSeed = {cookies:['__Secure-ETC','xcid','__Secure-ext_xcid','__Secure-ab-group','abt_data']
  .map(name => ({name, value:'fixture', domain:'.ozon.ru', path:'/'}))};
const scratchDirs = [];
function tempDir(prefix) {
  const dir = fs.mkdtempSync(path.join(require('node:os').tmpdir(), prefix));
  scratchDirs.push(dir);
  return dir;
}
test.after(() => {
  for (const dir of scratchDirs) fs.rmSync(dir, {recursive: true, force: true});
});

test('parent cleanup closes the exact target after remote process is killed before finally', () => {
  const dir = tempDir('ozon-kill-');
  const state = path.join(dir, 'tabs.json');
  const lease = 'a'.repeat(32);
  const owned = 'A'.repeat(32), other = 'B'.repeat(32);
  fs.writeFileSync(state, JSON.stringify([other]));
  try {
    const code = `
      const fs=require('node:fs');
      const remote=require(${JSON.stringify(path.join(__dirname, '../ozon_remote.js'))});
      const session={send:async(method,args)=>{
        if(method==='Target.createTarget') {
          const tabs=JSON.parse(fs.readFileSync(${JSON.stringify(state)}));
          tabs.push(${JSON.stringify(owned)});
          fs.writeFileSync(${JSON.stringify(state)},JSON.stringify(tabs));
          return {targetId:${JSON.stringify(owned)}};
        }
        return {};
      }};
      remote.run('https://ozon.ru/', {connectOverCDP: async()=>({
        contexts:()=>[{}],newBrowserCDPSession:async()=>session
      })}, ${JSON.stringify(lease)}, {leaseDir:${JSON.stringify(dir)},
          onTarget:()=>process.exit(87)});
    `;
    const killed = spawnSync(process.execPath, ['-e', code], {timeout: 2000});
    assert.equal(killed.status, 87, String(killed.stderr));
    assert.deepEqual(JSON.parse(fs.readFileSync(state)), [other, owned]);
    const session = {send: async (method, args) => {
      if (method === 'Target.getTargets') return {targetInfos: JSON.parse(fs.readFileSync(state))
        .map(targetId => ({targetId, type: 'page', url: 'https://ozon.ru/'}))};
      if (method === 'Target.closeTarget') {
        const tabs = JSON.parse(fs.readFileSync(state));
        fs.writeFileSync(state, JSON.stringify(tabs.filter(id => id !== args.targetId)));
        return {success: true};
      }
      throw Error(method);
    }};
    return remote.cleanup(lease, owned, {connectOverCDP: async endpoint => {
      assert.equal(endpoint, 'http://127.0.0.1:9226');
      return {newBrowserCDPSession:async()=>session};
    }}, {leaseDir: dir}).then(result => {
      assert.deepEqual(result, {closed:true});
      assert.deepEqual(JSON.parse(fs.readFileSync(state)), [other]);
      assert.deepEqual(fs.readdirSync(dir).filter(f => f.endsWith('.json')), ['tabs.json']);
    });
  } finally { /* Temporary directory is confined to the test scratch area. */ }
});

test('failed CDP closure retains remote lease and retries without touching another target', async () => {
  const dir = tempDir('ozon-retry-');
  const lease = 'd'.repeat(32), owned = 'C'.repeat(32), other = 'D'.repeat(32);
  fs.writeFileSync(path.join(dir, lease + '.json'), JSON.stringify({lease, targetId: owned}));
  let attempts = 0;
  const closed = [];
  const chromium = {connectOverCDP: async () => ({newBrowserCDPSession:async()=>({
    send:async(method, args)=>{
      if (method === 'Target.getTargets') return {targetInfos: [owned, other]
        .map(targetId => ({targetId, type:'page', url:'https://ozon.ru/'}))};
      if (method === 'Target.closeTarget') {
        attempts++;
        if (attempts === 1) throw Error('CDP temporarily unavailable');
        closed.push(args.targetId);
        return {success:true};
      }
    },
  })})};
  await assert.rejects(remote.cleanup(lease, owned, chromium, {leaseDir:dir}));
  assert.ok(fs.existsSync(path.join(dir, lease + '.json')));
  await assert.rejects(remote.cleanup(lease, other, chromium, {leaseDir:dir}), /lease_mismatch/);
  assert.deepEqual(await remote.cleanup(lease, owned, chromium, {leaseDir:dir}), {closed:true});
  assert.deepEqual(closed, [owned]);
  assert.ok(!fs.existsSync(path.join(dir, lease + '.json')));
});

test('parent recovers marked target if killed between createTarget and remote lease write', async () => {
  const dir = tempDir('ozon-marker-');
  const lease = 'e'.repeat(32), owned = 'E'.repeat(32), other = 'F'.repeat(32);
  const state = path.join(dir, 'targets.json');
  fs.writeFileSync(state, JSON.stringify([{targetId:other,type:'page',url:'about:blank#other'}]));
  const code = `
    const fs=require('node:fs'); const remote=require(${JSON.stringify(path.join(__dirname,'../ozon_remote.js'))});
    remote.run('https://ozon.ru/', {connectOverCDP:async()=>({contexts:()=>[{}],
      newBrowserCDPSession:async()=>({send:async(method,args)=>{
        if(method==='Target.createTarget') {
          const targets=JSON.parse(fs.readFileSync(${JSON.stringify(state)}));
          targets.push({targetId:${JSON.stringify(owned)},type:'page',url:args.url});
          fs.writeFileSync(${JSON.stringify(state)},JSON.stringify(targets));
          process.exit(88);
        }
      }})})}, ${JSON.stringify(lease)}, {leaseDir:${JSON.stringify(dir)}});
  `;
  const killed = spawnSync(process.execPath, ['-e', code], {timeout:2000});
  assert.equal(killed.status, 88, String(killed.stderr));
  assert.ok(!fs.existsSync(path.join(dir, lease + '.json')));
  const session={send:async(method,args)=>{
    if(method==='Target.getTargets') return {targetInfos:JSON.parse(fs.readFileSync(state))};
    if(method==='Target.closeTarget') {
      const targets=JSON.parse(fs.readFileSync(state));
      fs.writeFileSync(state,JSON.stringify(targets.filter(t=>t.targetId!==args.targetId)));
      return {success:true};
    }
  }};
  assert.deepEqual(await remote.cleanup(lease, '', {connectOverCDP:async()=>({
    newBrowserCDPSession:async()=>session,
  })}, {leaseDir:dir}), {closed:true});
  assert.deepEqual(JSON.parse(fs.readFileSync(state)), [{targetId:other,type:'page',url:'about:blank#other'}]);
});

function fakeBrowser({redirect, fail} = {}) {
  const leaseDir = tempDir('ozon-unit-');
  const events = {tabs: 0, closed: 0, contextsClosed: 0, browserClosed: 0, route: null, fulfilled: 0, aborted: 0};
  const main = {};
  let initialUrl = '';
  let live = false;
  const page = {
    mainFrame: () => main,
    route: async (_pattern, handler) => { events.route = handler; },
    goto: async (_url, options) => {
      assert.equal(options.waitUntil, 'domcontentloaded');
      const target = redirect || 'https://www.ozon.ru/product/1/';
      let response;
      await events.route({request: () => ({url: () => target, method: () => 'GET',
        isNavigationRequest: () => true, frame: () => main}),
        abort: async () => { events.aborted++; },
        fetch: async (opts) => { assert.equal(opts.maxRedirects, 0); return {
          status: () => 200, headers: () => ({}), body: async () => Buffer.from('ok'),
        }; },
        fulfill: async () => { events.fulfilled++; },
      });
      if (fail) throw Error('navigation failed');
      initialUrl = target;
      return response || {status: () => 200};
    },
    url: () => initialUrl || redirect || 'https://www.ozon.ru/product/1/',
    waitForTimeout: async () => {},
    evaluate: async () => ({title: 'GMKtec', content: 'Visible product content'}),
    close: async () => { events.closed++; },
  };
  const context = {newPage: async () => page, pages: () => live ? [page] : [],
    close: () => { events.contextsClosed++; }};
  const session = {send: async (method, args) => {
    if (method === 'Target.createTarget') {
      events.tabs++; live = true; initialUrl = args.url;
      return {targetId: 'A'.repeat(32)};
    }
    if (method === 'Target.getTargets') return {targetInfos: live ?
      [{targetId: 'A'.repeat(32), type: 'page', url: initialUrl}] : []};
    if (method === 'Target.closeTarget') {
      assert.equal(args.targetId, 'A'.repeat(32));
      events.closed++; live = false; return {success: true};
    }
    throw Error(method);
  }};
  const browser = {contexts: () => [context], newBrowserCDPSession: async () => session,
    close: () => { events.browserClosed++; }};
  return {browser, events, leaseDir};
}

const LEASE = 'c'.repeat(32);

test('local mode refuses unsafe seed before connecting to CDP', async () => {
  const dir=tempDir('ozon-seed-'), file=path.join(dir,'seed.json');
  fs.writeFileSync(file,JSON.stringify(anonymousSeed),{mode:0o644});
  let connected=false;
  await assert.rejects(remote.run('https://ozon.ru/',{connectOverCDP:async()=>{connected=true}},
    LEASE,{...LOCAL,seedPath:file}),/unsafe_seed/);
  assert.equal(connected,false);
});

test('local extraction uses only an ephemeral seeded context and disposes exact owned context', async () => {
  const dir = tempDir('ozon-local-'), seed = path.join(dir,'seed.json');
  fs.writeFileSync(seed, JSON.stringify(anonymousSeed), {mode:0o600});
  const contextId = 'owned-context', other = 'unrelated-context';
  const events = {defaultRead:0, cookies:0, disposed:[], requests:[]};
  const frame = {}, marker = `about:blank#hermes-ozon-${LEASE}`;
  let url = 'about:blank', handler;
  const page = {url:()=>url, mainFrame:()=>frame,
    route:async (_pattern, cb)=>{handler=cb},
    goto:async target=>{
      if (target === marker) {url=target; return null;}
      await handler({request:()=>({url:()=>target,method:()=> 'GET',isNavigationRequest:()=>true,frame:()=>frame}),
        fetch:async()=>({status:()=>200,headers:()=>({}),body:async()=>Buffer.from('ok')}),
        fulfill:async()=>{},abort:async()=>{throw Error('unexpected abort')}});
      url=target;return {status:()=>200};
    },waitForTimeout:async()=>{},evaluate:async()=>({title:'GMKtec',content:'Visible product content'})};
  const session = {send:async(method,args)=>{
    if(method==='Target.getTargetInfo') return {targetInfo:{targetId:'A'.repeat(32), browserContextId:contextId}};
    if(method==='Target.getBrowserContexts') return {browserContextIds:[contextId,other]};
    if(method==='Target.disposeBrowserContext') {events.disposed.push(args.browserContextId);return {}};
    if(method==='Target.getTargets') return {targetInfos:[]};
    throw Error(method);
  }};
  const context = {addCookies:async cookies=>{events.cookies++;assert.deepEqual(cookies, anonymousSeed.cookies)},
    newPage:async()=>page,newCDPSession:async p=>{assert.equal(p,page);return session},
    close:async()=>{throw Error('cleanup must use exact CDP context ID')}};
  const browser={contexts:()=>{events.defaultRead++;throw Error('default profile touched')},
    newContext:async options=>{assert.equal(options.serviceWorkers,'block');return context},
    newBrowserCDPSession:async()=>session};
  const chromium={connectOverCDP:async endpoint=>{assert.equal(endpoint,LOCAL.cdpEndpoint);return browser}};
  const row=await remote.run('https://ozon.ru/product/1/',chromium,LEASE,{...LOCAL,leaseDir:dir,seedPath:seed});
  assert.equal(row.status,200);
  assert.deepEqual(events.disposed,[contextId]);
  assert.equal(events.cookies,1);
  assert.equal(events.defaultRead,0);
  assert.ok(!fs.existsSync(path.join(dir,LEASE+'.json')));
});

test('local cleanup refuses unleased live context even when caller supplies its ID', async () => {
  const dir=tempDir('ozon-unleased-'), lease='9'.repeat(32), disposed=[];
  const session={send:async method=>{
    if(method==='Target.getTargets') return {targetInfos:[]};
    if(method==='Target.getBrowserContexts') return {browserContextIds:['other']};
    if(method==='Target.disposeBrowserContext') {disposed.push('other');return {}};
  }};
  const chromium={connectOverCDP:async()=>({newBrowserCDPSession:async()=>session})};
  await assert.rejects(remote.cleanup(lease,'other',chromium,{...LOCAL,leaseDir:dir}),/lease_mismatch/);
  assert.deepEqual(disposed,[]);
});

test('local cleanup ignores supplied foreign ID and only disposes recorded context', async () => {
  const dir=tempDir('ozon-context-'), lease='b'.repeat(32);
  fs.writeFileSync(path.join(dir,lease+'.json'),JSON.stringify({lease,contextId:'owned-context'}));
  const disposed=[];
  const session={send:async(method,args)=>{
    if(method==='Target.getBrowserContexts') return {browserContextIds:['owned-context','other-context']};
    if(method==='Target.disposeBrowserContext') {disposed.push(args.browserContextId);return {}};
    throw Error(method);
  }};
  const chromium={connectOverCDP:async()=>({newBrowserCDPSession:async()=>session})};
  await assert.rejects(remote.cleanup(lease,'other-context',chromium,{...LOCAL,leaseDir:dir}),/lease_mismatch/);
  assert.deepEqual(disposed,[]);
  assert.deepEqual(await remote.cleanup(lease,'owned-context',chromium,{...LOCAL,leaseDir:dir}),{closed:true});
  assert.deepEqual(disposed,['owned-context']);
  assert.ok(!fs.existsSync(path.join(dir,lease+'.json')));
});

test('local marker recovery only disposes its isolated context after crash before lease write', async () => {
  const dir=tempDir('ozon-marker-context-'), lease='f'.repeat(32);
  const disposed=[];
  const session={send:async(method,args)=>{
    if(method==='Target.getTargets') return {targetInfos:[
      {type:'page',targetId:'A',url:`about:blank#hermes-ozon-${lease}`,browserContextId:'owned'},
      {type:'page',targetId:'B',url:'https://ozon.ru/',browserContextId:'other'}]};
    if(method==='Target.getBrowserContexts') return {browserContextIds:['owned','other']};
    if(method==='Target.disposeBrowserContext') {disposed.push(args.browserContextId);return {}};
    throw Error(method);
  }};
  const chromium={connectOverCDP:async()=>({newBrowserCDPSession:async()=>session})};
  assert.deepEqual(await remote.cleanup(lease,'',chromium,{...LOCAL,leaseDir:dir}),{closed:true});
  assert.deepEqual(disposed,['owned']);
});

test('uses dedicated Hermes CDP context, creates and closes only its tab', async () => {
  const {browser, events, leaseDir} = fakeBrowser();
  const row = await remote.run('https://www.ozon.ru/product/1/', {connectOverCDP: async endpoint => {
    assert.equal(endpoint, 'http://127.0.0.1:9226'); return browser;
  }}, LEASE, {leaseDir});
  assert.equal(row.content, 'Visible product content');
  assert.deepEqual([events.tabs, events.closed, events.contextsClosed, events.browserClosed], [1, 1, 0, 0]);
  assert.equal(events.fulfilled, 1);
});

test('KZ-local mode targets its own loopback CDP for navigation and cleanup', async () => {
  const {browser, leaseDir} = fakeBrowser();
  const endpoints = [];
  const chromium = {connectOverCDP: async endpoint => {
    endpoints.push(endpoint); return browser;
  }};
  const options = {leaseDir, cdpEndpoint: 'http://127.0.0.1:9228'};
  const row = await remote.run('https://www.ozon.ru/product/1/', chromium, LEASE, options);
  assert.equal(row.status, 200);
  fs.writeFileSync(path.join(leaseDir, LEASE + '.json'),
    JSON.stringify({lease: LEASE, targetId: 'A'.repeat(32)}));
  await remote.cleanup(LEASE, 'A'.repeat(32), chromium, options);
  assert.ok(endpoints.length >= 3);
  assert.ok(endpoints.every(endpoint => endpoint === 'http://127.0.0.1:9228'));
});

test('attaches to owner page when CDP page event arrives before marker URL', async () => {
  const {browser, events, leaseDir} = fakeBrowser();
  const context = browser.contexts()[0];
  const pages = context.pages;
  let seen = 0;
  context.pages = () => {
    if (++seen === 1) return [{url: () => 'about:blank'}];
    return pages();
  };
  context.waitForEvent = async () => { throw Error('page event already fired'); };
  const row = await remote.run('https://ozon.ru/', {connectOverCDP:async()=>browser}, LEASE, {leaseDir});
  assert.equal(row.content, 'Visible product content');
  assert.equal(events.closed, 1);
});

test('redirect to another host is aborted before network and tab closes', async () => {
  const {browser, events, leaseDir} = fakeBrowser({redirect: 'https://evil.test/steal', fail: true});
  await assert.rejects(remote.run('https://ozon.ru/', {connectOverCDP: async () => browser}, LEASE, {leaseDir}));
  assert.equal(events.aborted, 1);
  assert.equal(events.fulfilled, 0);
  assert.equal(events.closed, 1);
});

test('refuses unsafe initial URL without CDP connection', async () => {
  let connected = false;
  await assert.rejects(remote.run('https://user@ozon.ru/', {
    connectOverCDP: async () => { connected = true; },
  }));
  assert.equal(connected, false);
});

test('aborts cross-origin Location before fulfilling redirect', async () => {
  const {browser, events, leaseDir} = fakeBrowser();
  const context = browser.contexts()[0];
  const page = await context.newPage();
  // Exercise the real route handler without navigating outside Ozon.
  await remote.run('https://ozon.ru/', {connectOverCDP: async () => browser}, LEASE, {leaseDir});
  const frame = page.mainFrame();
  await events.route({request: () => ({url: () => 'https://ozon.ru/', method: () => 'GET',
    isNavigationRequest: () => true, frame: () => frame}),
    abort: async () => { events.aborted++; },
    fetch: async () => ({status: () => 302, headers: () => ({location: '//evil.test/'}),
      body: async () => Buffer.from('redirect')}),
    fulfill: async () => { events.fulfilled++; },
  });
  assert.equal(events.aborted, 1);
  assert.equal(events.fulfilled, 1); // only the original Ozon request
});

test('aborts mutation requests before network', async () => {
  const {browser, events, leaseDir} = fakeBrowser();
  const page = await browser.contexts()[0].newPage();
  await remote.run('https://ozon.ru/', {connectOverCDP: async () => browser}, LEASE, {leaseDir});
  await events.route({request: () => ({method: () => 'POST'}), abort: async () => {events.aborted++;}});
  assert.equal(events.aborted, 1);
});

test('all subresources and iframe navigations deny private and foreign URLs', async () => {
  const {browser, events, leaseDir} = fakeBrowser();
  await remote.run('https://ozon.ru/', {connectOverCDP: async () => browser}, LEASE, {leaseDir});
  const otherFrame = {};
  for (const url of ['http://127.0.0.1:9224/json', 'http://localhost/',
    'https://192.168.1.1/', 'https://169.254.169.254/latest/meta-data/',
    'https://evil.test/', 'https://ozon.ru.evil.test/', 'https://www.ozon.ru@evil.test/']) {
    for (const navigation of [false, true]) {
      let aborted = 0, continued = 0;
      await events.route({request: () => ({url: () => url, method: () => 'GET',
        isNavigationRequest: () => navigation, frame: () => otherFrame}),
        abort: async () => {aborted++}, continue: async () => {continued++}});
      assert.deepEqual([aborted, continued], [1, 0], url);
    }
  }
});

test('only observed exact Ozon and asset hosts GET or HEAD continue for subresources', async () => {
  const {browser, events, leaseDir} = fakeBrowser();
  await remote.run('https://ozon.ru/', {connectOverCDP: async () => browser}, LEASE, {leaseDir});
  for (const host of ['ozon.ru', 'www.ozon.ru', 'xapi.ozon.ru', 'ir.ozone.ru', 'st.ozone.ru']) {
    let continued = 0;
    for (const method of ['GET', 'HEAD']) {
      await events.route({request: () => ({url: () => `https://${host}/asset`,
        method: () => method, isNavigationRequest: () => false}),
        abort: async () => {}, continue: async () => {continued++}});
    }
    assert.equal(continued, 2, host);
  }
  let aborted = 0;
  await events.route({request: () => ({url: () => 'https://xapi.ozon.ru/api',
    method: () => 'POST'}), abort: async () => {aborted++}});
  assert.equal(aborted, 1);
});

test('iframe navigation never accesses allowlisted subresource hosts', async () => {
  const {browser, events, leaseDir} = fakeBrowser();
  await remote.run('https://ozon.ru/', {connectOverCDP: async () => browser}, LEASE, {leaseDir});
  for (const host of ['xapi.ozon.ru', 'ir.ozone.ru', 'st.ozone.ru']) {
    let aborted = 0;
    await events.route({request: () => ({url: () => `https://${host}/`, method: () => 'GET',
      isNavigationRequest: () => true, frame: () => ({})}),
      abort: async () => {aborted++}, continue: async () => {}});
    assert.equal(aborted, 1, host);
  }
});

test('limits UTF-8 JSON output even for multibyte page text', async () => {
  const {browser, leaseDir} = fakeBrowser();
  const page = await browser.contexts()[0].newPage();
  page.evaluate = async () => ({title: 'Ozon', content: 'я'.repeat(90000)});
  const row = await remote.run('https://ozon.ru/', {connectOverCDP: async () => browser}, LEASE, {leaseDir});
  assert.equal(row.partial, true);
  assert.ok(Buffer.byteLength(JSON.stringify(row), 'utf8') < 150000);
});

test('CLI exits after result despite persistent CDP socket', () => {
  const source = fs.readFileSync(path.join(__dirname, '../ozon_remote.js'), 'utf8');
  const leaseDir = tempDir('ozon-cli-');
  const shim = `
    const Module=require('node:module');
    const load=Module._load;
    Module._load=function(id,...args){
      if (id==='playwright') {
        const frame={};let handler;
        const route={request:()=>({url:()=> 'https://ozon.ru/',method:()=> 'GET',
          isNavigationRequest:()=>true,frame:()=>frame}),abort:async()=>{},
          fetch:async()=>({status:()=>200,headers:()=>({}),body:async()=>Buffer.from('ok')}),
          fulfill:async()=>{}};
        const page={mainFrame:()=>frame,route:async(_,h)=>{handler=h},
          goto:async()=>{await handler(route);targetUrl='https://ozon.ru/';return {status:()=>200}},
          url:()=> targetUrl,waitForTimeout:async()=>{},
          evaluate:async()=>({title:'Ozon',content:'Product'}),close:async()=>{}};
        let live=false, targetUrl='';
        const session={send:async(method,args)=>{
          if(method==='Target.createTarget') {live=true;targetUrl=args.url;return {targetId:'A'.repeat(32)}}
          if(method==='Target.getTargets') return {targetInfos:live?[{targetId:'A'.repeat(32),type:'page',url:targetUrl}]:[]};
          if(method==='Target.closeTarget') {live=false;return {success:true}};
        }};
        return {chromium:{connectOverCDP:async()=>{
          setInterval(()=>{},1000);return {contexts:()=>[{pages:()=>[page]}],newBrowserCDPSession:async()=>session};
        }}};
      }return load.call(this,id,...args);
    };
    eval(${JSON.stringify(source)});
  `;
  const result = spawnSync(process.execPath, ['-e', shim], {
    input: JSON.stringify({url:'https://ozon.ru/', lease: LEASE}), timeout: 2000,
    env: {...process.env, HERMES_OZON_REMOTE_LEASE_DIR: leaseDir},
  });
  assert.equal(result.status, 0, String(result.error || result.stderr));
  assert.equal(JSON.parse(result.stdout).content, 'Product');
});

test('remote node has its own kill deadline when CDP never responds', () => {
  const source = fs.readFileSync(path.join(__dirname, '../ozon_remote.js'), 'utf8');
  const shim = `
    const Module=require('node:module'); const original=Module._load;
    Module._load=function(id,...args){
      if(id==='playwright')
        return {chromium:{connectOverCDP:()=>new Promise(()=>{})}};
      return original.call(this,id,...args);
    };
    eval(${JSON.stringify(source.replace('setTimeout(() => process.exit(124), 20000)', 'setTimeout(() => process.exit(124), 60)'))});
  `;
  const result = spawnSync(process.execPath, ['-e', shim], {
    input: JSON.stringify({url:'https://ozon.ru/',lease:LEASE}), timeout: 1000,
  });
  assert.equal(result.status, 124, String(result.error || result.stderr));
});
