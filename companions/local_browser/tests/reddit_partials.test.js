const { test } = require('node:test');
const assert = require('node:assert/strict');
const { traverseRedditPartials, scanRedditPartials, authenticatedRedditComments } = require('../browser_worker.js');
const URL = 'https://www.reddit.com/r/singularity/comments/1xhtwjm/gemini_4_carbon/';
const route = '/svc/shreddit/more-comments/r/singularity/t3_1xhtwjm';

// DOM fixtures model the browser's DOMParser output without reaching Reddit or storing credentials.
function card(id, {body = 'Readable text', author = 'reader', parent = 't3_1xhtwjm', media = false, renderedEmpty = false} = {}) {
  const el = {getAttribute: name => ({thingid: 't1_' + id, parentid: parent, author})[name] || null,
    querySelector: selector => media && selector.includes('img') ? {closest:()=>el} : null};
  el.querySelectorAll = () => body === null ? [] : [{textContent: body, innerText: body,
    closest: selector => selector === 'shreddit-comment[thingid]' ? el : null,
    matches: selector => renderedEmpty && selector === 'div.md[slot="comment"]',
    getClientRects: () => renderedEmpty ? [1] : [],
    children: renderedEmpty ? [{matches: selector => selector === 'div[dir]', children: []}] : []}];
  return el;
}
function doc(cards = [], partials = [], count = '525') {
  return {querySelectorAll: selector => selector.startsWith('shreddit-comment') ? cards :
      selector.startsWith('faceplate-partial') ? partials.map(([src, cursor, actionable]) => ({
        getAttribute: key => ({src, method: 'post'})[key],
        querySelector: key => key === 'button' ? (actionable ? {textContent: '3 more replies'} : null) :
          cursor == null ? null : {value: cursor}})) : [],
    querySelector: selector => selector.startsWith('shreddit-post') ?
      {getAttribute: () => count} : null};
}
function harness({initial, fragments = {}, requestHeaders = {}, status = 200, contentType = 'text/vnd.reddit.partial+html; charset=utf-8',
  onPost = () => {}, responseText = cursor => cursor, click = true, clickAfterScroll = false,
  domClickAfterScroll = false, scrollDocs = []} = {}) {
  let current = initial || doc(), scrolls = 0;
  const requests = [];
  const handlers = {};
  const page = {
    url: () => URL,
    locator: () => ({getByRole: () => ({count: async()=>0})}),
    on: (event, handler) => {handlers[event] = handler},
    off: (event, handler) => {if (handlers[event] === handler) delete handlers[event]},
    getByRole: () => ({count: async () => click || (clickAfterScroll && scrolls > 0) ? 1 : 0, first: () => ({click: async () => {
      handlers.request?.({method: () => 'POST', url: () => 'https://www.reddit.com' + route,
        headers: () => requestHeaders, postData: () => 'cursor=seed&csrf_token=fixture-token'});
    }})}),
    evaluate: async (fn, html) => {
      if (String(fn).includes('function clickRedditMore')) {
        if (!domClickAfterScroll || !scrolls) return false;
        handlers.request?.({method: () => 'POST', url: () => 'https://www.reddit.com' + route,
          headers: () => requestHeaders, postData: () => 'cursor=seed&csrf_token=fixture-token'});
        return true;
      }
      if (String(fn).includes('scrollTo')) {scrolls++; current = scrollDocs.shift() || current; return null;}
      return scanRedditPartials(html == null ? current : fragments[html]);
    },
    waitForTimeout: async () => {},
    context: () => ({request: {post: async (url, options) => {
      requests.push({url, options}); onPost(url, options);
      const cursor = options.form.cursor;
      return {status: () => typeof status === 'function' ? status(cursor) : status,
        headers: () => ({'content-type': contentType}), text: async () => responseText(cursor)};
    }}}),
  };
  return {page, requests};
}

test('signed-in thread with counter one but zero browser cards/controls certifies zero accessible comments', async () => {
  const h=harness({click:false,initial:doc([],[],'1')});
  const json=[{data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'No visible replies',selftext:'',num_comments:1}}]}},
    {data:{children:[]}}];
  h.page.context=()=>({request:{get:async()=>({status:()=>200,
    headers:()=>({'content-type':'application/json'}),json:async()=>json})}});
  const row=await authenticatedRedditComments(h.page,URL);
  assert.equal(row.coverage,'full');
  assert.equal(row.reddit_reply_count,0);
  assert.equal(row.reddit_ui_comment_nodes,0);
  assert.equal(row.reddit_comment_count,1);
  assert.equal(row.authenticated,true);
});

