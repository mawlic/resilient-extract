'use strict';
const test=require('node:test');const assert=require('node:assert/strict');
const {cdpEndpoint}=require('../ozon_authenticated.js');
test('Ozon can share the main loopback browser instead of requiring a second Chrome',()=>{
  assert.equal(typeof cdpEndpoint,'function');
  assert.equal(cdpEndpoint('http://127.0.0.1:9224'),'http://127.0.0.1:9224');
  for(const url of ['http://example.com:9224','http://127.0.0.1:9224/secret','http://x:y@127.0.0.1:9224','https://127.0.0.1:9224','http://127.0.0.1:9224/?token=x'])
    assert.throws(()=>cdpEndpoint(url),/unsafe_cdp_endpoint/);
});
