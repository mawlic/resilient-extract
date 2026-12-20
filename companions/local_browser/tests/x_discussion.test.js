const {test} = require('node:test');
const assert = require('node:assert/strict');
const {collectXDiscussion, extract, scanXDiscussionFrame} = require('../browser_worker.js');
const URL1 = 'https://x.com/TheDeFinvestor/status/2116510912991637934';
const root = {id:'2116510912991637934', author:'TheDeFinvestor', body:'The DEX to CEX volume ratio is at ATH.'};
const reply = {id:'2116642614585782598', author:'rektdiomedes', body:'Wholesome 🤝'};
const late = {id:'2116514204241006761', author:'sametulutea', body:'Late readable reply'};
// Logged-out thread: the login gate bounds what the page can show.
const frame = (cards, extra={}) => ({cards, hidden_ids:[], invalid_cards:0, unrelated_cards:0, media_only_cards:0,
  signed_in:false, trailer:false, pending:0, actionable:0, gated:true, gate_url:'/i/jf/onboarding/web?mode=login',
  displayed_replies:36, at_bottom:true, ...extra});
// Signed-in thread: no gate; completeness is the worker's own bottom-stable census.
const signed = (cards, extra={}) => ({cards, hidden_ids:[], invalid_cards:0, unrelated_cards:0, media_only_cards:0,
  signed_in:true, trailer:false, pending:0, actionable:0, gated:false, gate_url:null,
  displayed_replies:36, at_bottom:true, ...extra});
// One fake tab: scans return the next frame, scrolls do nothing, loader presses return the scripted result.
const page = (frames, {url=URL1, clicks=[]} = {}) => {
  let index=0; const pressed=[];
  return {url:()=>url, waitForTimeout:async()=>{}, pressed,
    evaluate:async (fn, arg) => {
      if (fn.name==='clickXLoader') { const kind=clicks.length ? clicks.shift() : null; pressed.push({kind, arg}); return kind; }
      if (fn.name!=='scanXDiscussionFrame') return undefined;  // scrolling
      return frames[Math.min(index++,frames.length-1)];
    }};
};
const settled = () => [signed([root,reply]),signed([root,reply]),signed([root,reply])];

const vm = require('node:vm');

// A tiny DOM stand-in for the signed-in cell layout. Each cell may hold an article; an article owns
// its status links, tweet texts, media and visibility. Nested quoted articles belong to their own cell.
function el(tag, props={}) {
  const node = {tagName:tag.toUpperCase(), textContent:'', rects:1, attrs:{}, parts:{}, ...props};
  node.getAttribute = name => node.attrs[name] ?? null;
  node.getClientRects = () => node.rects ? [1] : [];
  node.closest = sel => node.closestMap?.[sel] ?? null;
  node.querySelectorAll = sel => node.parts[sel] || [];
  node.querySelector = sel => node.parts[sel]?.[0] ?? null;
  return node;
}
const link = (article, href) => el('a', {attrs:{href}, closestMap:{article}});
const tweet = (article, text, alts=[]) => { const n = el('span', {textContent:text, closestMap:{article}});
  n.parts['img[alt]'] = alts.map(alt => el('img', {attrs:{alt}, closestMap:{article}})); return n; };
const article = (id, author, text, {rects=1, quoted=null, media=false, alts=[]}={}) => {
  const a = el('article', {rects, closestMap:{cell:'CELL'}});
  a.parts['a[href]'] = [link(a, `/${author}/status/${id}`)];
  a.parts['[data-testid="tweetText"]'] = (text || alts.length) ? [tweet(a, text, alts)] : [];
  a.parts['[data-testid="tweetPhoto"], [data-testid="videoPlayer"], [data-testid="card.wrapper"], [data-testid="poll"], [data-testid="quoteTweet"]'] = media ? [el('div', {closestMap:{article:a}})] : [];
  a.ownId = id;
  a.quoted = quoted; // a nested article whose links and text must never be read as the outer post's
  return a;
};
const cell = (node, text='') => {
  const c = el('div', {textContent:text, closestMap:{'[data-testid="cellInnerDiv"]':'CELL'}});
  c.parts['article'] = node ? [node] : [];
  if (node) node.closestMap['[data-testid="cellInnerDiv"]'] = c;
  if (node?.quoted) { node.quoted.closestMap = {article:'OTHER'}; c.parts['article'].push(node.quoted); }
  return c;
};
function dom(cells, {signedIn=true, buttons=[], counter='36 replies, 16 reposts', gate=null, text=''}={}) {
  const main = el('main', {textContent:cells.map(c=>c.textContent).join(' ') + ' ' + text});
  main.parts['[data-testid="cellInnerDiv"]'] = cells;
  main.parts['ul'] = [];
  main.parts['a[href^="/i/jf/onboarding/web?"]'] = gate ? [gate] : [];
  main.parts['button, [role="button"]'] = buttons;
  main.parts['[role="group"][aria-label*="repl" i]'] = counter ? [el('div', {attrs:{'aria-label':counter}})] : [];
  const document = {body:{scrollHeight:1000}, querySelector: sel => sel==='main' ? main :
    sel.includes('AppTabBar_Profile_Link') ? (signedIn ? el('a') : null) :
    sel.includes('loginButton') ? (signedIn ? null : el('a')) : null};
  return {document, window:{scrollY:100, innerHeight:900}};
}
const run = (context, id=root.id, rootSeen=false) => vm.runInNewContext(`(${scanXDiscussionFrame.toString()})(${JSON.stringify({expectedId:id, rootSeen})})`, context);