test('signed-in zero-comment JSON and empty UI certify a real zero without a literal zero heading', async () => {
  const h=harness({click:false,initial:doc([],[],'0')});
  const json=[{data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Zero thread',selftext:'',num_comments:0}}]}},
    {data:{children:[]}}];
  h.page.context=()=>({request:{get:async()=>({status:()=>200,
    headers:()=>({'content-type':'application/json'}),json:async()=>json})}});
  const row=await authenticatedRedditComments(h.page,URL);
  assert.equal(row.coverage,'full');
  assert.equal(row.reddit_reply_count,0);
  assert.equal(row.reddit_ui_comment_nodes,0);
  assert.equal(row.authenticated,true);
});

test('explicit whitespace in JSON corroborates an empty rendered reply without fabricating a body', async () => {
  const h = harness({click:false,initial:doc([card('text'),card('empty',{body:'',renderedEmpty:true})])});
  const json=[{data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:5}}]}},
    {data:{children:[{kind:'t1',data:{id:'text',parent_id:'t3_1xhtwjm',author:'reader',body:'Readable text'}},
      {kind:'t1',data:{id:'empty',parent_id:'t3_1xhtwjm',author:'reader',body:'\n\n'}}]}}];
  h.page.context=()=>({request:{get:async()=>({status:()=>200,headers:()=>({'content-type':'application/json'}),json:async()=>json})}});
  const row=await authenticatedRedditComments(h.page,URL);
  assert.equal(row.coverage,'full');
  assert.equal(row.reddit_reply_count,1);
  assert.equal(row.reddit_ui_missing_bodies,0);
  assert.equal(row.reddit_comments.find(x=>x.id==='empty').body,'\n\n');
  assert.equal(h.requests.length,0);
  delete json[1].data.children[1].data.body;
  const unresolved=await authenticatedRedditComments(h.page,URL);
  assert.equal(unresolved.coverage,'partial');
  assert.equal(unresolved.reddit_ui_missing_bodies,1);
  assert.equal(unresolved.reddit_partial_failures.csrf,0,'no visible loader needs credentials');
});

test('chains nested and scroll-exposed top-level cursors; dedupes IDs without treating displayed 525 as target', async () => {
  const h = harness({initial: doc([card('a')], [[route, 'first']]),
    scrollDocs: [doc([card('a')], [[route, 'first']]), doc([card('a')], [[route + '?top-level=1', 'top']])],
    fragments: {first: doc([card('b', {body:'Branch answer'})], [[route, 'next']]),
      next: doc([card('c', {body:'Last answer'})]), top: doc([card('d', {body:'Top-level answer'})])}});
  const result = await traverseRedditPartials(h.page, URL);
  assert.equal(result.complete, true);
  assert.deepEqual(new Set(result.ids), new Set(['a','b','c','d']));
  assert.equal(result.comments.find(x => x.id === 'd').body, 'Top-level answer');
  assert.equal(result.requests, 3);
  assert.equal(h.requests.length, 3);
  assert.ok(h.requests.some(x => x.url.endsWith('?top-level=1')));
  assert.ok(h.requests.every(x => x.options.form.csrf_token === 'fixture-token' && x.options.maxRedirects === 0));
});

test('late-rendered reply loader acquires CSRF after scrolling and traverses authenticated cursor', async () => {
  const h = harness({click:false, clickAfterScroll:true,
    initial:doc([card('a')], []),
    scrollDocs:[doc([card('a')], [[route,'late',true]])],
    fragments:{late:doc([card('b',{body:'Recovered late reply'})])}});
  const result = await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,true);
  assert.deepEqual(new Set(result.ids),new Set(['a','b']));
  assert.equal(result.requests,1);
  assert.equal(h.requests[0].options.form.csrf_token,'fixture-token');
});

test('slotted reply button invisible to accessibility role still acquires CSRF from DOM click', async () => {
  const h = harness({click:false,domClickAfterScroll:true,
    initial:doc([card('a')], [[route,'late',true]]),
    fragments:{late:doc([card('b',{body:'Recovered slotted reply'})])}});
  const result = await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,true);
  assert.deepEqual(new Set(result.ids),new Set(['a','b']));
  assert.equal(h.requests.length,1);
});

