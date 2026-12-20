'use strict';
// Read-only Ozon extraction in a new tab of the *existing* authenticated KZ profile.
// No cookie serialization and no Playwright browser-level auto-attachment.
const fs = require('node:fs');
const path = require('node:path');
const {allowed, allowedResource} = require('./ozon_remote.js');
function cdpEndpoint(value = process.env.HERMES_OZON_CDP_URL) {
  const match = typeof value === 'string' && /^http:\/\/127\.0\.0\.1:([1-9][0-9]{0,4})\/?$/.exec(value);
  if (!match || Number(match[1]) > 65535) throw Error('unsafe_cdp_endpoint');
  return `http://127.0.0.1:${match[1]}`;
}
function targetDirectory(endpoint) {
  const home = process.env.HERMES_HOME;
  if (!home || !path.isAbsolute(home)) throw Error('invalid_lease');
  let dir = home;
  for (const component of ['state', 'ozon-auth-browser-leases', `cdp-${endpoint.split(':').pop()}`, 'targets']) {
    dir = path.join(dir, component);
    if (fs.lstatSync(dir, {throwIfNoEntry:false})?.isSymbolicLink()) throw Error('invalid_lease');
  }
  return dir;
}
const validLease = x => typeof x === 'string' && /^[0-9a-f]{32}$/.test(x);
const validTarget = x => typeof x === 'string' && /^[0-9a-fA-F]{1,64}$/.test(x);
const marker = lease => 'about:blank#hermes-ozon-' + lease;

async function connect(endpoint) {
  const version = await (await fetch(endpoint + '/json/version', {redirect:'error', signal:AbortSignal.timeout(5000)})).json();
  const url = new URL(version.webSocketDebuggerUrl);
  if (url.protocol !== 'ws:' || url.hostname !== '127.0.0.1' || url.port !== new URL(endpoint).port ||
      url.username || url.password || url.search || url.hash ||
      !url.pathname.startsWith('/devtools/browser/')) throw Error('unsafe_cdp_endpoint');
  const ws = new WebSocket(url.href);
  await new Promise((resolve,reject)=>{const t=setTimeout(()=>reject(Error('cdp_timeout')),5000);
    ws.onopen=()=>{clearTimeout(t);resolve()};ws.onerror=()=>{clearTimeout(t);reject(Error('cdp_unavailable'))}});
  let next=0, listener=()=>{};
  const pending=new Map();
  ws.onmessage=event=>{let m;try{m=JSON.parse(event.data)}catch(_){return}
    if(m.id){const p=pending.get(m.id);if(p){pending.delete(m.id);clearTimeout(p.timer);
      m.error?p.reject(Error(m.error.message)):p.resolve(m.result)}return}
    Promise.resolve(listener(m)).catch(()=>{});
  };
  return {
    onEvent(fn){listener=fn},
    call(method,params={},sessionId){return new Promise((resolve,reject)=>{
      const id=++next,timer=setTimeout(()=>{pending.delete(id);reject(Error('cdp_timeout'))},6000);
      pending.set(id,{resolve,reject,timer});ws.send(JSON.stringify({id,method,params,
        ...(sessionId?{sessionId}:{})}));
    })},
    async close(){ws.close()}
  };
}

function requestAllowed(request,frameId,mainId,resourceType) {
  if(!request || !['GET','HEAD'].includes(request.method)) return false;
  if(resourceType==='Document') return request.method==='GET' && allowed(request.url);
  return allowedResource(request.url);
}

async function run(url,{client,lease,saveLease=()=>{},clearLease=()=>{}}) {
  if(!allowed(url)||!validLease(lease)) throw Error('url_refused');
  let target,session,closed=false,lastStatus=0,mainFrame='';
  try {
    ({targetId:target}=await client.call('Target.createTarget',{url:marker(lease)}));
    if(!validTarget(target)) throw Error('invalid_target');
    await saveLease(target);
    process.stderr.write('OZON_TARGET:'+target+'\n');
    ({sessionId:session}=await client.call('Target.attachToTarget',{targetId:target,flatten:true}));
    await client.call('Page.enable',{},session);
    await client.call('Network.enable',{},session);
    mainFrame=(await client.call('Page.getFrameTree',{},session)).frameTree?.frame?.id||'';
    client.onEvent(async m=>{
      if(m.sessionId!==session) return;
      if(m.method==='Network.responseReceived' && m.params.type==='Document' &&
         (!mainFrame || m.params.frameId===mainFrame)) lastStatus=m.params.response.status;
      if(m.method!=='Fetch.requestPaused') return;
      const p=m.params;
      const action=requestAllowed(p.request,p.frameId,mainFrame,p.resourceType)
        ? 'Fetch.continueRequest':'Fetch.failRequest';
      await client.call(action,action==='Fetch.failRequest'
        ? {requestId:p.requestId,errorReason:'BlockedByClient'}:{requestId:p.requestId},session);
    });
    await client.call('Fetch.enable',{patterns:[{urlPattern:'*',requestStage:'Request'}]},session);
    await client.call('Page.navigate',{url:'https://www.ozon.ru/my/'},session);
    await new Promise(r=>setTimeout(r,2600));
    let account;
    for(let attempt=0;attempt<5;attempt++){
      account=(await client.call('Runtime.evaluate',{expression:`(()=>{const b=(document.body?.innerText||'');
        const opening=(document.title+' '+b.slice(0,700)).toLowerCase();return {
          url:location.origin+location.pathname,
          signedIn:location.origin==='https://www.ozon.ru' && location.pathname==='/ozonid' &&
            b.includes('Выйти из аккаунта'),
          challenge:/captcha|вы не робот|похоже, нет соединения|доступ ограничен/.test(opening)
        }})()`,returnByValue:true},session)).result?.value;
      if(account?.signedIn||account?.challenge) break;
      if(attempt<4) await new Promise(r=>setTimeout(r,700));
    }
    if(!account?.signedIn && !account?.challenge && lastStatus!==200)
      return {error:'connection_failed'};
    if(!account?.signedIn) return {error:account?.challenge?'captcha':'login_required',
      human_action:account?.challenge?'captcha':'login_required'};
    lastStatus=0;
    await client.call('Page.navigate',{url},session);
    await new Promise(r=>setTimeout(r,1300));
    const product=(await client.call('Runtime.evaluate',{expression:`(()=>{const b=document.body?.innerText||'';
      const title=document.title||'';const opening=(title+' '+b.slice(0,700)).toLowerCase();return {
        url:location.href,title:title.slice(0,1000),content:b.slice(0,100001),
        challenge:/captcha|вы не робот|похоже, нет соединения|доступ ограничен/.test(opening)
      }})()`,returnByValue:true},session)).result?.value;
    if(!product || product.challenge || lastStatus!==200 || !allowed(product.url) ||
       !product.content?.trim()) return {error:product?.challenge?'captcha':'auth_unavailable',
         human_action:product?.challenge?'captcha':'auth_unavailable'};
    const result={url:product.url,title:product.title,content:product.content.slice(0,100000),
      status:lastStatus,authenticated:true,partial:product.content.length>100000};
    while(Buffer.byteLength(JSON.stringify(result),'utf8')>120000){
      result.content=result.content.slice(0,Math.floor(result.content.length*0.8));result.partial=true}
    return result;
  } finally {
    if(target){
      const response=await client.call('Target.closeTarget',{targetId:target});
      if(!response?.success) throw Error('close_failed');
      for(let i=0;i<6;i++){
        const targets=(await client.call('Target.getTargets')).targetInfos||[];
        if(!targets.some(x=>x.targetId===target)){closed=true;break}
        await new Promise(r=>setTimeout(r,100));
      }
      if(!closed) throw Error('close_unverified');
      await clearLease(target);
    }
  }
}

