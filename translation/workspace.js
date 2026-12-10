'use strict';
const $=s=>document.querySelector(s),form=$('#form'),file=$('#file'),source=$('#source'),target=$('#target'),fit=$('#fit'),model=$('#model'),legacy=$('#legacy'),downloads=$('#downloads'),statusEl=$('#status'),submit=$('#submit'),retry=$('#retry');
async function loadLanguages(){const {languages}=await api('/api/languages');for(const lang of languages){source.add(new Option(lang==='auto'?'Detect automatically':lang,lang));if(lang!=='auto')target.add(new Option(lang,lang));}target.value='Indonesian';summary();}
let csrf='',job=null,polling=false,busy=false,signedIn=false;
let quote=null,checking=false,revision=0,quoteMessage='';
const creditStatus=$('#credit-quote'),topup=$('#credit-topup');
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const transient=new Set([408,425,429,500,502,503,504]);
const connectionMessage='Connection interrupted. Try again when it is back.';
const errorText=error=>error.name==='TypeError'||error.name==='TimeoutError'?connectionMessage:error.message;
function renderQuote(){
 const remainder=quote?quote.available_credits-quote.required_credits:null;
 const text=quoteMessage||(remainder<0?'This needs '+quote.required_credits+' AI Credits. You have '+quote.available_credits+'. Add '+(-remainder)+' more to translate the full PowerPoint.':quote?quote.required_credits+' AI Credits for '+quote.slides+' slides.':'');
 creditStatus.closest('.translation-credit-check').hidden=!text;
 creditStatus.textContent=text;
 creditStatus.setAttribute('role',remainder<0?'alert':'status');
 topup.hidden=remainder===null||remainder>=0;
 submit.disabled=!signedIn||busy||checking||!quote||remainder<0;
}
function setBusy(value){busy=value;model.disabled=value;renderQuote();}
async function checkFile(){
 const input=file.files[0];
 if(!input||checking||busy||!signedIn)return;
 const current=++revision;
 checking=true;quoteMessage='Checking the slide count and your AI Credit balance…';renderQuote();
 try{
  if(quote){
   const {account}=await api('/api/account');
   if(current===revision)quote.available_credits=account.credits.total;
  }else{
   const params=new URLSearchParams({filename:input.name,allow_legacy:legacy.checked,model:model.value});
   const estimate=await api('/api/jobs/preflight?'+params,{method:'POST',body:input},progress=>{
    if(current===revision){quoteMessage=window.NotePresoUpload.describe(progress,'Counting slides and checking credits…');renderQuote();}
   });
   if(current===revision)quote=estimate;
  }
  if(current===revision)quoteMessage='';
 }catch(error){if(current===revision){quote=null;quoteMessage=errorText(error);}}
 finally{if(current===revision){checking=false;renderQuote();}}
}
function fileChanged(){
 revision++;quote=null;checking=false;quoteMessage='';renderQuote();
 if(file.files[0]?.name.toLowerCase().endsWith('.ppt')&&!legacy.checked){
  quoteMessage='Allow legacy PPT conversion to check the credits this file needs.';renderQuote();return;
 }
 void checkFile();
}
legacy.addEventListener('change',fileChanged);
window.addEventListener('online',()=>void checkFile());
window.addEventListener('focus',()=>void checkFile());
const activeKey='np.translation.activeJob';
const submissionKey='np.translation.awaitingAcceptance';
function remembered(key){try{return sessionStorage.getItem(key);}catch{return null;}}
function remember(key,value){try{if(value)sessionStorage.setItem(key,value);else sessionStorage.removeItem(key);}catch{}}
function clearActive(id){
 if(remembered(activeKey)===id)remember(activeKey,null);
 if(remembered(submissionKey)===id)remember(submissionKey,null);
}
window.addEventListener('pageshow',event=>{if(event.persisted)void refreshAccount();});
function message(text,title='READY'){
 const isFailure=['FAILED','RECOVERED','NEEDS REVIEW','CHECK STATUS','SIGN IN','PRO REQUIRED','RECONNECTING','UPLOAD ERROR','VALIDATION FAILED'].includes(title);
 const section=$('#job-status');section.hidden=false;section.classList.toggle('job-error',isFailure);
 statusEl.setAttribute('role',isFailure?'alert':'status');statusEl.textContent=text;$('#status-title').textContent=title;
 if(isFailure&&title!=='RECONNECTING')section.scrollIntoView({block:'nearest'});
}
function summary(){ $('#generation-summary').textContent=`Translate slides and speaker notes into ${target.value}. Rate: ${model.selectedOptions[0].dataset.rate} AI Credits per slide. Your source file stays unchanged.`; }
target.addEventListener('change',summary);
model.addEventListener('change',()=>{summary();fileChanged();});
file.addEventListener('change',()=>{legacy.closest('label').hidden=!file.files[0]?.name.toLowerCase().endsWith('.ppt');$('#file-label').textContent=file.files[0]?`${file.files[0].name} · ${(file.files[0].size/1048576).toFixed(1)} MB`:'Your original file stays unchanged.';fileChanged();});
async function api(url,options={},onProgress){
 const headers={...(options.headers||{}),...(options.method==='POST'?{'X-CSRF-Token':csrf}:{})};
 let r;
 const safeRead=!options.method||options.method==='GET';
 for(let attempt=0;;attempt++){
  try{
   r=onProgress
    ?await window.NotePresoUpload.request(url,{...options,headers,timeout:300000},onProgress)
    :await fetch(url,{...options,headers,signal:AbortSignal.timeout(10000)});
   if(!safeRead||attempt===2||!transient.has(r.status))break;
  }catch(error){if(!safeRead||attempt===2)throw error;}
  await pause(350*2**attempt);
 }
 if(r.status===413){const error=Error('The file limit is 100 MB.');error.status=413;throw error;}
 let d;try{d=await r.json();}catch{const e=Error('The response could not be confirmed. Your saved job can be reopened.');e.status=r.status;throw e;}
 if(!r.ok){const e=Error(typeof d.detail==='string'?d.detail:d.detail?.message||'The request could not be completed. Check the saved job before retrying.');e.status=r.status;e.detail=d.detail;throw e;}return d;
}
async function refreshHistory(){try{
 const d=await api('/api/jobs');const list=$('#history-list');list.replaceChildren();
 if(!d.jobs.length){const p=document.createElement('p');p.className='help';p.textContent='No translation jobs yet.';list.append(p);}
 for(const row of d.jobs){const item=document.createElement('article');item.className='history-item';const info=document.createElement('div'),name=document.createElement('strong'),detail=document.createElement('small');name.textContent=row.filename||'PowerPoint';detail.textContent=`${row.status} · ${row.target} · ${row.slides} slides${row.created_at?' · '+new Date(row.created_at*1000).toLocaleString():''}`;info.append(name,detail);const actions=document.createElement('div');actions.className='history-actions';const view=document.createElement('button');view.type='button';view.className='secondary';view.textContent=row.status==='failed'?'View / retry':'View job';view.addEventListener('click',()=>{job=row.id;remember(activeKey,job);downloads.replaceChildren();retry.hidden=true;void poll();$('#job-status').scrollIntoView({block:'center',behavior:'smooth'});});actions.append(view);if(row.status==='completed'){const a=document.createElement('a');a.className='download';a.textContent='Download PPTX';a.href='/api/jobs/'+row.id+'/result';actions.append(a);}item.append(info,actions);list.append(item);}
 }catch(e){$('#history-list').textContent=errorText(e);}}
