(()=>{
 'use strict';
 const states=new WeakMap();
 const processing=window.NotePresoProcessing;
 function setup(form){
  const file=form.querySelector('input[type=file][name=file]'),box=form.querySelector('.preflight-review');if(!file||!box)return;
  const summary=box.querySelector('.preflight-summary'),ack=box.querySelector('input[type=checkbox]'),warning=box.querySelector('.preflight-replace');
  const upload = window.NotePresoUpload.indicator(summary);
  const workspace = form.id === 'job-form';
  const submit = form.querySelector('[type=submit]');
  const check = box.querySelector('[data-preflight-check]');
  const topup = box.querySelector('[data-preflight-topup]');
  const state = {file:null, data:null, promise:null, controller:null, revision:0,
    busy:false, signedIn:workspace||document.body.dataset.authenticated==='true', permanent:submit.disabled};
  states.set(form, state);
  const languageSelect=form.querySelector('[name=language]'),languageStatus=box.querySelector('.preflight-language');
  let manualLanguage=false,applyingLanguage=false;
  const browserLanguages=typeof navigator.languages==='object'?navigator.languages:[navigator.language];
  const codes={id:'Bahasa Indonesia',en:'English',ja:'Japanese',ko:'Korean',ar:'Arabic',fr:'French',de:'German',es:'Spanish',pt:'Portuguese',ru:'Russian',it:'Italian',nl:'Dutch',tr:'Turkish',hi:'Hindi',bn:'Bengali',ur:'Urdu',ta:'Tamil',te:'Telugu',mr:'Marathi',vi:'Vietnamese',th:'Thai',ms:'Malay',fil:'Filipino',uk:'Ukrainian',pl:'Polish',cs:'Czech',ro:'Romanian',hu:'Hungarian',el:'Greek',sv:'Swedish',da:'Danish',no:'Norwegian',fi:'Finnish',he:'Hebrew',fa:'Persian',sw:'Swahili',su:'Sundanese',jv:'Javanese','zh-cn':'Chinese (Simplified)','zh-tw':'Chinese (Traditional)','zh-hk':'Cantonese (Traditional)','pt-br':'Portuguese (Brazil)','pt-pt':'Portuguese (Portugal)','fr-ca':'French (Canada)'};
  function selectLanguage(value){
   const search=form.querySelector('[data-language-filter="'+languageSelect?.id+'"]');
   if(search?.value){search.value='';search.dispatchEvent(new Event('input',{bubbles:true}));}
   if(!languageSelect||!Array.from(languageSelect.options).some(option=>option.value===value))return false;
   applyingLanguage=true;languageSelect.value=value;languageSelect.dispatchEvent(new Event('change',{bubbles:true}));applyingLanguage=false;return true;
  }
  function chooseLanguage(data){
   if(manualLanguage){languageStatus.textContent='Using your selected language. Existing notes may stay in their original language.';return;}
   if(data.detected_language&&selectLanguage(data.detected_language)){
    languageStatus.textContent='Detected from slide text: '+data.detected_language+'. Review or change this before processing.';return;
   }
   let fallback;
   for(const code of browserLanguages||[]){const key=String(code).toLowerCase();const value=codes[key]||codes[key.split('-')[0]];if(value&&selectLanguage(value)){fallback='browser';break;}}
   if(!fallback){try{const saved=localStorage.getItem('notepreso.notesLanguage');if(saved&&selectLanguage(saved))fallback='last choice';}catch(_){}}
   languageStatus.textContent=(data.language_detection==='mixed_or_uncertain'?'Mixed or uncertain slide language. ':'Slide language could not be confirmed. ')+(fallback?'Using your '+fallback+' language. ':'')+'Check the selected language before processing.';
  }
  languageSelect?.addEventListener('change',()=>{if(applyingLanguage)return;manualLanguage=true;try{localStorage.setItem('notepreso.notesLanguage',languageSelect.value);}catch(_){}if(state.data)chooseLanguage(state.data);});
  function estimate(data) {
   const mode = form.querySelector('[name=notes_mode]')?.value || 'missing_only';
   const model = form.querySelector('[name=model]')?.value || 'gpt-6-luna';
   const eligible = mode === 'missing_only' ? data.empty_notes_count : data.slide_count;
   const count = data.plan === 'free' ? Math.min(eligible, data.preview_slide_limit) : eligible;
   const credits = data.plan === 'free' ? 0 : count * data.credits_per_slide[model];
   if (!Number.isSafeInteger(credits) || !Number.isSafeInteger(data.credits_available)) {
    return {mode,count,credits:'—',blocked:true,message:'This model and balance could not be confirmed.'};
   }
   const balance = processing.creditStatus(credits, data.credits_available);
   if (data.plan === 'free' && model === 'gpt-6.1-terra') return {mode, count, credits, blocked:true, message:'Terra requires Pro. Choose Luna for a free preview.'};
   if (data.plan === 'free' && data.weekly_remaining === 0) return {mode, count, credits, blocked:true, message:'Your weekly free previews have been used.', upgrade:true};
   return {mode, count, credits, ...balance, topup:data.plan === 'pro' && balance.blocked};
  }
  function sync() {
   const quote = state.data && estimate(state.data);
   submit.disabled = state.permanent || state.busy || (state.signedIn && (!quote || quote.blocked));
   check.disabled = state.busy || !state.file || Boolean(state.promise);
   check.textContent = quote ? 'Refresh balance' : 'Check file and credits';
   topup.hidden = !quote?.topup && !quote?.upgrade;
   topup.href = quote?.upgrade ? '/pricing?reason=free_weekly_limit' : processing.pricing;
   topup.textContent = quote?.upgrade ? 'View Pro options' : 'Add AI Credits';
  }
  state.setBusy = busy => {state.busy=busy; sync();};
  function render() {
   const data = state.data;
   if (!data) {sync(); return;}
   const language = form.querySelector('[name=language]')?.selectedOptions[0]?.textContent.trim() || 'English';
   const {mode,count,credits,message,blocked} = estimate(data);
   summary.textContent = 'Notes in '+language+' · '+count+' slide'+(count===1?'':'s')+' · '+credits+' AI Credits'+(data.plan==='free'?' (Free preview).':'. Balance: '+data.credits_available+'.');
   if (message) summary.textContent += ' '+message;
   if (mode === 'missing_only' && data.existing_notes_count) summary.textContent += ' '+data.existing_notes_count+' existing notes kept.';
   summary.setAttribute('role',blocked?'alert':'status');
   summary.classList.toggle('np-preflight-error',blocked);
   warning.hidden = !(mode === 'replace_all' && data.existing_notes_count > 0);
   sync();
  }
  function reset(selected) {
   state.controller?.abort();
   state.revision++;
   state.file = selected || null;
   state.data = null;
   state.promise = null;
   ack.checked = false;
   warning.hidden = true;
   upload.hide();
   summary.setAttribute('role','status');
   summary.classList.remove('np-preflight-error');
  }
  async function inspect(selected) {
   if (!selected) return false;
   if (state.file === selected && state.data) return true;
   if (state.file === selected && state.promise) return state.promise;
   reset(selected);
   const controller = state.controller = new AbortController();
   const revision = state.revision;
   summary.textContent = 'Checking your account before uploading…';
   state.promise = (async () => {
    try {
     const auth = await processing.read('/api/v1/auth/me',{cache:'no-store', signal:controller.signal});
     if (!auth.ok) throw Error('Account could not be checked. Please try again.');
     const identity = await auth.json();
     if (!identity.authenticated) {
      if (state.revision === revision) summary.textContent = 'Sign in to check your file and credits.';
      return false;
     }
     state.signedIn = true;
     sync();
     const body = new FormData();
     body.append('file',selected);
     const response = await window.NotePresoUpload.request('/api/v1/presentations/preflight',{
      headers:{Accept:'application/json','X-Requested-With':'fetch','X-CSRF-Token':identity.csrf_token||''},
      body, signal:controller.signal, timeout:300000,
     }, progress => {
      if (state.revision !== revision) return;
      upload.update(progress);
      summary.textContent = window.NotePresoUpload.describe(progress,'Checking the slide count, language, and credits…');
     });
     const data = await response.json().catch(()=>null);
     if (!response.ok) throw Error(processing.detail(data,'The file could not be checked. Try again.'));
     if (!Number.isInteger(data?.slide_count) || !Number.isInteger(data.empty_notes_count) ||
         !Number.isInteger(data.existing_notes_count) || !['free','pro'].includes(data.plan) || !data.credits_per_slide) {
      throw Error('The file check returned an invalid result.');
     }
     if (state.revision !== revision) return false;
     state.data = data;
     chooseLanguage(data);
     render();
     return true;
    } catch (error) {
     if (error.name !== 'AbortError' && state.revision === revision) {
      summary.setAttribute('role','alert');
      summary.classList.add('np-preflight-error');
      summary.textContent = error.phase ? 'Connection interrupted during the file check. Use Check file and credits to try again.' : processing.errorMessage(error);
     }
     return false;
    } finally {
     if (state.revision === revision) {state.promise=null; upload.hide(); sync();}
    }
   })();
   sync();
   return state.promise;
  }
  async function refreshBalance() {
   const data = state.data;
   if (!data) return false;
   const response = await processing.read('/api/v1/account/plan',{cache:'no-store'});
   if (!response.ok) throw Error('Your balance could not be confirmed. Try Refresh balance again.');
   const plan = await response.json();
   if (!['free','pro'].includes(plan?.plan) || state.data !== data) return false;
   const changed = data.plan !== plan.plan;
   data.plan = plan.plan;
   data.credits_available = Number(plan.credits?.total || 0);
   data.weekly_remaining = plan.remaining?.presentations;
   if (plan.limits?.preview_slides) data.preview_slide_limit = plan.limits.preview_slides;
   render();
   if (changed) summary.textContent += ' Your plan changed. Review the estimate.';
   return !changed && !estimate(data).blocked;
  }
  state.confirm = async selected => {
   if (state.confirming) return false;
   state.confirming = true;
   try {
    if (state.file !== selected || !state.data) {
     if (await inspect(selected)) box.scrollIntoView({block:'center'});
     return false;
    }
    if (!await refreshBalance()) return false;
    if (!warning.hidden && !ack.checked) {
     summary.textContent += ' Confirm replacement before processing.';
     ack.focus();
     return false;
    }
    return true;
   } catch (error) {
    summary.textContent = processing.errorMessage(error);
    return false;
   } finally {state.confirming=false;}
  };
  function choose(selected) {
   if (selected && selected === state.file) return;
   if (!workspace && selected) {void inspect(selected); return;}
   reset(selected);
   summary.textContent = selected ? 'Check the file and credits before processing.' : 'Choose a PowerPoint first.';
   languageStatus.textContent = 'Check the output language before processing.';
   sync();
  }
  state.choose = choose;
  file.addEventListener('change',()=>choose(file.files?.[0]));
  check.addEventListener('click',async () => {
   if (!state.data) {await inspect(state.file); return;}
   check.disabled = true;
   try {await refreshBalance();}
   catch (error) {summary.textContent=processing.errorMessage(error);}
   finally {sync();}
  });
  form.addEventListener('change',event=>{
   if (event.target === file || event.target === ack) return;
   if (event.target.name === 'notes_mode') ack.checked = false;
   render();
  });
  document.addEventListener('notepreso:planchange',event=>{
   if (!state.data) return;
   const plan = event.detail;
   if (plan?.plan !== state.data.plan) {
    state.data = null;
    summary.textContent = 'Your plan changed. Check your file and credits again.';
   } else if (plan?.credits) {
    state.data.credits_available = Number(plan.credits.total || 0);
    state.data.weekly_remaining = plan.remaining?.presentations;
   }
   render();
  });
  window.addEventListener('online',()=>{
   if (state.file && !state.busy) {
    if (state.data) void refreshBalance().catch(()=>{});
    else if (!workspace) void inspect(state.file);
   }
  });
  if (file.files?.[0]) choose(file.files[0]);
  else sync();
 }
 document.querySelectorAll('#job-form,#home-preview-form').forEach(setup);
 window.NotePresoPreflight = {
  confirm(form,file){return states.get(form)?.confirm(file)??false;},
  setBusy(form,busy){states.get(form)?.setBusy(busy);},
  choose(form,file){states.get(form)?.choose(file);},
 };
})();
