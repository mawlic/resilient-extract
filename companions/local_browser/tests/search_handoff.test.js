const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function load() {
  const source = fs.readFileSync(path.join(__dirname, '../browser_worker.js'), 'utf8');
  const module = {exports:{}};
  const sandbox = {module, require: n => n === 'playwright' ? {} : require(n), process:{env:{}}, URL};
  vm.runInNewContext(source + `;searchEngine = async (c,e,q,enabled) => c(e,q,enabled); module.exports.run=search;`, sandbox);
  return module.exports.run;
}

const G = 'A'.repeat(32), Y = 'B'.repeat(32);
const blocked = id => ({status:'challenge', human_action:'captcha', results:[], handoff_target:id});

test('blocked search hands off only one original-query visible challenge', async () => {
  const out = await load()(async (e,q,enabled) => {
    assert.equal(q, 'query'); assert.equal(enabled, true);
    return blocked(e === 'google' ? G : Y);
  }, 'query', {hold: true});
  assert.equal(out.handoff.engine, 'google');
  assert.equal(out.handoff.target, G);
});
test('usable sibling search never hands off a captcha', async () => {
  const out = await load()(async e => e === 'google' ? blocked(G) : {status:'ok',results:[{url:'https://example.org/',title:'Result'}]}, 'query', {hold:true});
  assert.equal(out.handoff, undefined);
  assert.equal(out.results.length, 1);
});
test('generic challenges and relaxed-query challenges are not handed off', async () => {
  const out = await load()(async (e,q,enabled) => {
    if (e === 'google') return {status:'challenge',results:[]};
    if (q.includes('/path')) return {status:'no-match',results:[]};
    assert.equal(enabled, false);
    return {status:'challenge',results:[],human_action:'captcha'};
  }, 'site:example.org/path query', {hold:true});
  assert.equal(out.handoff, undefined);
});
test('post-handoff retry uses only chosen engine and does not broaden or retain again', async () => {
  const calls = [];
  const query = 'site:example.org/path query';
  const out = await load()(async (...args) => {calls.push(args);return {status:'no-match',results:[]};}, query, {retryEngine:'google'});
  assert.deepEqual(calls, [['google', query, false]]);
  assert.equal(out.handoff, undefined);
});