test('thread navigation during cursor traversal stops further authenticated POSTs and refuses certification', async () => {
  let away=false;
  const h=harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('b')],[[route,'next']]),next:doc([card('c')])},
    onPost:()=>{away=true}});
  h.page.url=()=>away ? 'https://www.reddit.com/r/other/comments/wrong/' : URL;
  const result=await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,false);
  assert.equal(h.requests.length,1);
});

test('status, type, missing CSRF and off-thread cursor fail closed without a full certificate', async () => {
  for (const variant of [
    {status:403}, {contentType:'text/html'},
    {initial:doc([card('a')], [['https://evil.test' + route,'bad']])},
    {initial:doc([card('a')], [[route.replace('1xhtwjm','other'), 'bad']])},
    {requestHeaders:{'x-reddit-client-version':'fixture-version'}, click:false},
  ]) {
    const h = harness({initial:doc([card('a')], [[route,'first']]), fragments:{first:doc([card('b')])}, ...variant});
    const result = await traverseRedditPartials(h.page, URL);
    assert.equal(result.complete, false, JSON.stringify(variant));
    assert.ok(result.remaining > 0 || result.error);
    assert.ok(result.failureKinds && Object.values(result.failureKinds).some(Boolean));
  }
});

test('explicit tombstones and media are accounted without fabricated readable bodies; unknown blanks are not', async () => {
  const h = harness({initial:doc([card('a')], [[route,'first']]),
    fragments:{first:doc([card('z9',{author:'[deleted]',body:'[deleted]'}),
      card('media',{body:null,media:true}), card('unknown',{body:null})])}});
  const result = await traverseRedditPartials(h.page, URL);
  assert.equal(result.complete,false);
  assert.equal(result.comments.find(x=>x.id==='z9').state,'deleted');
  assert.equal(result.comments.find(x=>x.id==='media').state,'media');
  assert.equal(result.comments.find(x=>x.id==='media').body,'');
  assert.equal(result.missingBodies,1);
});

test('nested child media cannot launder a blank parent card into a media exemption', async () => {
  const parent=card('parent',{body:null});
  const child=card('child',{body:null,media:true});
  parent.querySelector=selector=>selector.includes('img') ? {closest:()=>child} : null;
  const h=harness({initial:doc([parent],[[route,'first']]),fragments:{first:doc([child])}});
  const result=await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,false);
  assert.equal(result.comments.find(x=>x.id==='parent').state,'active');
  assert.equal(result.comments.find(x=>x.id==='child').state,'media');
});

test('JSON/partial merge certifies exact UI IDs without equating 525 counter to readable cards', async () => {
  const h = harness({initial:doc([card('a',{body:'JSON body'})],[[route,'first']]),
    fragments:{first:doc([card('b',{body:'Partial-only reply'})])}});
  const original = h.page.context;
  const json = [{data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture thread',num_comments:525}}]}},
    {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'JSON body'}}]}}];
  h.page.context = () => ({request:{...original().request,
    get: async (url) => ({status:()=>url.includes('/api/morechildren') ? 403 : 200,
      headers:()=>({'content-type':url.includes('/api/morechildren') ? 'text/html' : 'application/json'}),
      json:async()=>json})}});
  h.page.evaluate = ((fn) => {const old = h.page.evaluate; return async (f,arg) =>
    String(f).includes('const visible = el') ? {replies:[],domIds:[],pendingLoaders:0} : old(f,arg)} )();
  const result = await authenticatedRedditComments(h.page, URL);
  assert.equal(result.coverage,'full');
  assert.equal(result.reddit_ui_certified,true);
  assert.equal(result.reddit_ui_comment_nodes,2);
  assert.equal(result.reddit_ui_card_count,2);
  assert.equal(result.reddit_ui_placeholder_cards,0);
  assert.equal(result.reddit_comment_count,525);
  assert.equal(result.reddit_comments.find(x=>x.id==='b').body,'Partial-only reply');
});

test('a blank UI card can be certified only when same-ID authenticated JSON has its body', async () => {
  const h=harness({initial:doc([card('a',{body:null})],[[route,'first']]),
    fragments:{first:doc([card('b')])}});
  const row=await traverseRedditPartials(h.page,URL,{knownBodies:new Map([['a','Signed-in JSON text']])});
  assert.equal(row.complete,true);
  assert.equal(row.missingBodies,0);
});

