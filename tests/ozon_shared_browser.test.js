'use strict';
const test=require('node:test');const assert=require('node:assert/strict');
const {cdpEndpoint}=require('../ozon_authenticated.js');
test('Ozon can share the main loopback browser instead of requiring a second Chrome',()=>{
  assert.equal(typeof cdpEndpoint,'function');
  assert.equal(cdpEndpoint('http://127.0.0.1:9224'),'http://127.0.0.1:9224');
  for(const url of ['http://example.com:9224','http://127.0.0.1:9224/secret','http://x:***@127.0.0.1:9224','https://127.0.0.1:9224','http://127.0.0.1:9224/?token=x'])
    assert.throws(()=>cdpEndpoint(url),/unsafe_cdp_endpoint/);
});

test('CDP never defaults, normalizes ambiguous origins or accepts port zero', () => {
  for (const value of ['', 'http://127.1:9223', 'http://127.0.0.1:0', 'http://127.0.0.1:09223',
                       'http://127.0.0.1:65536', 'http://127.0.0.1:9223/../'])
    assert.throws(() => cdpEndpoint(value), /unsafe_cdp_endpoint/);
});

test('CLI crash and cleanup use only the child lease for the selected home and port', t => {
  const fs = require('node:fs');
  const path = require('node:path');
  const {spawnSync} = require('node:child_process');
  const root = fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'auth-cli-'));
  t.after(() => fs.rmSync(root, {recursive:true, force:true}));
  const fixture = path.join(root, 'fixture.cjs');
  fs.writeFileSync(fixture, `
    global.fetch = async (value, options) => {
      if (value !== process.env.HERMES_OZON_CDP_URL + '/json/version') throw Error('wrong endpoint');
      return {json: async () => ({webSocketDebuggerUrl:value.replace('http:', 'ws:').replace('/json/version', '/devtools/browser/abc')})};
    };
    global.WebSocket = class {
      constructor() { this.live = true; queueMicrotask(() => this.onopen()); }
      send(message) {
        const {id, method, params} = JSON.parse(message);
        let result;
        if (method === 'Target.createTarget') result = {targetId:'AAAA'};
        if (method === 'Target.attachToTarget') process.exit(71);
        if (method === 'Target.getTargets') result = {targetInfos:this.live ? [{targetId:'AAAA', type:'page', url:'https://www.ozon.ru/'}] : []};
        if (method === 'Target.closeTarget') {
          if (params.targetId !== 'AAAA') process.exit(72);
          this.live = false; result = {success:true};
        }
        this.onmessage({data:JSON.stringify({id, result})});
      }
      close() {}
    };
  `);
  const lease = 'a'.repeat(32);
  const invoke = (home, port, payload) => spawnSync(process.execPath,
    ['--require', fixture, require.resolve('../ozon_authenticated.js')], {
      env: {HOME:root, HERMES_HOME:path.join(root, home), HERMES_OZON_CDP_URL:`http://127.0.0.1:${port}`},
      input: JSON.stringify({lease, ...payload}), timeout: 5000, encoding:'utf8'
    });
  assert.equal(invoke('one', 9223, {url:'https://www.ozon.ru/'}).status, 71);
  const file = path.join(root, 'one/state/ozon-auth-browser-leases/cdp-9223/targets', lease + '.json');
  assert.ok(fs.existsSync(file));
  const cleanup = {action:'cleanup', targetId:'AAAA'};
  assert.equal(invoke('two', 9223, cleanup).status, 1);
  assert.equal(invoke('one', 9224, cleanup).status, 1);
  assert.ok(fs.existsSync(file));
  fs.renameSync(file, file + '.original');
  fs.symlinkSync(file + '.original', file);
  assert.equal(invoke('one', 9223, cleanup).status, 1);
  fs.renameSync(file + '.original', file);
  assert.equal(invoke('one', 9223, cleanup).status, 0);
  assert.ok(!fs.existsSync(file));
  fs.mkdirSync(path.join(root, 'three'));
  fs.symlinkSync(path.join(root, 'one/state'), path.join(root, 'three/state'), 'dir');
  assert.equal(invoke('three', 9223, {url:'https://www.ozon.ru/'}).status, 1);
  assert.ok(!fs.existsSync(file));
});
