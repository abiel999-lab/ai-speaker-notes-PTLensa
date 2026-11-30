(() => {
  const form = document.querySelector('#job-form');
  const file = document.querySelector('#file');
  const notes = document.querySelector('#notes-options');
  const panel = document.querySelector('#qa-prep');
  const language = document.querySelector('#qa-language');
  const generate = document.querySelector('#qa-generate');
  const status = document.querySelector('#qa-status');
  const results = document.querySelector('#qa-results');
  const tabs = [...document.querySelectorAll('[data-prep-tab]')];
  const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  let sourceJob = null;
  let transferredFile = null;
  let pending = null;

  function activate(id) {
    for (const tab of tabs) {
      const selected = tab.getAttribute('aria-controls') === id;
      tab.setAttribute('aria-selected', String(selected));
      tab.tabIndex = selected ? 0 : -1;
    }
    panel.hidden = id !== panel.id;
    notes.hidden = !panel.hidden;
    form.dispatchEvent(new Event('notepreso:prep-tab'));
  }

  function reset() {
    pending?.abort();
    pending = null;
    generate.disabled = false;
    results.replaceChildren();
    status.textContent = '';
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

  file.addEventListener('change', () => {
    sourceJob = null;
    transferredFile = null;
    reset();
  });
  document.addEventListener('notepreso:deck', event => {
    if (pending || sourceJob || file.files.length) return;
    transferredFile = event.detail;
    reset();
    activate(panel.id);
    status.textContent = 'Using ' + transferredFile.name;
  });
  language.addEventListener('change', reset);

  document.querySelector('#history-list').addEventListener('click', event => {
    const selected = event.target.closest('[data-qa-job]');
    if (!selected || !uuid.test(selected.dataset.qaJob)) return;
    sourceJob = selected.dataset.qaJob;
    transferredFile = null;
    reset();
    activate(panel.id);
    status.textContent = 'Using ' + selected.dataset.qaName;
    generate.focus();
  });

  generate.addEventListener('click', async () => {
    const selected = transferredFile || file.files[0];
    if (!sourceJob && !selected) {
      status.textContent = 'Choose a PowerPoint first.';
      file.focus();
      return;
    }
    const controller = new AbortController();
    pending = controller;
    generate.disabled = true;
    results.replaceChildren();
    status.textContent = 'Preparing questions…';
    try {
      await authState();
      const body = new FormData();
      if (sourceJob) body.set('job_id', sourceJob);
      else body.set('file', selected);
      if (language.value) body.set('language', language.value);
      const response = await fetch('/api/v1/deck-tools/qa', {
        method: 'POST',
        headers: apiHeaders({'X-Requested-With': 'fetch'}),
        body,
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(75000)]),
      });
      const answer = await response.json().catch(() => null);
      if (!response.ok || !answer?.items) {
        throw new Error(typeof answer?.detail === 'string' ? answer.detail : 'Q&A could not be prepared. Try again.');
      }
      if (pending !== controller) return;
      const fragment = document.createDocumentFragment();
      for (const item of answer.items) {
        const row = document.createElement('li');
        const question = document.createElement('strong');
        const responseText = document.createElement('p');
        question.textContent = item.question;
        responseText.textContent = item.answer;
        row.append(question, responseText);
        if (item.slides.length) {
          const source = document.createElement('small');
          source.textContent = 'Slides ' + item.slides.join(', ');
          row.append(source);
        }
        fragment.append(row);
      }
      results.replaceChildren(fragment);
      status.textContent = 'Q&A ready.';
      window.loadAccountPlan?.();
    } catch (error) {
      if (pending === controller) status.textContent = error.name === 'TimeoutError' ?
        'Q&A took too long. Try again.' : error.message;
    } finally {
      if (pending === controller) {
        pending = null;
        generate.disabled = false;
      }
    }
  });

  // The upload form also receives implicit submits from the Enter key.
  form.addEventListener('submit', event => {
    if (panel.hidden) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!generate.disabled) generate.click();
  }, true);
  activate(new URLSearchParams(location.search).get('tool') === 'qa' ? panel.id : notes.id);
})();