test('signed-in cells: own status link and tweet text are read, nested quoted article is ignored',()=>{
  const quoted = article('999','quote','UNRELATED QUOTE');
  const out = run(dom([cell(article(root.id,root.author,root.body,{quoted})), cell(null,''), cell(article(reply.id,reply.author,reply.body))]));
  assert.equal(out.signed_in,true);
  assert.deepEqual(Array.from(out.cards, c=>c.id),[root.id,reply.id]);
  assert.equal(out.cards[0].body,root.body);
  assert.equal(out.displayed_replies,36);
  assert.equal(out.gated,false);
  assert.equal(out.unrelated_cards,0);
});

test('signed-in cells: media-only reply keeps its ID with an explicit marker; hidden card is flagged',()=>{
  const out = run(dom([cell(article(root.id,root.author,root.body)), cell(article(reply.id,reply.author,'',{media:true})),
    cell(article(late.id,late.author,late.body,{rects:0}))]));
  assert.deepEqual(Array.from(out.cards, c=>c.id),[root.id,reply.id]);
  assert.equal(out.cards[1].body,'[media-only post: no text]');
  assert.equal(out.media_only_cards,1);
  assert.deepEqual(Array.from(out.hidden_ids),[late.id]);
});

test('signed-in cells: an emoji reply rendered as an image keeps the emoji as its text',()=>{
  const out = run(dom([cell(article(root.id,root.author,root.body)), cell(article(reply.id,reply.author,'',{alts:['👀','🔥']}))]));
  assert.deepEqual(Array.from(out.cards, c=>c.id),[root.id,reply.id]);
  assert.equal(out.cards[1].body,'👀🔥');
  assert.equal(out.invalid_cards,0);
});

test('signed-in cells: once the root is known, a frame without it keeps replies; before that a foreign first card is unrelated',()=>{
  const bottom = [cell(article(reply.id,reply.author,reply.body)), cell(article(late.id,late.author,late.body))];
  assert.equal(run(dom(bottom),root.id,true).unrelated_cards,0);
  assert.equal(run(dom(bottom),root.id,false).unrelated_cards,2);
});

test('signed-in cells: reply-revealing loaders are counted outside the nav; reply button, nav More and a tweet quoting the wording are not',()=>{
  const button = (text, extra={}) => { const b = el('button', {textContent:text, attrs:{'data-testid':extra.testid || null}}); b.closestMap = extra.nav ? {nav:'NAV'} : {}; return b; };
  const out = run(dom([cell(article(root.id,root.author,'Show more replies'))], {buttons:[
    button('Show probable spam'), button('Show more replies'), button('Show 3 replies'), button('Replies',{testid:'reply'}),
    button('More',{nav:true}), button('Like'), button('',{testid:'reply'})]}));
  assert.equal(out.actionable,3);
});

test('signed-in cells: recommendations cell ends the conversation and later cards are not replies',()=>{
  const out = run(dom([cell(article(root.id,root.author,root.body)), cell(null,'Discover more'), cell(article('777','stranger','Unrelated recommendation'))]));
  assert.equal(out.trailer,true);
  assert.deepEqual(Array.from(out.cards, c=>c.id),[root.id]);
});

test('logged-out cells: gate link and hidden reply are reported as before',()=>{
  const gate = el('a', {textContent:'Continue to X', attrs:{href:'/i/jf/onboarding/web?mode=login&redirect_after_login=%2FTheDeFinvestor%2Fstatus%2F2116510912991637934'}});
  const out = run(dom([cell(article(root.id,root.author,root.body)), cell(article(late.id,late.author,late.body,{rects:0}))],
    {signedIn:false, gate, counter:'36 replies, 16 reposts', text:'See all the replies'}));
  assert.equal(out.gated,true);
  assert.equal(out.signed_in,false);
  assert.deepEqual(Array.from(out.hidden_ids),[late.id]);
});