async function cleanup(lease,suppliedId,client,{leaseDir=targetDirectory(cdpEndpoint())}={}) {
  if(!validLease(lease) || suppliedId && !validTarget(suppliedId)) throw Error('invalid_lease');
  const file=path.join(leaseDir,lease+'.json');
  let recorded='';
  try {
    if (fs.lstatSync(file).isSymbolicLink()) throw Error('invalid_lease');
    const obj=JSON.parse(fs.readFileSync(file,'utf8'));
    if(obj.lease!==lease||!validTarget(obj.targetId)||suppliedId&&suppliedId!==obj.targetId)
      throw Error('lease_mismatch');recorded=obj.targetId;
  }catch(e){if(e.code!=='ENOENT')throw e}
  const targets=(await client.call('Target.getTargets')).targetInfos||[];
  const marked=targets.filter(x=>x.type==='page'&&x.url===marker(lease));
  if(marked.length>1)throw Error('ambiguous_marker');
  // Without a child lease, the marker is the only ownership proof for a live tab.
  // A supplied ID alone can refer to any preexisting page after navigation.
  if(!recorded && suppliedId && marked.length && marked[0].targetId!==suppliedId)
    throw Error('lease_mismatch');
  const id=recorded||suppliedId||marked[0]?.targetId;
  const live=targets.find(x=>x.targetId===id);
  if(live && (live.type!=='page' || !recorded && live.url!==marker(lease)))
    throw Error('lease_mismatch');
  const target=live;
  if(target){const result=await client.call('Target.closeTarget',{targetId:target.targetId});
    if(!result?.success)throw Error('close_failed');
    let gone=false;
    for(let i=0;i<6;i++){
      const current=(await client.call('Target.getTargets')).targetInfos||[];
      if(!current.some(x=>x.targetId===target.targetId)){gone=true;break}
      await new Promise(r=>setTimeout(r,100));
    }
    if(!gone)throw Error('close_unverified');
  }
  if(recorded)fs.unlinkSync(file);
  return {closed:true};
}

function saveLease(leaseDir,lease,target) {
  fs.mkdirSync(leaseDir,{recursive:true,mode:0o700});
  const file=path.join(leaseDir,lease+'.json');
  const fd=fs.openSync(file,'wx',0o600);
  try{fs.writeSync(fd,JSON.stringify({lease,targetId:target}));fs.fsyncSync(fd)}finally{fs.closeSync(fd)}
}
module.exports={run,cleanup,requestAllowed,cdpEndpoint};
if(!module.parent){
  (async()=>{let client;try{
    const input=JSON.parse(fs.readFileSync(0,'utf8'));
    if(!validLease(input.lease))throw Error('invalid_lease');
    const endpoint = cdpEndpoint();
    const leaseDir = targetDirectory(endpoint);
    client=await connect(endpoint);
    const result=input.action==='cleanup'
      ? await cleanup(input.lease,input.targetId||'',client,{leaseDir})
      : await run(input.url,{client,lease:input.lease,
          saveLease:target=>saveLease(leaseDir,input.lease,target),
          clearLease:()=>fs.unlinkSync(path.join(leaseDir,input.lease+'.json'))});
    process.stdout.write(JSON.stringify(result)+'\n');
  }catch(e){const code=['captcha','login_required','verification_required','auth_unavailable',
      'invalid_lease','url_refused'].includes(e.message)?e.message:'auth_unavailable';
    process.stdout.write(JSON.stringify({error:code,
      ...(code==='auth_unavailable'||code==='captcha'||code==='login_required'
        ?{human_action:code}:{})})+'\n');process.exitCode=1;
  }finally{if(client)await client.close()}})();
}
