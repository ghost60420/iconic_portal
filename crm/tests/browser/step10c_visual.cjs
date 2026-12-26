/* Run against the existing isolated fixture server (never a production writer).
 * UI_FIXTURE: {base,auth:{ceo:relativeURL},routes:{label:relativeURL},expectedStatus:{}}
 * UI_OUTPUT: evidence directory; PLAYWRIGHT_MODULE/BROWSER_EXECUTABLE reuse the test runner.
 * No dependencies are added to the CRM application. */
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright'),audit=require('./ui_contrast.cjs');
const fixture=JSON.parse(fs.readFileSync(process.env.UI_FIXTURE)),out=process.env.UI_OUTPUT;
assert(['127.0.0.1','localhost'].includes(new URL(fixture.base).hostname),'Use an isolated fixture server');
const widths=(process.env.UI_WIDTHS||'1440,390').split(',').map(Number),themes=(process.env.UI_THEMES||'luxury,corporate,professional').split(',');
const keys=process.env.UI_PAGES?.split(',')||Object.keys(fixture.routes),results=[],failures=[];
(async()=>{const browser=await chromium.launch({executablePath:process.env.BROWSER_EXECUTABLE,headless:true});try{
 for(const width of widths)for(const theme of themes){
  const context=await browser.newContext({viewport:{width,height:1000}}),page=await context.newPage();
  await page.goto(fixture.base+fixture.auth.ceo);await page.selectOption('#step6-theme-select',theme);
  for(const key of keys){
   const errors=[],assets=[],posts=[];const error=e=>errors.push(e.message),response=r=>{if(r.status()>=400&&r.url().includes('/static/'))assets.push(r.url())},request=r=>{if(r.method()==='POST')posts.push(r.url())};
   page.on('pageerror',error);page.on('response',response);page.on('request',request);
   let result={key,width,theme};try{
    const started=Date.now(),r=await page.goto(fixture.base+fixture.routes[key]);await page.evaluate(()=>document.fonts.ready);await page.waitForTimeout(100);
    const info=await page.evaluate(audit),selected=await page.evaluate(()=>document.documentElement.dataset.theme);
    result={...result,status:r.status(),responseMs:Date.now()-started,selected,errors,assets,posts,...info};
    assert.equal(result.status,fixture.expectedStatus?.[key]||200);assert.equal(selected,theme);
    assert.equal(info.scroll,info.width,'Document overflow');assert.deepEqual(errors,[]);assert.deepEqual(assets,[]);assert.deepEqual(posts,[]);
    assert.deepEqual(info.contrast,[],'Rendered text contrast');assert.deepEqual(info.small,[],'Text smaller than 12px');assert.deepEqual(info.gradients,[],'Text over unresolved gradient');
    if(['leads','ceo','daily','classic','finance','bangladesh','production','opening','lead-form','admin'].includes(key)&&[1440,390].includes(width)){
     const file=`after-${theme}-${width}-${key}.png`;await page.screenshot({path:path.join(out,'screenshots',file)});result.screenshot=file;
     if(key==='leads'&&await page.locator('.table-shell').isVisible()){await page.locator('.table-shell').scrollIntoViewIfNeeded();await page.screenshot({path:path.join(out,'screenshots',`after-${theme}-${width}-leads-table.png`)});}
    }
   }catch(e){result.failure=e.message;failures.push({key,width,theme,message:e.message.slice(0,200)});await page.screenshot({path:path.join(out,'screenshots',`failed-${theme}-${width}-${key}.png`)}).catch(()=>{});}
   page.off('pageerror',error);page.off('response',response);page.off('request',request);results.push(result);
   fs.writeFileSync(path.join(out,'visual-matrix.json'),JSON.stringify({passed:!failures.length,cases:results,failures},null,2));
   if(results.length%20===0)console.log(JSON.stringify({completed:results.length,failures:failures.length}));
  }
  await context.close();
 }
 console.log(JSON.stringify({passed:!failures.length,cases:results.length,failures}));if(failures.length)process.exitCode=1;
}finally{await browser.close();}})().catch(e=>{console.error(e);process.exitCode=1});
