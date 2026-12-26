(() => {
  'use strict';
  const dirty = new Set(), libraryRequests = new Map();
  function sync(form) {
    if (form.matches('[data-reference-setup]')) {
      const checked = [...form.querySelectorAll('input[name="types"]:checked')];
      form.querySelector('[data-reference-selected]').textContent = checked.length ? checked.map(x => x.closest('label').textContent.trim()).join(', ') : 'Select reference types';
      form.querySelector('[data-reference-custom]').hidden = !checked.some(x => x.value === 'other');
    }
    const category = form.querySelector('select[name$="category"]'), custom = form.querySelector('[data-reference-file-custom]');
    if (category && custom) custom.hidden = category.value !== 'other';
  }
  function initialize(root) {root.querySelectorAll('[data-reference-form]').forEach(sync);}
  document.addEventListener('production-section-loaded', e => initialize(e.detail.root));
  initialize(document);
  document.addEventListener('input', e => {
    const form = e.target.closest('[data-reference-form]');
    if (form && !e.target.matches('[data-reference-search]')) dirty.add(form);
    if (e.target.matches('[data-reference-search]')) {
      const picker = e.target.closest('.p10c2-picker'), text = e.target.value.trim().toLowerCase(); let matches = 0;
      picker.querySelectorAll('[data-reference-options] label').forEach(label => {const show = label.textContent.toLowerCase().includes(text); label.parentElement.hidden = !show; if (show) matches++;});
      picker.querySelector('[data-reference-no-results]').hidden = matches !== 0;
    }
  });
  document.addEventListener('change', e => {const form=e.target.closest('[data-reference-form]');if(form){dirty.add(form);sync(form);}});
  window.addEventListener('beforeunload', e => {if([...dirty].some(form=>form.isConnected)){e.preventDefault();e.returnValue='';}});
  async function library(details, url) {
    const body=details.querySelector('[data-reference-library-body]');
    if(body.getAttribute('aria-busy')==='true')return;
    if(!url && details.dataset.loaded)return;
    url=url||details.dataset.libraryUrl;body.setAttribute('aria-busy','true');body.textContent='Loading permitted customer files…';
    if(!libraryRequests.has(url))libraryRequests.set(url,fetch(url,{credentials:'same-origin'}).then(r=>{if(!r.ok||r.redirected)throw Error();return r.text();}).catch(error=>{libraryRequests.delete(url);throw error;}));
    try{body.innerHTML=await libraryRequests.get(url);details.dataset.loaded='true';}
    catch(_){body.textContent='Customer files could not load. ';const retry=document.createElement('button');retry.type='button';retry.textContent='Try Again';retry.addEventListener('click',()=>library(details,url));body.append(retry);}
    finally{body.setAttribute('aria-busy','false');}
  }
  document.addEventListener('toggle', e=>{if(e.target.matches('[data-reference-library]')&&e.target.open)library(e.target);},true);
  document.addEventListener('submit', async e => {
    const form=e.target;if(!form.matches('[data-reference-form]'))return;e.preventDefault();
    if(form.dataset.submitting)return;
    const errors=form.querySelector('[data-reference-errors]');errors.textContent='';
    const payload=new FormData(form),buttons=[...form.querySelectorAll('button[type="submit"]')];
    form.dataset.submitting='true';buttons.forEach(b=>b.disabled=true);form.setAttribute('aria-busy','true');
    try{
      const response=await fetch(form.action,{method:'POST',body:payload,credentials:'same-origin',headers:{'X-Requested-With':'XMLHttpRequest'}});
      const result=await response.json();
      if(!response.ok||!result.ok){const messages=Object.values(result.errors||{}).flat().map(x=>x.message);throw Error(messages.length?messages.join('\n'):result.message||'Unable to save this reference.');}
      dirty.delete(form);
      const token=form.querySelector('[name="revision"],[name="reference_revision"]');if(token&&result.revision)token.value=result.revision;
      const root=form.closest('.p10c2-references');root.querySelector('[data-reference-status]').textContent=result.message;
      if(![...dirty].some(f=>f.isConnected&&root.contains(f))){libraryRequests.clear();document.dispatchEvent(new CustomEvent('production-reference-saved',{detail:{root,message:result.message}}));}
    }catch(error){errors.textContent=error.message||'Unable to save. Your entries are still here; try again.';}
    finally{delete form.dataset.submitting;form.removeAttribute('aria-busy');buttons.forEach(b=>b.disabled=false);}
  });
  document.addEventListener('click', e=>{
    const page=e.target.closest('[data-reference-library-page]');if(page){e.preventDefault();library(page.closest('[data-reference-library]'),page.href);return;}
    const link=e.target.closest('[data-reference-preview],.p10c2-references .product-reference-image-link');if(!link)return;
    const url=new URL(link.href,location.href);if(url.origin!==location.origin)return;
    e.preventDefault();let dialog=document.getElementById('p10c2-preview');
    if(!dialog){dialog=document.createElement('dialog');dialog.id='p10c2-preview';dialog.className='p10c2-preview';dialog.setAttribute('aria-label','Reference image preview');const close=document.createElement('button');close.type='button';close.textContent='Close Preview';close.addEventListener('click',()=>dialog.close());const img=document.createElement('img');dialog.append(close,img);document.body.append(dialog);dialog.addEventListener('click',event=>{if(event.target===dialog)dialog.close();});}
    const image=dialog.querySelector('img');image.src=url.href;image.alt=link.querySelector('img')?.alt||'Reference image';dialog.showModal();
  });
})();
