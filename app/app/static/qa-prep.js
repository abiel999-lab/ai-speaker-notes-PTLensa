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
  const results = document.querySelector('#qa-results');
  const tabs = [...document.querySelectorAll('[data-prep-tab]')];
  const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  let sourceJob = null;
  let transferredFile = null;
  let manualFile = false;
  let pending = false;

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
    syncSource();
    const url = new URL(location.href);
    if (!panel.hidden) url.searchParams.set('tool', 'qa');
    else if (url.searchParams.get('tool') === 'qa') url.searchParams.delete('tool');
    if (url.href !== location.href) history.replaceState(history.state, '', url);
  }

  function reset() {
    review.hidden = true;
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

  document.querySelector('#history-list').addEventListener('click', event => {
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
    if (pending) return;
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
    await run(async onStatus => {
      onStatus('Checking your session…');
      const account = await authState();
      if (account.auth_enabled && !account.authenticated) {
        throw new Error('Your session expired. Sign in again and retry.');
      }
      return jobs.start('qa', body, apiHeaders({'X-Requested-With':'fetch'}), onStatus);
    });
  });

  async function run(operation) {
    pending = true;
    const controls = [file, language, audience, count, model, focus, generate, changeSource].filter(control => !control.disabled);
    controls.forEach(control => { control.disabled = true; });
    panel.setAttribute('aria-busy', 'true');
    reset();
    show('Checking your job…', 'working');
    try {
      const job = await operation(message => show(message, 'working'));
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
      review.hidden = false;
      const modelOption = [...model.options].find(option => option.value === job.model);
      if (modelOption) model.value = modelOption.value;
      const ready = job.questions.length + (job.questions.length === 1 ? ' practice question ready.' : ' practice questions ready.');
      show(modelOption ? ready + ' Model: ' + modelOption.textContent : ready, 'success');
      if (!panel.hidden) heading.focus();
      window.loadAccountPlan?.();
    } catch (error) {
      show(error.message, 'error');
    } finally {
      pending = false;
      controls.forEach(control => { control.disabled = false; });
      panel.removeAttribute('aria-busy');
    }
  }

  form.addEventListener('submit', event => {
    if (panel.hidden && !pending) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!panel.hidden && !generate.disabled) generate.click();
  }, true);
  activate(new URLSearchParams(location.search).get('tool') === 'qa' ? panel.id : notes.id);
  const existing = jobs.get('qa');
  if (!panel.hidden && existing) void run(onStatus => jobs.poll('qa', existing, onStatus));
})();
