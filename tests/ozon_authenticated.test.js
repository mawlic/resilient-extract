'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const auth = require('../ozon_authenticated.js');

function fakeClient({signedIn=true, status=200, signedInSequence=null, accountStatus=200}={}) {
  const calls=[];
  let handler;
  let page='about:blank',accountReads=0;
  return {calls, client:{
    onEvent(fn){handler=fn},
    async call(method, params={}, sessionId) {
      calls.push({method, params, sessionId});
      if(method==='Target.createTarget') return {targetId:'A'.repeat(32)};
      if(method==='Target.attachToTarget') return {sessionId:'session'};
      if(method==='Page.getFrameTree') return {frameTree:{frame:{id:'main'}}};
      if(method==='Page.navigate') {page=params.url;
        await handler?.({method:'Network.responseReceived',
          sessionId:'session',params:{type:'Document',frameId:'main',response:{status:page.includes('/my/')?accountStatus:status}}});
        return {frameId:'main'}};
      if(method==='Runtime.evaluate') return {result:{value:page.includes('/my/')
        ? {url:'https://www.ozon.ru/ozonid',
           signedIn:Array.isArray(signedInSequence)
             ? signedInSequence[Math.min(accountReads++,signedInSequence.length-1)] : signedIn,
           challenge:false}
        : {url:'https://www.ozon.ru/product/sku-2732119014/?__rr=1',
           title:'GMKtec M6',content:'GMKtec Ryzen 7640HS',challenge:false}}};
      if(method==='Target.closeTarget') return {success:true};
      if(method==='Target.getTargets') return {targetInfos:[]};
      return {};
    },
    async close(){calls.push({method:'disconnect'})},
    async emit(method,params){return await handler({method,params,sessionId:'session'})},
  }};
}

test('uses one owned tab in existing signed-in browser; no cookie copying',async()=>{
  const {client,calls}=fakeClient();
  const result=await auth.run('https://www.ozon.ru/product/sku-2732119014/',
    {client,lease:'a'.repeat(32),saveLease:async()=>{}});
  assert.equal(result.authenticated,true);
  assert.equal(result.content,'GMKtec Ryzen 7640HS');
  assert.deepEqual(calls.filter(c=>c.method==='Page.navigate').map(c=>c.params.url),
    ['https://www.ozon.ru/my/','https://www.ozon.ru/product/sku-2732119014/']);
  assert.equal(calls.filter(c=>c.method==='Target.createTarget').length,1);
  assert.equal(calls.filter(c=>c.method==='Target.closeTarget').length,1);
  assert.equal(calls.some(c=>/Cookie/.test(c.method)),false);
});

test('transient account-control render is rechecked before declaring login required',async()=>{
  const {client,calls}=fakeClient({signedInSequence:[false,true]});
  const result=await auth.run('https://www.ozon.ru/product/sku-2732119014/',
    {client,lease:'3'.repeat(32),saveLease:async()=>{}});
  assert.equal(result.authenticated,true);
  assert.equal(result.content,'GMKtec Ryzen 7640HS');
  assert.equal(calls.filter(c=>c.method==='Runtime.evaluate').length,3);
  assert.equal(calls.filter(c=>c.method==='Target.closeTarget').length,1);
});

test('missing account session fails closed before product navigation',async()=>{
  const {client,calls}=fakeClient({signedIn:false});
  const result=await auth.run('https://www.ozon.ru/product/sku-2732119014/',
    {client,lease:'b'.repeat(32),saveLease:async()=>{}});
  assert.equal(result.error,'login_required');
  assert.equal(result.human_action,'login_required');
  assert.deepEqual(calls.filter(c=>c.method==='Page.navigate').map(c=>c.params.url),
    ['https://www.ozon.ru/my/']);
  assert.equal(calls.filter(c=>c.method==='Target.closeTarget').length,1);
});

test('cleanup retains owned lease if target closure is not verified',async()=>{
  const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'ozon-auth-lease-test-'));
  const lease='d'.repeat(32),target='B'.repeat(32);
  const file=path.join(dir,lease+'.json');
  try {
    fs.writeFileSync(file,JSON.stringify({lease,targetId:target}));
    const client={call:async method=>method==='Target.getTargets'
      ? {targetInfos:[{targetId:target,type:'page',url:'https://www.ozon.ru/product/sku-1/'}]}
      : {success:true}};
    await assert.rejects(auth.cleanup(lease,target,client,{leaseDir:dir}),/close_unverified/);
    assert.equal(fs.existsSync(file),true);
  } finally {fs.rmSync(dir,{recursive:true,force:true})}
});

