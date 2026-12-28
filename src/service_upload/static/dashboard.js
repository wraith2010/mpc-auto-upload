const $=(s,r=document)=>r.querySelector(s),$$=(s,r=document)=>[...r.querySelectorAll(s)];
const IC={ok:'<path d="M20 6 9 17l-5-5"/>',bad:'<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>',
 info:'<circle cx="12" cy="12" r="9"/><path d="M12 8h.01M11 12h1v4h1"/>'};
const svg=p=>`<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${p}</svg>`;
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function rel(ts){const d=Date.now()/1000-ts,a=Math.abs(d);
 if(a<45)return d<0?'in a moment':'just now';
 const s=a<3600?Math.round(a/60)+' min':a<86400?Math.round(a/3600)+' h':Math.round(a/86400)+' d';
 return d<0?'in '+s:s+' ago';}
function stamps(){for(const t of $$('time[data-ts]')){const ts=+t.dataset.ts,d=new Date(ts*1000);
 t.title=d.toLocaleString();t.textContent=Math.abs(Date.now()/1000-ts)<172800?rel(ts):d.toLocaleString([],{dateStyle:'medium',timeStyle:'short'});}}
stamps();setInterval(stamps,30000);

function toast(kind,text,acts=[],ms){const el=document.createElement('div');el.className='toast '+kind;
 el.innerHTML=svg(IC[kind]||IC.info)+`<div class="body"><div>${esc(text)}</div>${acts.length?'<div class="acts"></div>':''}</div><button class="x" aria-label="Dismiss">×</button>`;
 for(const a of acts){const l=document.createElement('a');l.textContent=a.label;l.href=a.href||'#';
  if(a.fn)l.onclick=ev=>{ev.preventDefault();a.fn();};$('.acts',el).append(l);}
 const close=()=>{el.classList.add('out');setTimeout(()=>el.remove(),260);};
 $('.x',el).onclick=close;$('#toasts').append(el);
 if(ms!==0)setTimeout(close,ms||(kind==='bad'?12000:6000));return el;}
for(const f of $$('[data-flash]')){toast(f.dataset.flash,f.textContent);f.remove();}
if(location.search.match(/[?&](msg|err)=/)){const u=new URL(location);u.searchParams.delete('msg');u.searchParams.delete('err');history.replaceState(null,'',u);}

let busy=0;function progress(on){busy+=on?1:-1;$('#progress').classList.toggle('on',busy>0);}
function setCount(n){for(const c of $$('[data-attention-count]')){c.textContent=n;c.dataset.n=n;}}

// --- buttons that work in place
document.addEventListener('submit',async ev=>{
 const f=ev.target;if(!f.matches('form[data-async]'))return;
 ev.preventDefault();
 const btn=ev.submitter||$('button',f);
 const ask=btn.dataset.confirm||f.dataset.confirm;
 if(ask&&!btn.classList.contains('armed')){
  btn.classList.add('armed');btn.dataset.label=btn.innerHTML;btn.innerHTML=esc(ask);
  clearTimeout(btn._t);btn._t=setTimeout(()=>{btn.classList.remove('armed');btn.innerHTML=btn.dataset.label;},4000);return;}
 clearTimeout(btn._t);
 const scope=f.closest('[data-item]')||f;
 const btns=$$('button',scope);btns.forEach(b=>b.disabled=true);scope.classList.add('busy');
 const label=btn.dataset.label||btn.innerHTML;btn.innerHTML=`<span class="spin"></span>${esc(f.dataset.busy||'Working…')}`;
 progress(true);
 if(f.dataset.kind==='run'){runBase=state.last?state.last.id:0;setStatus({...state,starting:true});}
 const body=new URLSearchParams(new FormData(f));if(btn.name)body.set(btn.name,btn.value);
 let r;
 try{const res=await fetch(f.getAttribute('action'),{method:'POST',body,headers:{'Accept':'application/json'}});
  r=(res.headers.get('Content-Type')||'').includes('json')?await res.json()
   :{err:res.status===401?'Your login expired: reload the page.':`The dashboard answered ${res.status}: ${(await res.text()).slice(0,200)}`};}
 catch(e){r={err:'Could not reach the dashboard: '+e.message};}
 progress(false);
 btn.classList.remove('armed');
 if(r.err){toast('bad',r.err);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);scope.classList.remove('busy');
  if(f.dataset.kind==='run'){runBase=null;setStatus({...state,starting:false});}return;}
 if(scope.matches('[data-item]')){toast('ok',r.msg);removeItem(scope);}
 else if(f.dataset.kind==='run'){toast('info',r.msg);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);scope.classList.remove('busy');
  fast=40;clearTimeout(timer);timer=setTimeout(poll,1500);}
 else if(f.dataset.reload!==undefined){toast('ok',r.msg);setTimeout(()=>location.reload(),900);}
 else{toast('ok',r.msg);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);}
});