test('cursorless inert partial accompanying a traversable cursor is not a pending POST', async () => {
  const h=harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('b')],[[route,null]])}});
  const row=await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,true);
  assert.equal(row.remaining,0);
});

test('cursorless actionable reply loader cannot be certified as an exhausted branch', async () => {
  const h=harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('b')],[[route,null,true]])}});
  const row=await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,false);
  assert.ok(row.remaining>0);
});

test('transient loader without cursor does not abort if later scroll exposes a valid cursor', async () => {
  const h=harness({initial:doc([card('a')],[[route,null]]),
    scrollDocs:[doc([card('a')],[[route,'first']])],
    fragments:{first:doc([card('b')])}});
  const row=await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,true);
  assert.equal(row.ids.length,2);
});

test('actionable loader acquiring a cursor on later scroll is no longer unresolved', async () => {
  const h=harness({initial:doc([card('a')],[[route,null,true]]),
    scrollDocs:[doc([card('a')],[[route,'first']])],
    fragments:{first:doc([card('b')])}});
  const row=await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,true);
  assert.equal(row.remaining,0);
});

test('large legitimate partial HTML fragments remain traversable within an explicit total bound', async () => {
  const large='x'.repeat(2100000);
  const h=harness({initial:doc([card('a')],[[route,'first']]), responseText:()=>large,
    fragments:{[large]:doc([card('b',{body:'Large fragment reply'})])}});
  const result=await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,true);
  assert.equal(result.ids.length,2);
});

test('bounded HTML transfer yields a resumable queue rather than permanent partial coverage', async () => {
  const large='x'.repeat(1200000);
  const h=harness({initial:doc([card('a')],[[route,'first']]),
    responseText:()=>large,
    fragments:{[large]:doc([card('b')],[[route,'next']])}});
  const first=await traverseRedditPartials(h.page,URL,{maxTotalHtml:1000000});
  assert.equal(first.complete,false);
  assert.ok(first.continuation);
  const second=await traverseRedditPartials(h.page,URL,{maxTotalHtml:1000000,resume:first.continuation});
  assert.equal(second.complete,true);
  assert.equal(second.requests,1);
});

test('page cards without parentid remain legitimate same-thread IDs rather than aborting traversal', async () => {
  const h=harness({initial:doc([card('a',{parent:''})],[[route,'first']]),
    fragments:{first:doc([card('b',{parent:''})])}});
  const result=await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,true);
  assert.deepEqual(new Set(result.ids),new Set(['a','b']));
});

test('literal t1_deleted is a placeholder card, never a genuine ID or a readable body', async () => {
  const h = harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('deleted',{author:'',body:null}),card('b',{body:'Real body'})])}});
  const result = await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,true);
  assert.deepEqual(new Set(result.ids),new Set(['a','b']));
  assert.equal(result.placeholderCards,1);
  assert.equal(result.cardCount,3);
});

test('two deleted placeholder cards in one partial are counted separately, never as one comment ID', async () => {
  const h=harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('deleted',{body:null}),card('deleted',{body:null}),card('b')])}});
  const result=await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,true);
  assert.deepEqual(new Set(result.ids),new Set(['a','b']));
  assert.equal(result.placeholderCards,2);
  assert.equal(result.cardCount,4);
});

test('deleted placeholders in separate cursor fragments count as separate physical cards', async () => {
  const h=harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('deleted',{body:null})],[[route,'next']]),
      next:doc([card('deleted',{body:null}),card('b')])}});
  const result=await traverseRedditPartials(h.page,URL);
  assert.equal(result.complete,true);
  assert.deepEqual(new Set(result.ids),new Set(['a','b']));
  assert.equal(result.placeholderCards,2);
  assert.equal(result.cardCount,4);
});

test('page/fragment placeholder overlap preserves ID-backed coverage but leaves card count unknown', async () => {
  const page=doc([card('a'),card('deleted',{body:null})],[[route,'first']]);
  const repeated=harness({initial:page,scrollDocs:[page,page],fragments:{first:doc([card('b')])}});
  const first=await traverseRedditPartials(repeated.page,URL);
  assert.equal(first.complete,true);
  assert.equal(first.placeholderCards,1);
  assert.equal(first.cardCount,3);
  const ambiguous=harness({initial:page,fragments:{first:doc([card('deleted',{body:null}),card('b')])}});
  const second=await traverseRedditPartials(ambiguous.page,URL);
  assert.equal(second.complete,true);
  assert.equal(second.failureKinds.placeholderOverlap,1);
  assert.deepEqual(new Set(second.ids),new Set(['a','b']));
  assert.equal(second.cardCount,null);
  assert.equal(second.placeholderCards,null);
  assert.equal(second.cardCensusCertified,false);
});

