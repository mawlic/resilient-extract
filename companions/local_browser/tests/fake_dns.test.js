const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
function publicCheck(addresses, ranges='') {
  const module = {exports:{}};
  const req = name => name==='playwright' ? {} : name==='node:dns' ? {promises:{lookup:async()=>addresses.map(address=>({address}))}} : require(name);
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../browser_worker.js'),'utf8')+'\n;module.exports.check=publicUrl;', {require:req,module,process:{env:{HERMES_BROWSER_FAKE_IP_RANGES:ranges}},URL});
  return module.exports.check;
}
test('explicit router FakeDNS range permits DNS answers, not literal private targets',async()=>{
  const check=publicCheck(['198.18.5.7'],'198.18.0.0/15');
  assert.equal(await check('https://yandex.ru/search'),true);
  assert.equal(await check('https://198.18.5.7/'),false);
});
test('FakeDNS never permits LAN, metadata, mixed answers or broad ranges',async()=>{
  for(const ip of ['127.0.0.1','10.1.2.3','192.168.1.1','169.254.169.254','100.100.100.200']) assert.equal(await publicCheck([ip],'198.18.0.0/15')('https://example.org/'),false);
  assert.equal(await publicCheck(['198.18.2.3','10.1.1.1'],'198.18.0.0/15')('https://example.org/'),false);
  assert.equal(await publicCheck(['198.18.2.3'],'0.0.0.0/0')('https://example.org/'),false);
  assert.equal(await publicCheck(['198.18.2.3'])('https://example.org/'),false);
});

test('IPv6 benchmark range needs an exact declaration and never allows literals',async()=>{
 assert.equal(await publicCheck(['2001:2::123'])('https://example.org/'),false);
 const check=publicCheck(['2001:2::123'],'198.18.0.0/15,2001:2::/48');
 assert.equal(await check('https://example.org/'),true);
 assert.equal(await check('https://[2001:2::123]/'),false);
});
