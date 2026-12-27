/* Run only against the existing isolated training servers. No live transactions. */
const fs=require('fs'),path=require('path'),assert=require('assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright'),audit=require('./ui_contrast.cjs');
const only=process.env.COMPACT_ROUTE_ONLY;
const E=process.env.UI_OUTPUT,base=process.env.UI_BASE||'http://127.0.0.1:8174',before=process.env.UI_BASELINE||'http://127.0.0.1:8175';
for(const u of [base,before])assert(['127.0.0.1','localhost'].includes(new URL(u).hostname));
fs.mkdirSync(path.join(E,'screenshots'),{recursive:true});const results=only?JSON.parse(fs.readFileSync(path.join(E,'compact-browser.json'))).cases.filter(r=>r.mode==='before'||r.label!==only):process.env.COMPACT_AFTER_ONLY?JSON.parse(fs.readFileSync(path.join(E,'compact-browser.json'))).cases.filter(r=>r.mode==='before'):[],failures=only?JSON.parse(fs.readFileSync(path.join(E,'compact-browser.json'))).failures.filter(r=>r.label!==only):[];
const routes={leads:'/leads/?view=all',lead:'/leads/1/',opportunity:'/opportunities/1/',production:'/production/1/',customer:'/customers/1/',quotation:'/costing/quick/1/',advanced_quotation:'/costing/1/'};
function write(){fs.writeFileSync(path.join(E,'compact-browser.json'),JSON.stringify({cases:results,failures},null,2));}
(async()=>{const browser=await chromium.launch({executablePath:process.env.BROWSER_EXECUTABLE,headless:true});
try{
for(const mode of (process.env.COMPACT_AFTER_ONLY?['after']:['before','after']))for(const theme of ['luxury','corporate','professional'])for(const width of [1440,390]){
 const origin=mode==='before'?before:base,context=await browser.newContext({viewport:{width,height:1000}}),page=await context.newPage();
 await page.goto(origin+'/__step7/ceo');await page.selectOption('#step6-theme-select',theme);
 for(const [label,url] of Object.entries(routes).filter(([label])=>!only||label===only)){
  const errors=[],assets=[],requests=[];const onError=e=>errors.push(e.message),onResponse=r=>{if(r.url().includes('/static/')&&r.status()>=400)assets.push(r.url());},onRequest=r=>{if(r.url().includes('/collaboration/')&&r.method()==='GET')requests.push(r.url());};page.on('pageerror',onError);page.on('response',onResponse);page.on('request',onRequest);
  const response=await page.goto(origin+url);await page.waitForTimeout(100);
  const rail=page.locator('.m10-collaboration details[data-m10-url]');
  if(await rail.count()){
   if(!await rail.evaluate(el=>el.open))await rail.locator(':scope>summary').click();
   await page.waitForFunction(el=>el.dataset.loaded==='true',await rail.elementHandle(),{timeout:12000});
  }
  if(label==='leads')await page.locator('[data-m10-sales-view=list]').click();
  if(label==='production'){
   await page.locator('#step5-section-files>summary').click();await page.locator('.p10c2-references').waitFor();
  }
  await page.evaluate(()=>{document.documentElement.style.scrollBehavior='auto';window.scrollTo({top:0,behavior:'instant'});});
  const info=await page.evaluate(audit),metrics=await page.evaluate(()=>({height:document.documentElement.scrollHeight,body:document.body.scrollHeight,main:document.querySelector('.m10-record-main')?.getBoundingClientRect().width,rail:document.querySelector('.m10-collaboration')?.getBoundingClientRect().width,railHeight:document.querySelector('.m10-collaboration')?.scrollHeight,title:document.querySelector('h1')?getComputedStyle(document.querySelector('h1')).fontSize:null,noteForms:document.querySelectorAll('textarea[name=comment_text],textarea[name=content]').length}));
  const row={mode,theme,width,label,status:response.status(),...metrics,...info,errors,assets,fragmentRequests:requests.length};results.push(row);
  if(row.status!==200||info.scroll!==info.width||errors.length||assets.length||(mode==='after'&&(info.contrast.length||info.small.length||info.gradients.length)))failures.push({mode,theme,width,label,reason:'status/overflow/error/asset',status:row.status,scroll:info.scroll,client:info.width,errors,assets});
  const file=`${mode}-${theme}-${width}-${label}.png`;await page.screenshot({path:path.join(E,'screenshots',file),fullPage:true});
  if(label==='production')for(const [part,selector] of Object.entries({references:'.p10c2-references',activity_files:'.m10-collaboration',chatter:'.m10-collaboration .m10-body'})){
   const target=page.locator(selector);if(await target.count())await target.screenshot({path:path.join(E,'screenshots',`${mode}-${theme}-${width}-${part}.png`)});
  }
  if(mode==='after'&&await rail.count()){
   const count=requests.length;await rail.locator(':scope>summary').click();await rail.locator(':scope>summary').click();await page.waitForTimeout(60);
   if(requests.length!==count||count!==0)failures.push({mode,theme,width,label,reason:'Initial/reopen Chatter must not request a fragment',requests});
   if(metrics.noteForms!==1)failures.push({mode,theme,width,label,reason:'Expected a single shared note composer',count:metrics.noteForms});
  }
  write();page.removeListener('pageerror',onError);page.removeListener('response',onResponse);page.removeListener('request',onRequest);
 }
 await context.close();
}
for(const role of ['ceo','sales','finance','production_manager','restricted'])for(const theme of ['luxury','corporate','professional']){
 const context=await browser.newContext({viewport:{width:768,height:1000}}),page=await context.newPage(),errors=[],assets=[];
 page.on('pageerror',e=>errors.push(e.message));page.on('response',r=>{if(r.url().includes('/static/')&&r.status()>=400)assets.push(r.url());});
 await page.goto(base+'/__step7/'+role);await page.selectOption('#step6-theme-select',theme);
 const paths=role==='restricted'?{assigned:'/production/2/'}:{daily:'/main-dashboard/?view=daily',classic:'/main-dashboard/?view=classic',...(role==='ceo'?{ceo:'/main-dashboard/?view=ceo'}:{}),...(['ceo','sales','finance'].includes(role)?{customer:routes.customer}:{}),...(['ceo','sales'].includes(role)?{lead:routes.lead,opportunity:routes.opportunity,quotation:routes.quotation,advanced_quotation:routes.advanced_quotation}:{}),...(['ceo','finance','production_manager'].includes(role)?{finance:'/accounting/operations/',production:routes.production}:{})};
 for(const width of [1440,768,390]){await page.setViewportSize({width,height:1000});for(const [label,url] of Object.entries(paths).filter(([label])=>!only||label===only)){
  const response=await page.goto(base+url);const rail=page.locator('.m10-collaboration details[data-m10-url]');if(await rail.count())await page.waitForFunction(el=>el.dataset.loaded==='true',await rail.elementHandle());
  const info=await page.evaluate(audit);results.push({mode:'roles',role,theme,width,label,status:response.status(),...info});
  if(response.status()!==200||info.width!==info.scroll||info.contrast.length||info.small.length||info.gradients.length)failures.push({mode:'roles',role,theme,width,label,status:response.status(),width:info.width,scroll:info.scroll});
  if(role==='restricted')assert.equal(await page.locator('.m10-collaboration').count(),0);
 }}
 if(errors.length||assets.length)failures.push({role,theme,errors,assets});write();await context.close();
}
write();console.log(JSON.stringify({cases:results.length,failures}));if(failures.length)process.exitCode=1;
}finally{await browser.close();}})().catch(e=>{write();console.error(e.stack);process.exitCode=1;});