test('missing child lease cannot prove ownership of a navigated supplied tab',async()=>{
  const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'ozon-auth-lease-test-'));
  const lease='e'.repeat(32),target='C'.repeat(32);
  const calls=[];
  try {
    const client={call:async(method,params)=>{calls.push({method,params});
      if(method==='Target.getTargets')return {targetInfos:[
        {targetId:target,type:'page',url:'https://www.ozon.ru/product/sku-1/'}]};
      throw Error('must not close unowned tab');
    }};
    await assert.rejects(auth.cleanup(lease,target,client,{leaseDir:dir}),/lease_mismatch/);
    assert.equal(calls.some(x=>x.method==='Target.closeTarget'),false);
  } finally {fs.rmSync(dir,{recursive:true,force:true})}
});

test('missing child lease does not close a different marked tab when supplied target is live',async()=>{
  const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'ozon-auth-lease-test-'));
  const lease='f'.repeat(32),target='D'.repeat(32),other='E'.repeat(32);
  const calls=[];
  try {
    const client={call:async(method,params)=>{calls.push({method,params});
      if(method==='Target.getTargets')return {targetInfos:[
        {targetId:target,type:'page',url:'https://www.ozon.ru/product/sku-1/'},
        {targetId:other,type:'page',url:'about:blank#hermes-ozon-'+lease}]};
      throw Error('must not close wrong tab');
    }};
    await assert.rejects(auth.cleanup(lease,target,client,{leaseDir:dir}),/lease_mismatch/);
    assert.equal(calls.some(x=>x.method==='Target.closeTarget'),false);
  } finally {fs.rmSync(dir,{recursive:true,force:true})}
});

test('recorded child lease permits closing the exact navigated target',async()=>{
  const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'ozon-auth-lease-test-'));
  const lease='1'.repeat(32),target='F'.repeat(32),file=path.join(dir,lease+'.json');
  const closed=[];
  let live=true;
  try {
    fs.writeFileSync(file,JSON.stringify({lease,targetId:target}));
    const client={call:async(method,params)=>{
      if(method==='Target.getTargets')return {targetInfos:live
        ? [{targetId:target,type:'page',url:'https://www.ozon.ru/product/sku-1/'}]:[]};
      if(method==='Target.closeTarget'){closed.push(params.targetId);live=false;return {success:true}}
      throw Error(method);
    }};
    assert.deepEqual(await auth.cleanup(lease,target,client,{leaseDir:dir}),{closed:true});
    assert.deepEqual(closed,[target]);
    assert.equal(fs.existsSync(file),false);
  } finally {fs.rmSync(dir,{recursive:true,force:true})}
});

test('missing child lease closes only the exact marker-matching supplied target',async()=>{
  const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'ozon-auth-lease-test-'));
  const lease='2'.repeat(32),target='F'.repeat(32);
  const closed=[];
  let live=true;
  try {
    const client={call:async(method,params)=>{
      if(method==='Target.getTargets')return {targetInfos:live
        ? [{targetId:target,type:'page',url:'about:blank#hermes-ozon-'+lease}]:[]};
      if(method==='Target.closeTarget'){closed.push(params.targetId);live=false;return {success:true}}
      throw Error(method);
    }};
    assert.deepEqual(await auth.cleanup(lease,target,client,{leaseDir:dir}),{closed:true});
    assert.deepEqual(closed,[target]);
  } finally {fs.rmSync(dir,{recursive:true,force:true})}
});

test('request guard rejects writes and off-origin fetches',async()=>{
  const {client,calls}=fakeClient();
  await auth.run('https://www.ozon.ru/product/sku-2732119014/',
    {client,lease:'c'.repeat(32),saveLease:async()=>{}});
  await client.emit('Fetch.requestPaused',{requestId:'p1',request:{url:'https://xapi.ozon.ru/save',method:'POST'},resourceType:'XHR',frameId:'main'});
  await client.emit('Fetch.requestPaused',{requestId:'p2',request:{url:'https://evil.test/',method:'GET'},resourceType:'Document',frameId:'main'});
  assert.equal(calls.filter(c=>c.method==='Fetch.failRequest').length,2);
  assert.equal(calls.filter(c=>c.method==='Fetch.continueRequest').length,0);
});


test('blocked account transport is not an actionable login request',async()=>{
  const {client,calls}=fakeClient({signedIn:false,accountStatus:403});
  const result=await auth.run('https://www.ozon.ru/product/sku-2732119014/',
    {client,lease:'4'.repeat(32),saveLease:async()=>{}});
  assert.equal(result.error,'connection_failed');
  assert.equal(result.human_action,undefined);
  assert.equal(calls.filter(c=>c.method==='Page.navigate').length,1);
  assert.equal(calls.filter(c=>c.method==='Target.closeTarget').length,1);
});
