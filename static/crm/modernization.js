/* Shared bounded fragment loader. No automatic financial posts or background polling. */
(() => {
 'use strict';
 const pending=new Map();
 const salesStorageKey=()=> 'iconic.sales.layout.'+(document.querySelector('[data-m10-sales-user]')?.dataset.m10SalesUser||'anonymous')+'.'+document.documentElement.dataset.theme;
 async function load(box,url,options){
  const body=box.querySelector('.m10-body'); if(!body)return;
  box.dataset.currentUrl=url;body.setAttribute('aria-busy','true');
  if(!options)body.innerHTML='<p role="status">Loading your permitted records…</p>';
  try {
   let result;
   if(options){result=await fetch(url,{credentials:'same-origin',...options});if(!result.ok)throw Error((await result.text()).replace(/<[^>]+>/g,'').slice(0,220));result=await result.text();for(const key of pending.keys())if(key.split('?')[0]===url.split('?')[0])pending.delete(key);}
   else{if(!pending.has(url))pending.set(url,fetch(url,{credentials:'same-origin',headers:{'X-Requested-With':'XMLHttpRequest'}}).then(async r=>{if(!r.ok||r.redirected)throw Error('This section is unavailable for your account.');return r.text();}).catch(e=>{pending.delete(url);throw e;}));result=await pending.get(url);}
   if(box.dataset.currentUrl!==url)return;body.innerHTML=result;box.dataset.loaded='true';document.dispatchEvent(new CustomEvent('production-section-loaded',{detail:{root:body}}));
  }catch(e){const notice=document.createElement('p');notice.setAttribute('role','alert');notice.textContent=e.message||'Unable to load. Please try again.';body.prepend(notice);box.dataset.loaded='';}
  finally{body.setAttribute('aria-busy','false');}
 }
 document.querySelectorAll('[data-m10-url]').forEach(box=>{
  box.addEventListener('toggle',()=>{if(box.open&&!box.dataset.loaded)load(box,box.dataset.m10Url);});
  box.addEventListener('click',e=>{
   const link=e.target.closest('[data-m10-link]');if(link){e.preventDefault();const u=new URL(box.dataset.m10Url,location.origin);u.search=link.getAttribute('href');load(box,u.pathname+u.search);}
   const reply=e.target.closest('[data-m10-reply]');if(reply){const field=box.querySelector('[name=reply_to]');if(field){field.value=reply.dataset.m10Reply;box.querySelector('[data-m10-reply-label]').textContent='Replying to note #'+field.value;box.querySelector('textarea[name=content]').focus();}}
  });
  box.addEventListener('submit',async e=>{
   const f=e.target;if(!f.matches('[data-m10-form],[data-m10-filter]'))return;e.preventDefault();if(f.dataset.saving)return;
   if(f.matches('[data-m10-filter]')){const u=new URL(box.dataset.m10Url,location.origin);new FormData(f).forEach((v,k)=>u.searchParams.set(k,v));load(box,u.pathname+u.search);return;}
   f.dataset.saving='true';const b=f.querySelector('button[type=submit],button:not([type])');if(b)b.disabled=true;
   await load(box,box.dataset.m10Url,{method:'POST',body:new FormData(f)});f.dataset.saving='';if(b)b.disabled=false;
  });
 });
 document.querySelectorAll('[data-m10-sales-view]').forEach(b=>b.addEventListener('click',()=>{
  const mode=b.dataset.m10SalesView;document.querySelectorAll('[data-m10-sales-view]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)));
  document.querySelectorAll('[data-m10-sales-layout]').forEach(x=>x.hidden=x.dataset.m10SalesLayout!==mode);
  const cards=document.querySelector('[data-m10-sales-layout="cards"]'),board=document.querySelector('[data-m10-sales-layout="kanban"]');
  if(mode==='cards'&&cards)document.querySelectorAll('[data-m10-card]').forEach(c=>cards.append(c));
  if(mode==='kanban'&&board){
   const all=[...document.querySelectorAll('[data-m10-card]')],groups=new Map(),labels=new Map(JSON.parse(document.getElementById('m10-lead-stages')?.textContent||'[]'));
   labels.forEach((label,stage)=>groups.set(stage,[]));
   all.forEach(c=>{const k=c.dataset.stage||'Not recorded';if(!groups.has(k))groups.set(k,[]);groups.get(k).push(c);});board.replaceChildren();
   groups.forEach((rows,stage)=>{const lane=document.createElement('section');lane.className='m10-lane';lane.dataset.stage=stage;const h=document.createElement('h3');h.textContent=(labels.get(stage)||stage)+' · '+rows.length;lane.append(h,...rows);board.append(lane);});
  }

  try{sessionStorage.setItem(salesStorageKey(),mode);}catch(_){}
 }));
 let dragged=null;
 document.addEventListener('dragstart',e=>{const card=e.target.closest('[data-m10-card][data-edit-url]');if(card){dragged=card;e.dataTransfer.setData('text/plain',card.dataset.editUrl);}});
 document.addEventListener('dragover',e=>{if(dragged&&e.target.closest('.m10-lane'))e.preventDefault();});
 document.addEventListener('drop',e=>{const lane=e.target.closest('.m10-lane');if(!dragged||!lane)return;e.preventDefault();const card=dragged;dragged=null;if(confirm('Review this stage change in the existing edit form? No changes are saved until you submit it.'))location.assign(card.dataset.editUrl+'?proposed_status='+encodeURIComponent(lane.dataset.stage));});
 document.addEventListener('dragend',()=>{dragged=null;});
 document.addEventListener('change',e=>{if(!e.target.matches('[data-m10-stage]')||!e.target.value)return;const card=e.target.closest('[data-edit-url]');if(card)location.assign(card.dataset.editUrl+'?proposed_status='+encodeURIComponent(e.target.value));});
 function applySalesPresentation(){
  let saved;try{saved=sessionStorage.getItem(salesStorageKey());}catch(_){}
  const mode=['list','cards','kanban'].includes(saved)?saved:({luxury:'list',corporate:'kanban',professional:'cards'}[document.documentElement.dataset.theme]||'list');
  document.querySelector('[data-m10-sales-view="'+mode+'"]')?.click();
 }
 applySalesPresentation();new MutationObserver(applySalesPresentation).observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
})();
