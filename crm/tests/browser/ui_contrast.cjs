module.exports = function auditUI() {
 const rgba = s => {const v=(s.match(/[\d.]+/g)||[]).map(Number); return v.length===3?[...v,1]:v.length===4?v:[0,0,0,0];};
 const over=(a,b)=>[...a.slice(0,3).map((v,i)=>v*a[3]+b[i]*(1-a[3])),1];
 const lum=c=>c.slice(0,3).map(v=>(v/=255)<=.04045?v/12.92:((v+.055)/1.055)**2.4).reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0);
 const desc=e=>e.tagName.toLowerCase()+(e.id?'#'+e.id:'')+[...e.classList].slice(0,3).map(s=>'.'+s).join('');
 const contrast=[],gradients=[],small=[];let checked=0,minNormal=Infinity,minLarge=Infinity;
 for(const e of document.querySelectorAll('body *')) {
  if(['SCRIPT','STYLE','NOSCRIPT','OPTION','SVG','PATH'].includes(e.tagName)||e.closest('svg,[hidden]'))continue;
  let text=[...e.childNodes].filter(n=>n.nodeType===3).map(n=>n.textContent).join('').trim();
  if(['INPUT','TEXTAREA','SELECT'].includes(e.tagName)&&!['hidden','checkbox','radio','file','color'].includes(e.type))text=e.value||e.placeholder||'Input text';
  if(!/[a-zA-Z0-9]/.test(text))continue;
  const style=getComputedStyle(e),r=e.getBoundingClientRect();if(!r.width||!r.height||style.visibility!=='visible'||e.closest(':disabled'))continue;
  let hidden=false,chain=[],p=e;while(p){const s=getComputedStyle(p);if(s.display==='none'||s.visibility==='hidden'||Number(s.opacity)===0)hidden=true;if(p.tagName==='DETAILS'&&!p.open&&!p.querySelector(':scope > summary')?.contains(e))hidden=true;chain.push({el:p,s});p=p.parentElement;}if(hidden)continue;
  let bg=[255,255,255,1];const images=[];
  for(const {el,s} of [...chain].reverse()){const col=rgba(s.backgroundColor);if(col[3]>.99)images.length=0;if(s.backgroundImage!=='none')images.push(desc(el));bg=over(col,bg);}
  const textStyle=(['INPUT','TEXTAREA'].includes(e.tagName)&&!e.value&&e.placeholder)?getComputedStyle(e,'::placeholder'):style;
  let fg=rgba(textStyle.color);if(textStyle!==style)fg[3]*=Number(textStyle.opacity);for(const {s} of chain)fg[3]*=Number(s.opacity);fg=over(fg,bg);
  const ratio=(Math.max(lum(fg),lum(bg))+.05)/(Math.min(lum(fg),lum(bg))+.05),size=parseFloat(style.fontSize),large=size>=24||(size>=18.66&&parseInt(style.fontWeight)>=700),required=large?3:4.5;
  checked++;if(large)minLarge=Math.min(minLarge,ratio);else minNormal=Math.min(minNormal,ratio);
  const row={el:desc(e),text:text.slice(0,90),ratio:Math.round(ratio*100)/100,required,size,fg:style.color,bg:bg.slice(0,3).map(Math.round),parents:chain.slice(1,4).map(x=>desc(x.el))};
  if(images.length)gradients.push({...row,images});
  if(ratio<required)contrast.push(row);
  if(size<12)small.push(row);
 }
 // Native upload-button text is not a DOM text node. Audit it explicitly on financial forms.
 for(const e of document.querySelectorAll('.fc-shell input[type=file],#payment-received-form input[type=file]')){
  const r=e.getBoundingClientRect(),own=getComputedStyle(e);if(!r.width||!r.height||own.visibility!=='visible'||e.disabled)continue;
  let hidden=false,p=e;while(p){if(p.tagName==='DETAILS'&&!p.open)hidden=true;p=p.parentElement;}if(hidden)continue;
  const style=getComputedStyle(e,'::file-selector-button'),bg=over(rgba(style.backgroundColor),[255,255,255,1]),fg=over(rgba(style.color),bg);
  const ratio=(Math.max(lum(fg),lum(bg))+.05)/(Math.min(lum(fg),lum(bg))+.05);checked++;minNormal=Math.min(minNormal,ratio);
  if(ratio<4.5)contrast.push({el:desc(e)+'::file-selector-button',text:'Choose File',ratio:Math.round(ratio*100)/100,required:4.5,fg:style.color,bg:style.backgroundColor});
 }
 const width=document.documentElement.clientWidth,scroll=document.documentElement.scrollWidth;
 const overflow=scroll>width?[...document.querySelectorAll('body *')].filter(e=>{const r=e.getBoundingClientRect();return r.width&&r.right>width+1&&!e.closest('.table-wrap,.table-responsive,.crm-table-scroll,.fc-table-wrap,.step4-table-wrap')}).slice(0,15).map(e=>({el:desc(e),right:e.getBoundingClientRect().right,width:e.getBoundingClientRect().width})):[];
 return {width,scroll,checked,minNormalContrast:Number.isFinite(minNormal)?Number(minNormal.toFixed(3)):null,minLargeContrast:Number.isFinite(minLarge)?Number(minLarge.toFixed(3)):null,contrast,gradients,small,overflow};
};
