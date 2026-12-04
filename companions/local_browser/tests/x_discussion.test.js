const {test} = require('node:test');
const assert = require('node:assert/strict');
const {collectXDiscussion, extract, scanXDiscussionFrame} = require('../browser_worker.js');
const URL1 = 'https://x.com/TheDeFinvestor/status/2116510912991637934';
const root = {id:'2116510912991637934', author:'TheDeFinvestor', body:'The DEX to CEX volume ratio is at ATH.'};
const reply = {id:'2116642614585782598', author:'rektdiomedes', body:'Wholesome 🤝'};
const frame = (cards, extra={}) => ({cards, hidden_ids:[], invalid_cards:0, unrelated_cards:0,
  pending:0, actionable:0, gated:true, gate_url:'/i/jf/onboarding/web?mode=login',
  displayed_replies:36, at_bottom:true, ...extra});
const page = (frames, url=URL1) => {
  let index=0;
  return {url:()=>url, waitForTimeout:async()=>{},
    evaluate:async fn=>String(fn).includes('scrollTo') ? undefined : frames[Math.min(index++,frames.length-1)]};
};

const vm = require('node:vm');

test('DOM scanner ignores nested quoted article and flags an unseen hidden reply',()=>{
  const rootArticle={}, quoted={}, replyArticle={}, hiddenArticle={};
  const link=(article,href)=>({closest:()=>article,getAttribute:()=>href});
  const body=(article,innerText)=>({closest:()=>article,innerText});
  rootArticle.closest=()=>rootArticle;
  rootArticle.querySelectorAll=s=>s==='a[href]' ? [link(quoted,'/quote/status/999'),link(rootArticle,'/TheDeFinvestor/status/2116510912991637934')] :
    s==='div[dir="auto"].whitespace-pre-wrap' ? [body(rootArticle,'DEX ratio'),body(quoted,'UNRELATED QUOTE')] : [];
  rootArticle.getClientRects=()=>[1];
  for(const [article,id,visible] of [[replyArticle,reply.id,true],[hiddenArticle,'2116514204241006761',false]]){
    article.closest=()=>article;
    article.querySelectorAll=s=>s==='a[href]' ? [link(article,`/reader/status/${id}`)] :
      s==='div[dir="auto"].whitespace-pre-wrap' ? [body(article,'Reply body')] : [];
    article.getClientRects=()=>visible?[1]:[];
  }
  const li=article=>({tagName:'LI',querySelectorAll:()=>[article],children:[]});
  const list={children:[li(rootArticle),li(replyArticle),li(hiddenArticle)]};
  for(const item of list.children){item.querySelectorAll=()=>[item===list.children[0]?rootArticle:item===list.children[1]?replyArticle:hiddenArticle];
    for(const article of item.querySelectorAll())article.closest=()=>item;}
  const gate={innerText:'Continue to X',getAttribute:()=>'/i/jf/onboarding/web?mode=login&redirect_after_login=%2FTheDeFinvestor%2Fstatus%2F2116510912991637934'};
  const main={innerText:'See all the replies\nContinue to X',querySelector:s=>s==='ul'?list:
    s.includes('role="group"')?{getAttribute:()=> '36 replies, 16 reposts'}:null,
    querySelectorAll:s=>s==='a[href]'?[gate]:[]};
  const document={querySelector:s=>s==='main'?main:null,body:{scrollHeight:1000}};
  const result=vm.runInNewContext(`(${scanXDiscussionFrame.toString()})('2116510912991637934')`,
    {document,window:{scrollY:100,innerHeight:900}});
  assert.deepEqual(Array.from(result.cards.map(c=>c.id)),[root.id,reply.id]);
  assert.deepEqual(Array.from(result.hidden_ids),['2116514204241006761']);
  assert.equal(result.cards[0].body,'DEX ratio');
  assert.equal(result.displayed_replies,36);
  assert.equal(result.gated,true);
});

test('worker routes X post to ID-backed same-page text, not generic body or quote',async()=>{
  const p=page([frame([root,reply])]);
  p.goto=async()=>({status:()=>200}); p.title=async()=> 'The DeFi Investor on X / X';
  p.locator=()=>({innerText:async()=> 'Generic page body with login sidebar'});
  const row=await extract(p,URL1);
  assert.equal(row.coverage,'full', JSON.stringify(row));
  assert.equal(row.x_ui_certified,true);
  assert.match(row.content,/Wholesome 🤝/);
  assert.match(row.content,/2116642614585782598/);
  assert.doesNotMatch(row.content,/Generic page body/);
  assert.equal(row.x_displayed_replies,36);
  assert.equal(row.x_login_gated_omitted_conversation,true);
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

test('census retains each ID-backed browser-visible reply and describes gated omitted conversation', async()=>{
  const frames=[frame([root,reply]),frame([root,reply]),frame([root,reply])];
  const result=await collectXDiscussion(page(frames),URL1);
  assert.equal(result.certified,true);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id]);
  assert.equal(result.displayed_replies,36);
  assert.equal(result.login_gated_omitted_conversation,true);
});

test('late reply after one unchanged bottom snapshot is not silently omitted',async()=>{
  const late={id:'2116514204241006761',author:'sametulutea',body:'Late readable reply'};
  const result=await collectXDiscussion(page([frame([root,reply]),frame([root,reply]),frame([root,reply,late]),frame([root,reply,late]),frame([root,reply,late])]),URL1);
  assert.equal(result.certified,true);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id,late.id]);
});

test('virtualized replies seen on earlier scroll remain in accumulated census',async()=>{
  const frames=[frame([root,reply]),frame([root,{id:'2116514204241006761',author:'sametulutea',body:'An accessible later reply'}]),frame([root,{id:'2116514204241006761',author:'sametulutea',body:'An accessible later reply'}])];
  const result=await collectXDiscussion(page(frames),URL1);
  assert.deepEqual(result.cards.map(c=>c.id),[root.id,reply.id,'2116514204241006761']);
});

test('hidden/virtualized unseen reply fails closed, not inferred from displayed counter',async()=>{
  const result=await collectXDiscussion(page([frame([root,reply],{hidden_ids:['2116514204241006761']})]),URL1);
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