async function refreshAccount(){try{const d=await api('/api/account');$('#account').textContent=`${d.account.plan_name} · ${d.account.credits.total} AI Credits available`;$('#balance').textContent=d.account.credits.total;$('#plan-name').textContent=d.account.plan_name;if(d.account.plan!=='pro'){signedIn=false;location.replace('/');}if(quote)quote.available_credits=d.account.credits.total;renderQuote();window.dispatchEvent(new CustomEvent('np-session-updated'));}catch(e){$('#account').textContent=errorText(e);}}
async function poll(){
 if(polling||!job)return;polling=true;let failures=0,missing=0;
 try{while(job){try{
  const current=job,d=await api('/api/jobs/'+current);if(current!==job)continue;failures=0;missing=0;remember(activeKey,current);if(remembered(submissionKey)===current)remember(submissionKey,null);
  message(['failed','recovered','needs_review'].includes(d.status)?d.message+' Job '+current:d.message,(d.status||'processing').replaceAll('_',' ').toUpperCase());$('#status-count').textContent=d.total_segments?`${d.completed_segments||0} / ${d.total_segments} segments`:'';$('#progress-bar').style.width=d.status==='completed'?'100%':d.total_segments?`${Math.min(95,100*(d.completed_segments||0)/d.total_segments)}%`:'5%';
  if(d.status==='recovered'){clearActive(current);
   downloads.replaceChildren();
   for(const [label,suffix] of [['Download recovery PPTX','recovery'],['Review unfinished content','recovery-report']]){
    const link=document.createElement('a');link.className='download';link.textContent=label;link.href='/api/jobs/'+current+'/'+suffix;downloads.append(link);
   }
   retry.hidden=false;setBusy(false);await Promise.all([refreshAccount(),refreshHistory()]);break;
  }
  if(d.status==='completed'){clearActive(current);downloads.replaceChildren();for(const [label,suffix,cls]of [['Download result PPTX','result','download'],['Review report','report','btn secondary']]){const a=document.createElement('a');a.className=cls;a.textContent=label;a.href='/api/jobs/'+job+'/'+suffix;downloads.append(a);}setBusy(false);await Promise.all([refreshAccount(),refreshHistory()]);break;}
  if(['failed','needs_review'].includes(d.status)){clearActive(current);retry.hidden=d.status!=='failed';setBusy(false);await Promise.all([refreshAccount(),refreshHistory()]);break;}
 }catch(e){if(e.status===401){message('Sign in again to view your job. Processing continues on the server.','SIGN IN');$('#login').hidden=false;break;}if(e.status===403){message(e.message,'PRO REQUIRED');setBusy(true);break;}if(e.status===404&&remembered(submissionKey)===job&&++missing<30){message('Waiting for the server to confirm your submission…','VALIDATING');await new Promise(r=>setTimeout(r,1500));continue;}if(e.status===404){clearActive(job);job=null;message('The saved job is not available on this account. Choose a file to start a new job.');setBusy(false);break;}message('Connection interrupted. Reconnecting to your saved job…','RECONNECTING');failures++;}
 await new Promise(r=>setTimeout(r,Math.min(30000,1500*2**Math.min(failures,4))));}}finally{polling=false;}
}
form.addEventListener('submit',async e=>{
 e.preventDefault();const f=file.files[0];if(submit.disabled||!f||!quote)return;if(f.size>100*1024*1024){message('The file limit is 100 MB.','UPLOAD ERROR');return;}if(f.name.toLowerCase().endsWith('.ppt')&&!legacy.checked){message('Allow legacy PPT conversion in settings, or save the file as PPTX in PowerPoint first.','UPLOAD ERROR');return;}
 if(!/\.(ppt|pptx|ppsx|potx)$/i.test(f.name)){message('Choose a PPTX, PPSX, POTX, or legacy PPT file. Convert PDFs to PowerPoint in Presentation first.','UPLOAD ERROR');return;}
 await checkFile();
 if(submit.disabled||file.files[0]!==f||!quote)return;
 setBusy(true);retry.hidden=true;downloads.replaceChildren();message('Preparing upload…','UPLOADING');const id=crypto.randomUUID();remember(activeKey,id);remember(submissionKey,id);
 const upload=window.NotePresoUpload.indicator(statusEl);
 let phase='upload';
 $('#status-count').textContent='';
 $('#progress-bar').style.width='0%';
 try{const q=new URLSearchParams({filename:f.name,job_id:id,source:source.value,target:target.value,fit:fit.value,model:model.value,allow_legacy:legacy.checked});await api('/api/jobs?'+q,{method:'POST',body:f},progress=>{
   phase=progress.phase;
   upload.update(progress);
   message(window.NotePresoUpload.describe(progress,'Upload complete. Validating the PowerPoint and preparing translation…'),phase==='upload'?'UPLOADING':'VALIDATING');
  });upload.hide();job=id;await refreshHistory();await poll();}
 catch(err){
  upload.hide();
  const failedPhase=err.phase||phase;
  if(err.status>=400&&err.status<500&&err.status!==409){
   clearActive(id);
   if(err.status===402&&quote&&err.detail?.code==='slide_credits_insufficient'){
    quote.available_credits=err.detail.available_credits;
    renderQuote();
    message(err.message,'AI CREDITS NEEDED');
   }else message(errorText(err),failedPhase==='upload'||err.status===413?'UPLOAD ERROR':'VALIDATION FAILED');
   setBusy(false);
  }else{
   job=id;
   message('Connection interrupted. Checking whether your translation was received…','RECONNECTING');
   await poll();
  }
 }finally{upload.remove();}
});
retry.addEventListener('click',async()=>{
 const id=job;
 if(!id||busy)return;
 retry.hidden=true;setBusy(true);message('Resuming your saved job…','RESUMING');
 try{
  await api('/api/jobs/'+id+'/retry',{method:'POST'});
  remember(activeKey,id);await poll();
 }catch(error){
  if(!error.status||error.status===409||error.status>=500){
   message('Checking whether your saved translation resumed…','RECONNECTING');
   for(let attempt=0;attempt<4;attempt++){
    const saved=await api('/api/jobs/'+id).catch(()=>null);
    if(saved&&!['failed','recovered'].includes(saved.status)){remember(activeKey,id);await poll();return;}
    await pause(1000);
   }
   message('The retry could not be confirmed. Check the saved job before trying again.','CHECK STATUS');
  }else message(errorText(error),error.status===402?'AI CREDITS NEEDED':'CHECK STATUS');
  retry.hidden=false;setBusy(false);
 }
});
let startingWorkspace=false,workspaceLoaded=false;
async function startWorkspace(){
 if(startingWorkspace||workspaceLoaded)return;
 startingWorkspace=true;setBusy(true);
 try{
 if(location.hash.startsWith('#ticket=')){const ticket=location.hash.slice(8);history.replaceState(null,'',location.pathname);await api('/api/auth/complete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ticket})});}
 const session=await api('/api/session');if(!session.authenticated){return;}csrf=session.csrf_token;signedIn=true;$('#login').hidden=true;setBusy(false);if(file.files[0])fileChanged();await loadLanguages();await Promise.all([refreshAccount(),refreshHistory()]);workspaceLoaded=true;if($('#status-title').textContent==='RECONNECTING')$('#job-status').hidden=true;
 const saved=remembered(activeKey);
 if(saved&&/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(saved)){
  job=saved;setBusy(true);message('Checking your saved translation…','PROCESSING');void poll();
 }
 }catch(e){message(errorText(e),e.status===401?'SIGN IN':'RECONNECTING');}
 finally{startingWorkspace=false;}
}
function restoreWorkspace(){
 if(!workspaceLoaded){void startWorkspace();return;}
 void refreshAccount();
 void refreshHistory();
}
window.addEventListener('online',restoreWorkspace);
window.addEventListener('focus',restoreWorkspace);
void startWorkspace();
