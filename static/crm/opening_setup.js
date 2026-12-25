/* Guided presentation for the existing secure forms. No financial calculations or POST APIs. */
(() => {
  'use strict';
  const root=document.getElementById('step9-opening-setup');
  if(!root)return;
  const steps=[...root.querySelectorAll('[data-ob-step]')],nav=[...root.querySelectorAll('.ob-step-nav [data-ob-target]')];
  const available=nav.filter(button=>!button.disabled).map(button=>Number(button.dataset.obTarget));
  const editor=root.querySelector('#step9-opening-form'),picker=root.querySelector('.ob-step-picker');
  let active=Number(root.dataset.initialStep)||available[0], dirty=false, submitting=false;
  const snapshots=new Map();
  const signature=form=>JSON.stringify([...new FormData(form).entries()].filter(([key])=>key!=='csrfmiddlewaretoken').map(([key,value])=>[key,value instanceof File?(value.name?[value.name,value.size,value.lastModified]:null):value]));
  root.querySelectorAll('form[method="post"]').forEach(form=>snapshots.set(form,signature(form)));
  function changed(){dirty=[...snapshots].some(([form,value])=>signature(form)!==value);root.querySelectorAll('[data-ob-save-state]').forEach(label=>label.textContent=dirty?'Unsaved changes':'Saved values unchanged');}
  root.addEventListener('input',event=>{if(event.target.closest('form[method="post"]'))changed();});
  root.addEventListener('change',event=>{if(event.target.closest('form[method="post"]'))changed();});
  window.addEventListener('beforeunload',event=>{if(dirty&&!submitting){event.preventDefault();event.returnValue='';}});
  root.addEventListener('submit',event=>{
    const form=event.target;if(!form.matches('form[method="post"]'))return;
    if(form.dataset.submitting){event.preventDefault();return;}
    submitting=true;form.dataset.submitting='true';form.setAttribute('aria-busy','true');
    // Preserve the clicked submitter's value; disabling it before navigation could drop the action.
    form.querySelectorAll('button[type="submit"],button[name="action"]').forEach(button=>button.setAttribute('aria-disabled','true'));
  });
  function reveal(element){
    // The shared sticky header grows on mobile and when navigation wraps.
    const header=document.querySelector('.crm-topbar');
    const offset=(header?header.getBoundingClientRect().height:0)+16;
    window.scrollTo({top:Math.max(0,window.scrollY+element.getBoundingClientRect().top-offset),behavior:'instant'});
  }
  function show(number,{ask=true,focus=true}={}){
    if(!available.includes(number))return;
    if(number!==active&&ask&&dirty&&!window.confirm('You have unsaved changes. Switch steps without saving? Your edits will remain on this page until you reload or leave.'))return;
    active=number;steps.forEach(step=>step.hidden=Number(step.dataset.obStep)!==number);
    nav.forEach(button=>{if(Number(button.dataset.obTarget)===number)button.setAttribute('aria-current','step');else button.removeAttribute('aria-current');});
    root.querySelectorAll('[data-ob-step-label]').forEach(label=>label.textContent='Step '+number+' of 9');
    root.querySelectorAll('[data-ob-previous]').forEach(button=>button.disabled=available.indexOf(number)===0);
    root.querySelectorAll('[data-ob-next]').forEach(button=>button.hidden=available.indexOf(number)===available.length-1);
    const url=new URL(location.href);url.searchParams.set('step',number);history.replaceState(null,'',url);
    if(matchMedia('(max-width: 1000px)').matches)picker.open=false;
    if(focus){const heading=root.querySelector('#ob-title-'+number);heading.focus({preventScroll:true});reveal(heading);}
  }
  root.addEventListener('click',event=>{
    const button=event.target.closest('[data-ob-target],[data-ob-next],[data-ob-previous]');if(!button||button.disabled)return;
    const offset=button.hasAttribute('data-ob-next')?1:-1;
    show(button.dataset.obTarget?Number(button.dataset.obTarget):available[available.indexOf(active)+offset]);
  });
  function fields(){
    if(!editor)return;
    const kind=editor.elements.balance_kind.value;
    editor.querySelectorAll('[data-ob-kinds]').forEach(row=>{
      const kinds=row.dataset.obKinds.split(' ').filter(Boolean),inputs=[...row.querySelectorAll('select,textarea,input:not(.crm-select-search-input)')];
      const relevant=!kinds.length||kinds.includes(kind),retained=inputs.some(input=>input.type==='file'?input.files.length:input.value.trim());
      row.hidden=!relevant&&!retained&&!row.querySelector('.errorlist');
      const notice=row.querySelector('[data-ob-retained]');if(notice)notice.hidden=relevant||!retained;
    });
  }
  editor?.elements.balance_kind.addEventListener('change',fields);
  editor?.addEventListener('invalid',event=>{
    const section=event.target.closest('details');if(section)section.open=true;
    show(Number(root.dataset.editorStep),{ask:false,focus:false});
  },true);
  fields();show(active,{ask:false,focus:false});
  // Preserve values when navigating backwards; browsers can restore a submitted page from cache.
  window.addEventListener('pageshow',event=>{if(event.persisted){submitting=false;root.querySelectorAll('form').forEach(form=>{delete form.dataset.submitting;form.removeAttribute('aria-busy');form.querySelectorAll('[aria-disabled]').forEach(button=>button.removeAttribute('aria-disabled'));});changed();}});
  if(location.hash==='#step10a-entry'&&!root.querySelector('#step10a-entry')?.hidden){
    reveal(root.querySelector('#step10a-entry'));
  }
})();
