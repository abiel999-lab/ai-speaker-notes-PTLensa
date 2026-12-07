(() => {
  const form = document.querySelector('#job-form');
  const file = document.querySelector('#file');
  const drop = document.querySelector('#drop-zone');
  const notesLimit = document.querySelector('#notes-upload-limit');
  const qaLimit = document.querySelector('#qa-upload-limit');
  const notes = document.querySelector('#notes-options');
  const panel = document.querySelector('#qa-prep');
  const heading = document.querySelector('#qa-review-title');
  const review = document.querySelector('#qa-review');
  const intro = document.querySelector('#qa-intro');
  const qaHeading = document.querySelector('#qa-panel-heading');
  const notesHeading = document.querySelector('#notes-panel-heading');
  const notesBadge = document.querySelector('#notes-step-badge');
  const source = document.querySelector('#qa-source');
  const sourceName = document.querySelector('#qa-source-name');
  const changeSource = document.querySelector('#qa-change-source');
  const language = document.querySelector('#qa-language');
  const audience = document.querySelector('#qa-audience');
  const count = document.querySelector('#qa-count');
  const model = document.querySelector('#qa-model');
  const focus = document.querySelector('#qa-focus');
  const jobs = window.NotePresoDeckJobs;
  const generate = document.querySelector('#qa-generate');
  const status = document.querySelector('#qa-status');
  const progress = document.querySelector('#qa-progress');
  const download = document.querySelector('#qa-download');
  const results = document.querySelector('#qa-results');
  const notesHistory = document.querySelector('#history-list');
  const historyPane = document.querySelector('#qa-history');
  const historyList = document.querySelector('#qa-history-list');
  const historyStatus = document.querySelector('#qa-history-status');
  const more = document.querySelector('#qa-history-more');
  const tabs = [...document.querySelectorAll('[data-prep-tab]')];
  const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  let sourceJob = null;
  let transferredFile = null;
  let manualFile = false;
  let pending = false;
  let historyVersion = 0;
  let historyOffset = 0;
  const processing = window.NotePresoProcessing;
  const allowanceLabel = document.querySelector('#qa-allowance');
  const refreshAllowance = document.querySelector('#qa-refresh-allowance');
  let allowancePending = false;

  async function checkAllowance() {
    if (allowancePending) return false;
    allowancePending = true;
    generate.disabled = true;
    refreshAllowance.hidden = true;
    allowanceLabel.textContent = 'Checking your AI chat allowance…';
    try {
      const response = await processing.read('/api/v1/account/plan',{cache:'no-store'});
      const plan = response.ok && await response.json();
      const remaining = plan?.remaining?.chat_messages;
      if (remaining !== null && !Number.isInteger(remaining)) throw Error('Your AI chat allowance could not be confirmed.');
      if (remaining === 0) {
        allowanceLabel.textContent = 'Your AI chat allowance has been used. Wait for the next period or view your plan.';
        refreshAllowance.hidden = false;
        return false;
      }
      allowanceLabel.textContent = (remaining === null ? '' : remaining+' AI chat messages available. ')+'Uses one message on success.';
      generate.disabled = pending;
      return true;
    } catch (error) {
      allowanceLabel.textContent = processing.errorMessage(error);
      refreshAllowance.hidden = false;
      return false;
    } finally {allowancePending=false;}
  }
  refreshAllowance.addEventListener('click',()=>void checkAllowance());
  window.addEventListener('online',()=>{if(!panel.hidden&&!pending)void checkAllowance();});

  function modelOption(id) {
    return [...model.options].find(option => option.value === id);
  }

  function resultLink(id) { return jobs.path('qa', id) + '/download'; }

  function rememberView(id) {
    const url = new URL(location.href);
    if (id) url.searchParams.set('qa_job', id);
    else url.searchParams.delete('qa_job');
    if (url.href !== location.href) history.replaceState(history.state, '', url);
  }

  function historyRow(job) {
    const row = document.createElement('article');
    row.className = 'history-item';
    const summary = document.createElement('div');
    const filename = document.createElement('strong');
    filename.textContent = job.filename;
    const metadata = document.createElement('small');
    const state = {completed:'Completed',processing:'Processing',failed:'Failed'}[job.status] || job.status;
    metadata.textContent = [state, new Date(job.updated * 1000).toLocaleString(), modelOption(job.model)?.textContent].filter(Boolean).join(' · ');
    summary.append(filename, metadata);
    const actions = document.createElement('div');
    actions.className = 'history-actions';
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'secondary';
    open.textContent = job.status === 'processing' ? 'Track job' : job.status === 'failed' ? 'View error' : 'Open Q&A';
    open.addEventListener('click', () => {
      if (pending) return;
      rememberView(job.id);
      void run(onStatus => jobs.poll('qa', job.id, onStatus, {missingLimit:1}));
    });
    actions.append(open);
    if (job.status === 'completed') {
      const link = document.createElement('a');
      link.className = 'btn secondary';
      link.href = resultLink(job.id);
      link.textContent = 'Download TXT';
      actions.append(link);
    }
    row.append(summary, actions);
    return row;
  }

  async function loadHistory(append = false) {
    const version = ++historyVersion;
    const offset = append ? historyOffset : 0;
    more.disabled = true;
    if (!historyList.childElementCount) historyStatus.textContent = 'Loading Q&A jobs…';
    try {
      const response = await processing.read('/api/v1/deck-tools/qa/jobs?offset=' + offset,{cache:'no-store'});
      if (!response.ok) throw Error();
      const page = await response.json();
      if (version !== historyVersion) return;
      const rows = page.jobs.filter(job => uuid.test(job.id)).map(historyRow);
      if (append) historyList.append(...rows);
      else historyList.replaceChildren(...rows);
      historyOffset = offset + page.jobs.length;
      historyStatus.textContent = historyOffset ? '' : 'No Q&A jobs yet.';
      more.hidden = !page.has_more;
    } catch {
      if (version !== historyVersion) return;
      historyStatus.textContent = 'Could not load Q&A jobs. Switch tabs or refresh to try again.';
    } finally {
      if (version === historyVersion) more.disabled = false;
    }
  }

  more.addEventListener('click', () => void loadHistory(true));

  function show(message, state) {
    status.textContent = message;
    status.dataset.state = state || '';
    status.hidden = !message;
  }

  function syncSource() {
    const alternate = sourceJob?.name || transferredFile?.name;
    source.hidden = panel.hidden || !alternate;
    sourceName.textContent = alternate || '';
    drop.hidden = !source.hidden;
  }

  function activate(id) {
    for (const tab of tabs) {
      const selected = tab.getAttribute('aria-controls') === id;
      tab.setAttribute('aria-selected', String(selected));
      tab.tabIndex = selected ? 0 : -1;
    }
    panel.hidden = id !== panel.id;
    intro.hidden = panel.hidden;
    qaHeading.hidden = panel.hidden;
    notesHeading.hidden = !panel.hidden;
    notesBadge.hidden = !panel.hidden;
    notes.hidden = !panel.hidden;
    notesLimit.hidden = !panel.hidden;
    qaLimit.hidden = panel.hidden;
    historyPane.hidden = panel.hidden;
    notesHistory.hidden = !panel.hidden;
    if (!panel.hidden) {void loadHistory();void checkAllowance();}
    syncSource();
    const url = new URL(location.href);
    if (!panel.hidden) url.searchParams.set('tool', 'qa');
    else if (url.searchParams.get('tool') === 'qa') url.searchParams.delete('tool');
    if (url.href !== location.href) history.replaceState(history.state, '', url);
  }

  function reset() {
    review.hidden = true;
    download.removeAttribute('href');
    results.replaceChildren();
    show('');
  }

  for (const tab of tabs) {
    tab.addEventListener('click', () => activate(tab.getAttribute('aria-controls')));
    tab.addEventListener('keydown', event => {
      const index = ['ArrowLeft', 'ArrowRight'].includes(event.key) ? 1 - tabs.indexOf(tab) :
        event.key === 'Home' ? 0 : event.key === 'End' ? 1 : -1;
      if (index < 0) return;
      event.preventDefault();
      tabs[index].click();
      tabs[index].focus();
    });
  }

  file.addEventListener('change', event => {
    if (event.detail?.draftRestored && (sourceJob || transferredFile || pending)) return;
    manualFile = !event.detail?.draftRestored && Boolean(file.files.length);
    sourceJob = null;
    transferredFile = null;
    syncSource();
    if (!pending) reset();
  });
  document.addEventListener('notepreso:deck', event => {
    if (pending || sourceJob || manualFile) return;
    transferredFile = event.detail;
    reset();
    activate(panel.id);
    if (document.hasFocus()) generate.focus();
  });
  for (const option of [audience, count, language, model, focus]) option.addEventListener('change', reset);
  changeSource.addEventListener('click', () => {
    sourceJob = null;
    transferredFile = null;
    syncSource();
    reset();
    file.focus();
    file.click();
  });

  notesHistory.addEventListener('click', event => {
    const selected = event.target.closest('[data-qa-job]');
    if (!selected || !uuid.test(selected.dataset.qaJob)) return;
    activate(panel.id);
    generate.focus();
    if (pending) return;
    sourceJob = {id: selected.dataset.qaJob, name: selected.dataset.qaName};
    transferredFile = null;
    syncSource();
    reset();
  });

  generate.addEventListener('click', async () => {
    if (pending || generate.disabled || !(await checkAllowance())) return;
    const selected = transferredFile || file.files[0];
    if (!sourceJob && !selected) {
      show('Choose a PowerPoint first.', 'error');
      file.focus();
      return;
    }
    if (!sourceJob && !/\.pptx$/i.test(selected.name)) {
      show('Save or export this presentation as a PPTX to prepare questions.', 'error');
      file.focus();
      return;
    }
    const body = new FormData();
    if (sourceJob) body.set('job_id', sourceJob.id);
    else body.set('file', selected);
    if (language.value) body.set('language', language.value);
    body.set('audience', audience.value);
    body.set('count', count.value);
    body.set('model', model.value);
    if (focus.value.trim()) body.set('focus', focus.value.trim());
    rememberView(null);
    await run(async onStatus => {
      onStatus('Checking your session…');
      const account = await authState();
      if (account.auth_enabled && !account.authenticated) {
        throw new Error('Your session expired. Sign in again and retry.');
      }
      return jobs.start('qa', body, apiHeaders({'X-Requested-With':'fetch'}), onStatus, undefined, {
        uploadProgress: update => {
          onStatus(window.NotePresoUpload.describe(update, 'Upload complete. Waiting for the server to accept the job…'));
          if (update.percent != null) progress.value = update.percent;
        },
        onAccepted: () => void loadHistory(),
      });
    });
  });

  async function run(operation) {
    pending = true;
    const controls = [file, language, audience, count, model, focus, generate, changeSource].filter(control => !control.disabled);
    controls.forEach(control => { control.disabled = true; });
    reset();
    progress.removeAttribute('value');
    progress.hidden = false;
    show('Checking your job…', 'working');
    try {
      const job = await operation(message => {
        progress.removeAttribute('value');
        show(message, 'working');
      });
      const fragment = document.createDocumentFragment();
      for (const item of job.questions) {
        const row = document.createElement('li');
        const question = document.createElement('strong');
        const responseText = document.createElement('p');
        question.textContent = item.question;
        responseText.textContent = item.answer;
        row.append(question, responseText);
        if (item.slides.length) {
          const citation = document.createElement('small');
          citation.className = 'qa-citation';
          citation.textContent = (item.slides.length === 1 ? 'Slide ' : 'Slides ') + item.slides.join(', ');
          row.append(citation);
        }
        fragment.append(row);
      }
      results.replaceChildren(fragment);
      download.href = resultLink(job.id);
      review.hidden = false;
      const usedModel = modelOption(job.model);
      if (usedModel) model.value = usedModel.value;
      const ready = job.questions.length + (job.questions.length === 1 ? ' practice question ready.' : ' practice questions ready.');
      show(usedModel ? ready + ' Model: ' + usedModel.textContent : ready, 'success');
      if (!panel.hidden) heading.focus();
      window.loadAccountPlan?.();
    } catch (error) {
      show(processing.errorMessage(error), 'error');
    } finally {
      pending = false;
      progress.hidden = true;
      controls.forEach(control => { control.disabled = false; });
      if (!panel.hidden) {void loadHistory();void checkAllowance();}
    }
  }

  form.addEventListener('submit', event => {
    if (panel.hidden && !pending) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!panel.hidden && !generate.disabled) generate.click();
  }, true);
  activate(new URLSearchParams(location.search).get('tool') === 'qa' ? panel.id : notes.id);
  const requested = new URLSearchParams(location.search).get('qa_job') || '';
  const resumeId = uuid.test(requested) ? requested : jobs.get('qa');
  if (!panel.hidden && resumeId) void run(onStatus => jobs.poll('qa', resumeId, onStatus, uuid.test(requested) ? {missingLimit:1} : {}));
})();
