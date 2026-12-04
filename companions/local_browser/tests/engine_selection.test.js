const test = require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');const vm=require('node:vm');const path=require('node:path');
test('explicit engine selection never opens an unselected challenged engine',async()=>{
 const source=fs.readFileSync(path.join(__dirname,'../browser_worker.js'),'utf8');const module={exports:{}};
 const req=n=>n==='playwright'?{}:require(n);const calls=[];
 const sandbox={require:req,module,process:{env:{HERMES_BROWSER_SEARCH_ENGINES:'google'}},URL};
 vm.runInNewContext(source+';searchEngine=async(c,e)=>{c.push(e);return {status:"ok",results:[{engine:e,url:"https://example.org/",title:"Result"}]}};module.exports.run=search;',sandbox);
 const out=await module.exports.run(calls,'query');assert.deepEqual(calls,['google']);assert.equal(out.results.length,1);
});
