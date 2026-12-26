/* Exact-role and expanded-panel checks on an isolated fixture, never production. */
const fs=require('fs'),path=require('path'),assert=require('assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright'),audit=require('./ui_contrast.cjs');
const base=process.env.UI_BASE||'http://127.0.0.1:8174',out=process.env.UI_OUTPUT;
assert(['127.0.0.1','localhost'].includes(new URL(base).hostname));fs.mkdirSync(out,{recursive:true});
const rows=[],failures=[];
(async()=>{const browser=await chromium.launch({executablePath:process.env.BROWSER_EXECUTABLE});
async function record(page,label,role,theme,width){
 const info=await page.evaluate(audit),row={label,role,theme,width,...info};
 try{assert.equal(info.scroll,info.width,'Document overflow');assert.deepEqual(info.contrast,[],'Rendered contrast');assert.deepEqual(info.small,[],'Small text');assert.deepEqual(info.gradients,[],'Unresolved gradient');}catch(e){row.failure=e.message;failures.push({label,role,theme,width,failure:e.message.slice(0,200)});await page.screenshot({path:path.join(out,`failed-${role}-${theme}-${width}-${label.replace(/[^a-z0-9]/gi,'_')}.png`)});}
 rows.push(row);fs.writeFileSync(path.join(out,'acceptance.json'),JSON.stringify({passed:!failures.length,cases:rows,failures},null,2));
}
try{
for(const role of ['ceo','sales','finance','production_manager','restricted'])for(const theme of ['luxury','corporate','professional']){
 const context=await browser.newContext({viewport:{width:1440,height:1000}}),page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.goto(base+'/__step7/'+role);await page.selectOption('#step6-theme-select',theme);
 const routes=role==='restricted'?{assigned:'/production/2/'}:{daily:'/main-dashboard/?view=daily',classic:'/main-dashboard/?view=classic',...(role==='ceo'?{ceo:'/main-dashboard/?view=ceo'}:{}),...(['ceo','sales'].includes(role)?{leads:'/leads/?view=my'}:{}),...(['ceo','finance','production_manager'].includes(role)?{finance:'/accounting/operations/'}:{})};
 for(const width of [1440,768,390]){
  await page.setViewportSize({width,height:1000});
  for(const [label,url] of Object.entries(routes)){
   const r=await page.goto(base+url);assert.equal(r.status(),200,role+' '+url);await page.waitForTimeout(70);assert.equal(await page.getAttribute('html','data-theme'),theme);await record(page,label,role,theme,width);
  }
 }
 assert.deepEqual(errors,[],role+' JavaScript errors');await context.close();
}
for(const theme of ['luxury','corporate','professional'])for(const width of [1440,390]){
 const context=await browser.newContext({viewport:{width,height:1000}}),page=await context.newPage(),errors=[],counts={};page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.method()==='GET'&&(r.url().includes('modern_panel=')||r.url().includes('/collaboration/')))counts[r.url()]=(counts[r.url()]||0)+1;});
 await page.goto(base+'/__step7/ceo');await page.selectOption('#step6-theme-select',theme);
 await page.goto(base+'/main-dashboard/?view=ceo');
 const toggle=page.locator('.step4-nav-toggle');if(await toggle.isVisible()&&await toggle.getAttribute('aria-expanded')!=='true')await toggle.click();
 for(const id of ['sales','financial','operations','marketing','aiTools','admin']){
  const trigger=page.locator('#'+id+'Btn');if(!await trigger.count())continue;
  await trigger.hover();await page.waitForTimeout(100);const menu=page.locator('#'+id+'Dropdown > .crm-dropdown-menu');
  if(await menu.isVisible()){
   const rect=await menu.boundingBox();assert(rect.y>=0&&rect.y<1000&&rect.x>=0&&rect.x+rect.width<=width+1,'Menu must be inside viewport');
   await record(page,'navigation-'+id,'ceo',theme,width);
  }
  await page.keyboard.press('Escape');await page.mouse.move(width-5,999);await page.waitForTimeout(260);
 }
 for(const url of ['/main-dashboard/?view=ceo','/main-dashboard/?view=daily','/accounting/operations/','/customers/1/','/production/1/','/opportunities/1/','/leads/1/','/costing/quick/1/']){
  await page.goto(base+url);const panels=page.locator('details[data-m10-url]');const n=await panels.count();
  for(let i=0;i<n;i++){
   const panel=panels.nth(i),label=await panel.getAttribute('data-m10-url');await panel.locator(':scope > summary').click();await panel.waitFor({state:'visible'});await page.waitForFunction(el=>el.dataset.loaded==='true',await panel.elementHandle(),{timeout:12000});await record(page,'expanded-'+label,'ceo',theme,width);
   await panel.locator(':scope > summary').click();const before={...counts};await panel.locator(':scope > summary').click();await page.waitForTimeout(70);assert.deepEqual(counts,before,'Repeated open must not issue another request');
   if(url==='/customers/1/')for(const filter of ['library','journey']){await panel.locator(`[data-m10-link][href="?filter=${filter}"]`).click();await page.waitForFunction(el=>el.getAttribute('aria-busy')==='false',await panel.locator('.m10-body').elementHandle());await record(page,'customer-'+filter,'ceo',theme,width);}
   await panel.locator(':scope > summary').click();
  }
 }
 await page.goto(base+'/leads/?view=all');for(const layout of ['cards','kanban','list']){await page.locator(`[data-m10-sales-view=${layout}]`).click();await record(page,'sales-'+layout,'ceo',theme,width);}
 await page.reload();assert.equal(await page.locator('[data-m10-sales-view=list]').getAttribute('aria-pressed'),'true');
 assert.deepEqual(errors,[],'Expanded panels JavaScript errors');await context.close();
}
console.log(JSON.stringify({passed:!failures.length,cases:rows.length,failures}));if(failures.length)process.exitCode=1;
}finally{await browser.close();}})().catch(e=>{fs.writeFileSync(path.join(out,'fatal.json'),JSON.stringify({error:e.stack}));console.error(e);process.exitCode=1});