test('authenticated JSON merge certifies bodies but not physical card count with overlapping placeholders', async () => {
  const h=harness({initial:doc([card('a'),card('deleted',{body:null})],[[route,'first']]),
    fragments:{first:doc([card('deleted',{body:null}),card('b',{body:'Visible recovered reply'})])}});
  const original=h.page.context;
  h.page.context=()=>({request:{...original().request,get:async()=>({status:()=>200,
    headers:()=>({'content-type':'application/json'}),json:async()=>[
      {data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:9}}]}},
      {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'Readable text'}}]}}]})}});
  const row=await authenticatedRedditComments(h.page,URL);
  assert.equal(row.coverage,'full');
  assert.equal(row.reddit_ui_certified,true);
  assert.equal(row.reddit_ui_card_census_certified,false);
  assert.equal(row.reddit_ui_card_count,null);
  assert.equal(row.reddit_ui_placeholder_cards,null);
  assert.equal(row.reddit_comment_count,9);
  assert.deepEqual(new Set(row.reddit_comments.map(x=>x.id)),new Set(['a','b']));
});

test('denied partial endpoint retains JSON and DOM bodies but never certifies a full thread', async () => {
  const h = harness({initial:doc([card('a',{body:'JSON body'})],[[route,'first']]), status:403});
  const json = [{data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:525}}]}},
    {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'JSON body'}}]}}];
  const old = h.page.context;
  h.page.context = () => ({request:{...old().request,
    get:async()=>({status:()=>200,headers:()=>({'content-type':'application/json'}),json:async()=>json})}});
  const row = await authenticatedRedditComments(h.page, URL);
  assert.equal(row.coverage, 'partial');
  assert.equal(row.reddit_ui_certified, false);
  assert.equal(row.reddit_reply_count,1);
  assert.equal(row.reddit_partial_requests,1);
  assert.ok(row.remaining_more_replies>0);
  assert.equal(row.reddit_partial_failures.statusOrType,1);
  assert.equal(row.reddit_partial_missing_cursors,0);
});

test('a chain beyond the old 160-request budget reaches its final body', async () => {
  const fragments = {};
  for (let i = 0; i < 161; i++) {
    fragments['cursor' + i] = doc([card('id' + i, {body: 'Body ' + i})],
      i < 160 ? [[route, 'cursor' + (i + 1)]] : []);
  }
  const h = harness({initial: doc([card('seed')], [[route, 'cursor0']]), fragments});
  const row = await traverseRedditPartials(h.page, URL);
  assert.equal(row.complete, true);
  assert.equal(row.requests, 161);
  assert.equal(row.ids.length, 162);
  assert.equal(row.comments.find(x => x.id === 'id160').body, 'Body 160');
});

test('bounded cursor traversal resumes from memory and reaches an unseen suffix', async () => {
  const h = harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('b')],[[route,'next']]),next:doc([card('c',{body:'Final suffix'})])}});
  const first = await traverseRedditPartials(h.page,URL,{maxRequests:1});
  assert.equal(first.complete,false);
  assert.ok(first.continuation);
  const second = await traverseRedditPartials(h.page,URL,{maxRequests:1,resume:first.continuation});
  assert.equal(second.complete,true);
  assert.equal(second.comments.find(x=>x.id==='c').body,'Final suffix');
  assert.deepEqual(h.requests.map(x=>x.options.form.cursor),['first','next']);
});

test('authenticated JSON worker exposes resumable cursor state without certifying intermediate coverage', async () => {
  const h=harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('b')],[[route,'next']]),next:doc([card('c',{body:'Final suffix'})])}});
  const old=h.page.context;
  h.page.context=()=>({request:{...old().request,get:async()=>({status:()=>200,
    headers:()=>({'content-type':'application/json'}),json:async()=>[
      {data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:3}}]}},
      {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'Readable text'}}]}}]})}});
  const first=await authenticatedRedditComments(h.page,URL,{maxRequests:1});
  assert.equal(first.coverage,'partial');
  assert.ok(first.reddit_continuation);
  const second=await authenticatedRedditComments(h.page,URL,{maxRequests:1,resume:first.reddit_continuation});
  assert.equal(second.coverage,'full');
  assert.match(second.content,/Final suffix/);
  assert.equal(second.reddit_continuation,undefined);
});

