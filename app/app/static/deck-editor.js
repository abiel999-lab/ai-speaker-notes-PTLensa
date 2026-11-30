(() => {
  const account = document.querySelector('[data-deck-account]');
  if (account) {
    const balance = account.querySelector('[data-deck-balance]');
    const detail = account.querySelector('[data-deck-credit-detail]');
    const refresh = account.querySelector('[data-deck-refresh]');
    const numbers = new Intl.NumberFormat();
    async function loadCredits() {
      refresh.disabled = true;
      try {
        const response = await fetch('/api/v1/account/plan', {cache:'no-store', signal:AbortSignal.timeout(8000)});
        if (!response.ok) throw Error();
        const {credits} = await response.json();
        balance.textContent = 'AI Credits · ' + numbers.format(credits.total) + ' available';
        detail.textContent = 'Monthly ' + numbers.format(credits.monthly) + ' · Top-up ' + numbers.format(credits.topup) + ' · Shared with Speaker Notes';
        detail.hidden = false;
      } catch {
        balance.textContent = 'AI Credits unavailable';
        detail.hidden = true;
      } finally { refresh.disabled = false; }
    }
    refresh.addEventListener('click', loadCredits);
    void loadCredits();
  }

  const setup = workspace => {
    const form = workspace.querySelector('#deck-editor');
    const file = form.elements.file;
    const status = workspace.querySelector('#deck-editor-status');
    const source = workspace.querySelector('#deck-source');
    const drop = workspace.querySelector('[data-deck-drop]');
    const browse = workspace.querySelector('[data-deck-browse]');
    const result = workspace.querySelector('#deck-editor-result');
    const empty = workspace.querySelector('[data-deck-empty]');
    const changes = workspace.querySelector('#deck-changes');
    const summary = workspace.querySelector('[data-deck-summary]');
    const download = workspace.querySelector('#deck-download');
    const login = workspace.querySelector('#deck-editor-signin');
    const button = [...form.elements].find(control => control.type === 'submit');
    const kind = workspace.dataset.tool;
    const jobs = window.NotePresoDeckJobs;
    const scope = workspace.dataset.draftOwner && workspace.dataset.draft
      ? workspace.dataset.draftOwner + ':' + workspace.dataset.draft : undefined;
    const draftStatus = workspace.querySelector('[data-deck-draft-status]');
    const referenceLabel = workspace.querySelector('[data-deck-restored-reference]');
    const removeReference = workspace.querySelector('[data-deck-remove-reference]');
    let draftStore;
    let loadingDraft = Boolean(scope);
    let pendingHandoff;
    let reference = null;
    let selected = null;

    function draftMessage(message) {
      draftStatus.textContent = message;
      draftStatus.hidden = !message;
    }

    function saveDraft(key, value) {
      if (!draftStore) return;
      void draftStore.saveDocumentDraft('deck-update:' + scope + ':' + key, value)
        .catch(() => draftMessage('Browser storage could not save this draft.'));
    }

    function saveFields() {
      saveDraft('fields', {instruction:form.elements.instruction.value, language:form.elements.language.value});
    }

    function setReference(next, restored = false) {
      reference = next || null;
      referenceLabel.hidden = !restored || !reference;
      referenceLabel.textContent = reference ? 'Selected reference: ' + reference.name : '';
      removeReference.hidden = !reference;
    }

    function show(message, state) {
      status.textContent = message;
      status.dataset.state = state || '';
      status.hidden = !message;
    }

    function clearResult() {
      download.removeAttribute('href');
      download.hidden = true;
      changes.replaceChildren();
      result.hidden = true;
      empty.hidden = false;
    }

    function setFile(next, persist = true) {
      clearResult();
      selected = next || null;
      if (selected && (!/\.pptx$/i.test(selected.name) || !selected.size || selected.size > Number(file.dataset.maxMb) * 1024 ** 2)) {
        selected = null;
        file.value = '';
        show('Choose a non-empty PPTX within the upload limit.', 'error');
      } else {
        show('');
      }
      drop.toggleAttribute('data-selected', Boolean(selected));
      source.textContent = selected?.name || 'Choose or drop a PowerPoint';
      browse.textContent = selected ? 'Replace' : 'Browse';
      if (persist) saveDraft('powerpoint', selected);
    }

    file.addEventListener('change', () => setFile(file.files[0]));
    document.addEventListener('notepreso:deck', event => {
      if (loadingDraft) pendingHandoff = event.detail;
      else if (!button.disabled && !selected) setFile(event.detail);
    });
    drop.addEventListener('dragover', event => {
      event.preventDefault();
      if (!button.disabled) drop.setAttribute('data-drag', '');
    });
    drop.addEventListener('dragleave', () => drop.removeAttribute('data-drag'));
    drop.addEventListener('drop', event => {
      event.preventDefault();
      drop.removeAttribute('data-drag');
      if (!button.disabled && event.dataTransfer.files.length) {
        file.value = '';
        setFile(event.dataTransfer.files[0]);
      }
    });
    workspace.querySelectorAll('[data-instruction]').forEach(example => {
      example.addEventListener('click', () => {
        form.elements.instruction.value = example.dataset.instruction;
        form.elements.instruction.focus();
        if (scope) saveFields();
      });
    });
    window.addEventListener('pagehide', event => {
      if (!event.persisted) clearResult();
    });

    function showComparison(report) {
      const bySlide = new Map();
      for (const item of report.items) {
        if (!bySlide.has(item.slide)) bySlide.set(item.slide, []);
        bySlide.get(item.slide).push(item);
      }
      for (const [slide, items] of bySlide) {
        const group = document.createElement('details');
        const heading = document.createElement('summary');
        const count = document.createElement('span');
        heading.textContent = 'Slide ' + slide;
        count.textContent = items.length + (items.length === 1 ? ' change' : ' changes');
        heading.append(count);
        group.append(heading);
        group.open = !changes.childElementCount;
        for (const item of items) {
          const columns = document.createElement('div');
          columns.className = 'deck-comparison';
          for (const [label, value] of [['Before', item.before], ['After', item.after]]) {
            const block = document.createElement('div');
            const name = document.createElement('small');
            const text = document.createElement('p');
            name.textContent = label;
            text.textContent = value || '—';
            block.append(name, text);
            columns.append(block);
          }
          group.append(columns);
        }
        changes.append(group);
      }
      summary.textContent = report.total > report.items.length ?
        'Showing ' + report.items.length + ' of ' + report.total + ' changes.' :
        report.total + (report.total === 1 ? ' change' : ' changes') + ' across ' +
        bySlide.size + (bySlide.size === 1 ? ' slide.' : ' slides.');
    }

    function ready(job) {
      showComparison(job.comparison);
      download.href = jobs.path(kind, job.id) + '/download';
      empty.hidden = true;
      download.hidden = false;
      result.hidden = false;
      show((job.filename || 'Your PowerPoint') + ' is ready to review.', 'success');
      workspace.querySelector('#comparison-title').focus();
    }

    async function work(run) {
      clearResult();
      login.hidden = true;
      const controls = [...form.elements].filter(control => !control.disabled);
      controls.forEach(control => { control.disabled = true; });
      form.setAttribute('aria-busy', 'true');
      try {
        ready(await run(message => show(message, 'working')));
      } catch (error) {
        show(error.message, 'error');
      } finally {
        controls.forEach(control => { control.disabled = false; });
        form.removeAttribute('aria-busy');
      }
    }

    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (button.disabled) return;
      if (!selected) {
        show('Choose a PowerPoint first.', 'error');
        file.focus();
        return;
      }
      const body = new FormData(form);
      body.set('file', selected);
      if (scope && reference) body.set('attachment', reference);
      for (const field of ['language', 'font', 'size', 'alignment']) {
        if (!body.get(field)) body.delete(field);
      }
      if (kind === 'fix' && !body.get('instruction')?.trim() &&
          !['font', 'size', 'alignment'].some(field => body.has(field))) {
        show('Choose a font, size, or alignment, or write an instruction.', 'error');
        return;
      }
      const attachment = body.get('attachment');
      if (!attachment?.size) body.delete('attachment');
      if (attachment?.size > 10 * 1024 ** 2) {
        show('Choose a reference file up to 10 MB.', 'error');
        return;
      }
      await work(async onStatus => {
        onStatus('Checking your session…');
        const response = await fetch('/api/v1/auth/me', {cache:'no-store', signal:AbortSignal.timeout(15000)});
        if (!response.ok) throw new Error('Your session could not be checked. Try again.');
        const account = await response.json();
        if (account.auth_enabled && !account.authenticated) {
          login.hidden = false;
          throw new Error('Sign in, return to this workspace, then try again. Your file is still selected.');
        }
        const headers = {'X-Requested-With':'fetch'};
        if (account.csrf_token) headers['X-CSRF-Token'] = account.csrf_token;
        return jobs.start(kind, body, headers, onStatus, scope);
      });
    });
    function resumeJob() {
      const job = jobs.get(kind, scope);
      if (job) {
        show('Checking your saved job…', 'working');
        void work(onStatus => jobs.poll(kind, job, onStatus, {scope}));
      }
    }

    if (scope) {
      form.elements.instruction.addEventListener('input', saveFields);
      form.elements.language.addEventListener('change', saveFields);
      form.elements.attachment.addEventListener('change', () => {
        setReference(form.elements.attachment.files[0]);
        saveDraft('reference', reference?.size <= 10 * 1024 ** 2 ? reference : null);
      });
      removeReference.addEventListener('click', () => {
        form.elements.attachment.value = '';
        setReference(null);
        saveDraft('reference', null);
      });
      const controls = [...form.elements].filter(control => !control.disabled);
      controls.forEach(control => { control.disabled = true; });
      void (async () => {
        try {
          draftStore = await import('/assets/document-drafts-v1.js?v=1');
          const read = key => draftStore.loadDocumentDraft('deck-update:' + scope + ':' + key);
          const [fields, powerpoint, attachment] = await Promise.all(['fields', 'powerpoint', 'reference'].map(read));
          if (fields) {
            form.elements.instruction.value = fields.instruction;
            form.elements.language.value = fields.language;
          }
          if (powerpoint) setFile(powerpoint, false);
          if (attachment) setReference(attachment, true);
        } catch {
          draftMessage('Browser storage could not open this draft. You can continue working on this page.');
        } finally {
          loadingDraft = false;
          controls.forEach(control => { control.disabled = false; });
          if (pendingHandoff && !selected) setFile(pendingHandoff);
          resumeJob();
        }
      })();
    } else {
      resumeJob();
    }
  };

  const workspace = document.querySelector('.deck-workspace-page [data-deck-workspace]');
  if (workspace) setup(workspace);
})();