test('census retains each ID-backed browser-visible reply and describes gated omitted conversation', async()=>{
  const result=await collectXDiscussion(page([frame([root,reply]),frame([root,reply]),frame([root,reply])]),URL1);
  assert.equal(result.certified,true);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id]);
  assert.equal(result.displayed_replies,36);
  assert.equal(result.login_gated_omitted_conversation,true);
  assert.equal(result.signed_in,false);
});

test('late reply after one unchanged bottom snapshot is not silently omitted',async()=>{
  const result=await collectXDiscussion(page([frame([root,reply]),frame([root,reply]),frame([root,reply,late]),frame([root,reply,late]),frame([root,reply,late])]),URL1);
  assert.equal(result.certified,true);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id,late.id]);
});

test('virtualized replies seen on earlier scroll remain in accumulated census',async()=>{
  const frames=[signed([root,reply],{at_bottom:false}),signed([late],{at_bottom:false}),signed([late]),signed([late])];
  const result=await collectXDiscussion(page(frames),URL1);
  assert.equal(result.certified,true);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id,late.id]);
});

test('hidden/virtualized unseen reply fails closed, not inferred from displayed counter',async()=>{
  const result=await collectXDiscussion(page([frame([root,reply],{hidden_ids:[late.id]})]),URL1);
  assert.equal(result.certified,false);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id]);
});

test('navigation during scrolling fails closed',async()=>{
  let n=0; const p=page([frame([root,reply])]); p.url=()=>++n>1?'https://x.com/elsewhere/status/123':URL1;
  assert.equal((await collectXDiscussion(p,URL1)).certified,false);
});

test('login wall with no original card cannot certify',async()=>{
  const result=await collectXDiscussion(page([frame([], {gated:true})]),URL1);
  assert.equal(result.certified,false);
});

test('unrelated article or wrong root cannot certify same-page discussion',async()=>{
  assert.equal((await collectXDiscussion(page([frame([root,reply],{unrelated_cards:1})]),URL1)).certified,false);
  assert.equal((await collectXDiscussion(page([frame([{...root,id:'999'},reply])]),URL1)).certified,false);
});

test('unresolved load control or missing own body cannot certify',async()=>{
  assert.equal((await collectXDiscussion(page([frame([root,reply],{actionable:1})]),URL1)).certified,false);
  assert.equal((await collectXDiscussion(page([frame([root,{...reply,body:''}])]),URL1)).certified,false);
});

test('signed-in census presses the spam and reply loaders, keeps every reply and certifies without a login gate',async()=>{
  const p=page([signed([root,reply],{at_bottom:false,actionable:1}), signed([root,reply,late],{at_bottom:false,actionable:1}),
    signed([root,reply,late]), signed([root,reply,late]), signed([root,reply,late])], {clicks:['spam','replies']});
  const result=await collectXDiscussion(p,URL1);
  assert.equal(result.certified,true);
  assert.equal(result.signed_in,true);
  assert.equal(result.login_gated_omitted_conversation,false);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id,late.id]);
  assert.deepEqual(result.expanded,{spam:1,replies:1});
  // The second press is told that the root is already in the census.
  assert.deepEqual(p.pressed.map(x=>[x.kind,x.arg.rootSeen]),[['spam',false],['replies',true]]);
  assert.equal(result.unverified_reason,null);
});

test('signed-in census ends at the recommendations cell with the whole thread read',async()=>{
  const result=await collectXDiscussion(page([signed([root,reply],{at_bottom:false}), signed([reply],{at_bottom:false}), signed([late],{trailer:true})]),URL1);
  assert.equal(result.certified,true);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id,late.id]);
});

test('signed-in census stays partial with the reason while a loader cannot be pressed or replies are still hidden',async()=>{
  const stuck=await collectXDiscussion(page(settled().map(f=>({...f,actionable:2}))),URL1);
  assert.equal(stuck.certified,false);
  assert.equal(stuck.remaining_controls,2);
  assert.equal(stuck.unverified_reason,'2 reply-revealing controls remain unexpanded');
  const hidden=await collectXDiscussion(page([signed([root,reply],{hidden_ids:[late.id]}), ...settled().slice(1)]),URL1);
  assert.equal(hidden.certified,false);
  assert.equal(hidden.unseen_hidden_cards,1);
  assert.equal(hidden.unverified_reason,'some replies never rendered');
});