test('long authenticated comment body can be paged past the former million-character worker cap', async () => {
  const long='x'.repeat(1000100)+'FINAL_SUFFIX';
  const h=harness({initial:doc([card('a',{body:'Visible'})],[[route,'first']]),
    fragments:{first:doc([card('b',{body:'Second body'})])}});
  const old=h.page.context;
  h.page.context=()=>({request:{...old().request,get:async()=>({status:()=>200,
    headers:()=>({'content-type':'application/json'}),json:async()=>[
      {data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:2}}]}},
      {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:long}}]}}]})}});
  const first=await authenticatedRedditComments(h.page,URL);
  assert.equal(first.coverage,'full');
  assert.ok(first.content_total_chars>1000000);
  const later=await authenticatedRedditComments(h.page,URL,{contentOffset:1000000});
  assert.equal(later.coverage,'full');
  assert.equal(later.content_offset,1000000);
  assert.match(later.content,/FINAL_SUFFIX/);
});

test('Reddit text offsets count Unicode codepoints rather than UTF-16 units', async () => {
  const h=harness({initial:doc([card('a',{body:'Visible'})],[[route,'first']]),
    fragments:{first:doc([card('b',{body:'Another reply'})])}});
  const old=h.page.context;
  h.page.context=()=>({request:{...old().request,get:async()=>({status:()=>200,
    headers:()=>({'content-type':'application/json'}),json:async()=>[
      {data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:2}}]}},
      {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'😀AfterEmoji'}}]}}]})}});
  const first=await authenticatedRedditComments(h.page,URL);
  const offset=Array.from(first.content).indexOf('😀')+1;
  assert.equal(first.content_total_chars,Array.from(first.content).length);
  const later=await authenticatedRedditComments(h.page,URL,{contentOffset:offset});
  assert.ok(later.content.startsWith('AfterEmoji'));
});

test('fully exposed signed-in thread with no expansion controls needs no CSRF request', async () => {
  const h=harness({click:false,initial:doc([card('a',{body:'Already visible'})])});
  const row=await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,true);
  assert.deepEqual(row.ids,['a']);
  assert.equal(row.requests,0);
  assert.equal(row.remaining,0);
});

test('no UI click/CSRF with a pending cursor means partial; request cap and truncated cursor also prevent certification', async () => {
  const h = harness({initial:doc([card('a')],[[route,'first']]), fragments:{first:doc([card('b')],[[route,'next']])}});
  const capped = await traverseRedditPartials(h.page, URL, {maxRequests:1});
  assert.equal(capped.complete,false);
  assert.equal(capped.requests,1);
  const noClick = harness({click:false,initial:doc([card('a')],[[route,'first']])});
  assert.equal((await traverseRedditPartials(noClick.page, URL)).complete,false);
});

test('a denied or rate-limited cursor stops the request queue with its safe HTTP status', async () => {
  for (const status of [401, 403, 429]) {
    const h = harness({initial:doc([card('a')],[[route,'first'],[route,'second']]),status});
    const row = await traverseRedditPartials(h.page,URL);
    assert.equal(row.complete,false);
    assert.equal(h.requests.length,1);
    assert.equal(row.failureKinds.denialStatus,status);
    assert.ok(row.remaining > 0);
  }
});

test('unexpected cursor status or content type stops further same-thread requests', async () => {
  for (const variant of [{status:503}, {contentType:'text/html'}]) {
    const h = harness({initial:doc([card('a')],[[route,'first'],[route,'second']]),...variant});
    const row = await traverseRedditPartials(h.page,URL);
    assert.equal(row.complete,false);
    assert.equal(h.requests.length,1);
    assert.equal(row.failureKinds.responseStatus, variant.status || 200);
    assert.equal(row.failureKinds.contentTypeMismatch,Boolean(variant.contentType));
  }
});

// Durable cross-run resume (owner's archive checkpoint). A denied or budget-stopped
// traversal hands its untraversed queue back to the caller; it never certifies here.
test('a transport break preserves the interrupted cursor and verified siblings without resending', async () => {
  const h = harness({initial:doc([card('base')],[[route,'first'],[route,'interrupted'],[route,'last']]),
    fragments:{first:doc([card('fresh')]),last:doc([card('last')])},
    onPost:(_url,{form})=>{if(form.cursor==='interrupted')throw Error('fixture transport disconnected');}});
  const row=await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,false);
  assert.equal(row.interrupted,true);
  assert.deepEqual(row.ids,['base','fresh']);
  assert.deepEqual(h.requests.map(r=>r.options.form.cursor),['first','interrupted']);
  assert.deepEqual(row.continuation.queue.map(x=>x.cursor),['interrupted','last']);
  assert.equal(row.continuation.visited.some(k=>k.endsWith('|interrupted')),false);
});