// --- uploading the files the uploader needs
document.addEventListener('submit',ev=>{if(ev.target.matches('form[data-upload]'))ev.preventDefault();});
document.addEventListener('change',ev=>{
 const inp=ev.target,f=inp.closest&&inp.closest('form[data-upload]');if(!f)return;
 const file=inp.files[0];if(!file)return;
 const lbl=$('label',f),t=$('.t',lbl),label=t.innerHTML,reset=()=>{inp.value='';};
 if(file.size>+f.dataset.max){toast('bad',`${file.name} is too large for ${f.dataset.label}.`);reset();return;}
 lbl.classList.add('busy');inp.disabled=true;t.innerHTML='<span class="spin"></span>Uploading…';progress(true);
 const done=r=>{progress(false);lbl.classList.remove('busy');inp.disabled=false;t.innerHTML=label;reset();
  if(r.err){toast('bad',r.err);return;}toast('ok',r.msg);setTimeout(()=>location.reload(),1200);};
 const x=new XMLHttpRequest();x.open('POST',f.getAttribute('action')+(f.dataset.named!==undefined?'?name='+encodeURIComponent(file.name):''));
 x.setRequestHeader('Accept','application/json');x.setRequestHeader('Content-Type','application/octet-stream');
 x.upload.onprogress=e=>{if(e.lengthComputable)t.innerHTML=`<span class="spin"></span>${Math.round(e.loaded/e.total*100)}%`;};
 x.onload=()=>{let r;try{r=JSON.parse(x.responseText);}catch(e){r={err:x.status===401?'Your login expired: reload the page.':`The dashboard answered ${x.status}: ${x.responseText.slice(0,200)}`};}done(r);};
 x.onerror=()=>done({err:'The upload failed: the connection was closed.'});
 x.send(file);
});

function removeItem(el){el.style.maxHeight=el.scrollHeight+'px';requestAnimationFrame(()=>{el.classList.add('gone');});
 setTimeout(()=>{el.remove();const left=$$('[data-item]').length;setCount(state.attention=Math.max(0,state.attention-1));
  if(!left&&$('#attention'))$('#attention').innerHTML='<div class="empty small">'+svg(IC.ok)+'<div><b>All clear.</b> Nothing needs you.</div></div>';},380);}

// --- live uploader status
let state=JSON.parse($('#status-data').textContent),timer,fast=0,runBase=null;
function nextRun(s){const due=s.next-Date.now()/1000;
 return due<=0&&s.running?'next run when this one finishes':'next run '+(due<45?'any moment':rel(s.next));}
function setStatus(s){state=s;const el=$('#status');let st,t,sub;
 if(s.running){st='running';t='Working now';sub=(s.started?'started '+rel(s.started):'in progress')+(s.next?' · '+nextRun(s):'');}
 else if(s.starting){st='starting';t='Starting…';sub='waiting for the run to begin';}
 else if(s.timer&&s.timer!=='active'){st='off';t='Timer off';sub='no next run: start one by hand';}
 else{st='idle';t='Idle';sub=s.next?nextRun(s):(s.systemd?'no run scheduled':'timer status unavailable');}
 el.dataset.state=st;$('.t',el).textContent=t;$('.s',el).textContent=sub;setCount(s.attention);}
async function poll(){let n;try{n=await (await fetch('/api/status',{headers:{'Accept':'application/json'}})).json();}catch(e){}
 if(n){
  if(!state.running&&n.running&&!state.starting)toast('info','A run has started.');
  if(n.last&&n.last.finished&&!n.running&&(state.running||(runBase!==null&&n.last.id>runBase))){
   const st=n.last.stats||{},parts=[];
   if(st.uploaded)parts.push(st.uploaded+' uploaded');if(st.rendered)parts.push(st.rendered+' rendered');
   if(st.new)parts.push(st.new+' new');if(st.held)parts.push(st.held+' held');
   if(n.last.errors)parts.push(n.last.errors+' error'+(n.last.errors>1?'s':''));
   if(st['email failed'])parts.push('email not sent');
   toast(n.last.errors||st['email failed']?'bad':'ok','Run finished: '+(parts.join(' · ')||'nothing new'),
    [{label:'View run',href:'/runs/'+n.last.id},{label:'Reload page',fn:()=>location.reload()}],0);
   runBase=null;fast=0;}
  let starting=runBase!==null&&!n.running;
  if(starting&&fast<=1){toast('bad','The run did not start. Check journalctl -u service-upload.');runBase=null;starting=false;}
  setStatus({...n,starting});}
 fast=Math.max(0,fast-1);
 timer=setTimeout(poll,(state.running||state.starting||fast)?2500:20000);}
setStatus(state);timer=setTimeout(poll,20000);

// --- logs that keep themselves up to date (#live[data-live]: the Logs page, and a run in progress)
let liveLast=null,liveBusy=false;
async function refreshLive(){const el=$('#live[data-live]');if(!el||document.hidden||liveBusy)return;
 const picking=()=>{const x=getSelection();return x&&!x.isCollapsed&&el.contains(x.anchorNode);};
 if(picking())return; // don't wipe out text being copied
 liveBusy=true;
 try{const res=await fetch(location.href,{cache:'no-store'});if(!res.ok)return;
  const n=new DOMParser().parseFromString(await res.text(),'text/html').querySelector('#live');
  if(!n||picking()||n.outerHTML===liveLast)return;
  liveLast=n.outerHTML;
  const d=document.documentElement,follow=d.scrollHeight>innerHeight&&innerHeight+scrollY>=d.scrollHeight-60;
  el.replaceWith(document.adoptNode(n));stamps();
  if(follow)scrollTo(0,d.scrollHeight);
 }catch(e){}finally{liveBusy=false;}}
if($('#live[data-live]')){setInterval(refreshLive,5000);document.addEventListener('visibilitychange',refreshLive);}