test('signed-in census reports the original post counter, not a reply counter seen at the bottom',async()=>{
  const result=await collectXDiscussion(page([signed([root,reply],{at_bottom:false}), signed([late],{at_bottom:false,displayed_replies:1}), signed([late],{displayed_replies:1}), signed([late],{displayed_replies:1})]),URL1);
  assert.equal(result.certified,true);
  assert.equal(result.displayed_replies,36);
});

test('signed-in census out of budget or without the original post is partial with the reason',async(t)=>{
  let calls=0;
  const clock=t.mock.method(Date,'now',()=>++calls <= 2 ? 0 : 2);
  const slow=await collectXDiscussion(page([signed([root,reply],{at_bottom:false})]),URL1,{maxMillis:1});
  clock.mock.restore();
  assert.equal(slow.certified,false);
  assert.equal(slow.unverified_reason,'reading time budget exhausted');
  const missing=await collectXDiscussion(page(settled().map(f=>({...f,cards:f.cards.slice(1)}))),URL1);
  assert.equal(missing.certified,false);
  assert.equal(missing.unverified_reason,'original post not found');
});

test('worker routes X post to ID-backed same-page text, not generic body or quote',async()=>{
  const p=page([frame([root,reply])]);
  p.goto=async()=>({status:()=>200}); p.title=async()=> 'The DeFi Investor on X / X';
  p.locator=()=>({innerText:async()=> 'Generic page body with login sidebar'});
  const row=await extract(p,URL1);
  assert.equal(row.coverage,'full', JSON.stringify(row));
  assert.equal(row.x_ui_certified,true);
  assert.equal(row.x_signed_in,false);
  assert.equal(row.x_login_gated_omitted_conversation,true);
  assert.match(row.content,/Wholesome 🤝/);
  assert.match(row.content,/2116642614585782598/);
  assert.doesNotMatch(row.content,/Generic page body/);
  assert.match(row.content,/further conversation requires login and was not read/);
  assert.equal(row.x_displayed_replies,36);
});

test('worker returns the signed-in thread with replies and the signed-in note',async()=>{
  const p=page(settled());
  p.goto=async()=>({status:()=>200}); p.title=async()=> 'The DeFi Investor on X / X';
  p.locator=()=>({innerText:async()=> 'Generic page body'});
  const row=await extract(p,URL1);
  assert.equal(row.coverage,'full', JSON.stringify(row));
  assert.equal(row.x_ui_certified,true);
  assert.equal(row.x_signed_in,true);
  assert.equal(row.x_login_gated_omitted_conversation,false);
  assert.equal(row.x_ui_reply_count,1);
  assert.match(row.content,/signed-in view: every reply visible to this account was read to the end of the thread/);
  assert.equal(row.x_ui_unverified_reason,null);
});

test('worker marks an unsigned-in or unfinished thread partial with its reason',async()=>{
  const p=page([frame([root,reply]), frame([root,reply],{at_bottom:false,actionable:1}), frame([root,reply],{at_bottom:false,actionable:1})], {clicks:[null,null]});
  p.goto=async()=>({status:()=>200}); p.title=async()=> 'The DeFi Investor on X / X';
  p.locator=()=>({innerText:async()=> 'Generic page body'});
  const row=await extract(p,URL1);
  assert.equal(row.coverage,'partial');
  assert.equal(row.x_ui_certified,false);
  // A logged-out thread keeps the login-gate note; the unfinished part is reported as the reason.
  assert.match(row.content,/further conversation requires login and was not read\.\]/);
  assert.equal(row.x_ui_unverified_reason,'1 reply-revealing controls remain unexpanded');
});

test('X long browser-visible reply uses bounded contiguous text segments', async()=>{
  const long = {...reply, body: 'X'.repeat(43000) + ' FINAL_X_REPLY'};
  const makePage = () => {
    const p=page([frame([root,long])]);
    p.goto=async()=>({status:()=>200}); p.title=async()=> 'The DeFi Investor on X / X';
    p.locator=()=>({innerText:async()=> 'Generic page body with login sidebar'});
    return p;
  };
  const first=await extract(makePage(),URL1);
  assert.equal(first.content_offset,0);
  assert.ok(Array.from(first.content).length<=40000);
  const second=await extract(makePage(),URL1,null,Array.from(first.content).length);
  assert.equal(first.content_total_chars,second.content_total_chars);
  assert.match(second.content,/FINAL_X_REPLY/);
  assert.match(first.content+second.content,/2116642614585782598/);
});