test('a denied cursor hands back the untraversed queue for the next run without certifying', async () => {
  const h = harness({initial:doc([card('a')],[[route,'first'],[route,'second']]),status:403});
  const row = await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,false);
  assert.equal(row.error,true);
  assert.equal(h.requests.length,1);
  assert.equal(row.failureKinds.denialStatus,403);
  assert.equal(row.continuation.route,route);
  assert.equal(row.continuation.queue.map(p=>p.cursor).join(','),'second');
  assert.deepEqual(row.continuation.visited,['https://www.reddit.com'+route+'|first']);
  assert.equal(row.continuation.comments[0].id,'a');
});

test('a navigation away from the thread invalidates the remaining queue', async () => {
  const h = harness({initial:doc([card('a')],[[route,'first'],[route,'second']])});
  let navigated=false;
  h.page.url = () => (navigated ? 'https://www.reddit.com/r/other/' : URL);
  const context = h.page.context();
  const post = context.request.post;
  context.request.post = async (url, options) => {navigated=true; return post(url, options);};
  h.page.context = () => context;
  const row = await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,false);
  assert.equal(row.offThread,true);
  assert.equal(row.continuation,undefined);
});

test('a resumed traversal after a denial continues from the saved queue and reaches the suffix', async () => {
  const denied = harness({initial:doc([card('a')],[[route,'first'],[route,'second']]),status:403});
  const first = await traverseRedditPartials(denied.page,URL);
  const resumed = harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{second:doc([card('b',{body:'Unseen suffix'})])}});
  const second = await traverseRedditPartials(resumed.page,URL,{resume:first.continuation});
  assert.deepEqual(resumed.requests.map(r=>r.options.form.cursor),['second']);
  assert.equal(second.complete,true);
  assert.equal(second.error,false);
  assert.equal(second.continuation,undefined);
  assert.deepEqual(second.ids.sort(),['a','b']);
});

test('stub replies are expanded only through the page\'s own cursor protocol, never the blocked legacy endpoint', async () => {
  const json = [{data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:3}}]}},
    {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'JSON body'}},
      {kind:'more',data:{children:['m1','m2'],count:2,parent_id:'t3_1xhtwjm'}}]}}];
  const h = harness({initial:doc([card('a',{body:'JSON body'})],[[route,'first']]),
    fragments:{first:doc([card('m1',{body:'Hidden reply one'}),card('m2',{body:'Hidden reply two'})])}});
  const legacy=[];
  const original = h.page.context;
  h.page.context = () => ({request:{...original().request,
    get: async (url) => { if (url.includes('/api/morechildren')) {legacy.push(url); return {status:()=>403,headers:()=>({'content-type':'text/html'})};}
      return {status:()=>200,headers:()=>({'content-type':'application/json'}),json:async()=>json}; }}});
  const row = await authenticatedRedditComments(h.page, URL);
  assert.deepEqual(legacy,[]);
  assert.equal(row.coverage,'full');
  assert.equal(row.reddit_json_unresolved,0);
  assert.equal(row.reddit_partial_failures,undefined);
  assert.deepEqual(h.requests.map(r=>r.options.form.cursor),['first']);
  assert.equal(row.expanded_replies_controls,1);
  assert.deepEqual(row.reddit_comments.map(c=>c.id).sort(),['a','m1','m2']);
  assert.equal(row.reddit_reply_count,3);
});

test('stub replies the page protocol does not deliver stay unresolved without a refusal or a checkpoint', async () => {
  const json = [{data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:150}}]}},
    {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'JSON body'}},
      {kind:'more',data:{children:['m1','m2'],count:150,parent_id:'t3_1xhtwjm'}}]}}];
  const h = harness({initial:doc([card('a',{body:'JSON body'})])});
  const legacy=[];
  const original = h.page.context;
  h.page.context = () => ({request:{...original().request,
    get: async (url) => { if (url.includes('/api/morechildren')) {legacy.push(url); return {status:()=>403,headers:()=>({'content-type':'text/html'})};}
      return {status:()=>200,headers:()=>({'content-type':'application/json'}),json:async()=>json}; }}});
  const row = await authenticatedRedditComments(h.page, URL);
  assert.deepEqual(legacy,[]);
  assert.equal(row.coverage,'partial');
  assert.equal(row.reddit_partial_failures.undeliveredStubs,2);
  assert.equal(row.reddit_partial_failures.denialStatus,undefined);
  assert.equal(row.reddit_json_unresolved,150);
  assert.equal(row.reddit_continuation,undefined);
  assert.deepEqual(h.requests,[]);
  assert.deepEqual(row.reddit_comments.map(c=>c.id),['a']);
});

test('a resumed read counts ledger IDs the page need not deliver again', async () => {
  const json = [{data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:2}}]}},
    {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'JSON body'}},
      {kind:'more',data:{children:['m1'],count:1,parent_id:'t3_1xhtwjm'}}]}}];
  const h = harness({initial:doc([card('a',{body:'JSON body'})])});
  const original = h.page.context;
  h.page.context = () => ({request:{...original().request,
    get: async () => ({status:()=>200,headers:()=>({'content-type':'application/json'}),json:async()=>json})}});
  const fresh = await authenticatedRedditComments(h.page, URL);
  assert.equal(fresh.coverage,'partial');
  assert.equal(fresh.reddit_partial_failures.undeliveredStubs,1);
  const resumed = await authenticatedRedditComments(h.page, URL,
    {resume:{route, queue:[], visited:[], comments:[], missingCursors:[], knownIds:['m1']}});
  assert.equal(resumed.coverage,'full');
  assert.equal(resumed.reddit_resumed,true);
  assert.equal(resumed.reddit_json_unresolved,0);
});

test('durable ledger IDs survive the in-process worker continuation', async () => {
  const h=harness({initial:doc([card('a')],[[route,'first']]),
    fragments:{first:doc([card('b')],[[route,'next']]),next:doc([card('c')])}});
  const original=h.page.context;
  h.page.context=()=>({request:{...original().request,get:async()=>({status:()=>200,
    headers:()=>({'content-type':'application/json'}),json:async()=>[
      {data:{children:[{kind:'t3',data:{id:'1xhtwjm',title:'Fixture',num_comments:4}}]}},
      {data:{children:[{kind:'t1',data:{id:'a',parent_id:'t3_1xhtwjm',author:'reader',body:'Readable text'}},
        {kind:'more',data:{children:['m1'],count:1,parent_id:'t3_1xhtwjm'}}]}}]})}});
  const first=await authenticatedRedditComments(h.page,URL,{maxRequests:1,
    resume:{route,queue:[{src:route,cursor:'first'}],visited:[],comments:[],missingCursors:[],knownIds:['m1']}});
  assert.equal(first.coverage,'partial');
  assert.deepEqual(first.reddit_continuation.knownIds,['m1']);
  const second=await authenticatedRedditComments(h.page,URL,{maxRequests:1,resume:first.reddit_continuation});
  assert.equal(second.coverage,'full');
  assert.equal(second.reddit_json_unresolved,0);
  assert.deepEqual(h.requests.map(x=>x.options.form.cursor),['first','next']);
});

test('cursor POSTs are paced and a rate limit on the page protocol stops with a resumable queue', async () => {
  const h = harness({initial:doc([card('a')],[[route,'first'],[route,'second'],[route,'third']]),
    fragments:{first:doc([card('a')]),second:doc([card('a')]),third:doc([card('a')])}});
  const waits=[];
  const originalWait = h.page.waitForTimeout;
  h.page.waitForTimeout = async ms => {waits.push(ms); await originalWait(ms);};
  const row = await traverseRedditPartials(h.page,URL);
  assert.equal(row.complete,true);
  assert.equal(h.requests.length,3);
  assert.ok(waits.filter(ms=>ms===300).length>=2);
  assert.ok(waits.every(ms=>ms>=300));
  const limited = harness({initial:doc([card('a')],[[route,'first'],[route,'second']]),status:cursor=>cursor==='first'?429:200,
    fragments:{second:doc([card('a')])}});
  const stopped = await traverseRedditPartials(limited.page,URL);
  assert.equal(limited.requests.length,1);
  assert.equal(stopped.failureKinds.denialStatus,429);
  assert.equal(stopped.continuation.queue.map(p=>p.cursor).join(','),'second');
});
