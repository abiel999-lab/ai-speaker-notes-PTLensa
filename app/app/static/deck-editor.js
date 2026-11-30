(() => {
  const setup = (workspace, {api, session, signin} = {}) => {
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
    const button = form.querySelector('button[type=submit]');
    if (signin) login.href = signin;
    let selected = null;
    let downloadUrl = null;

    function show(message, state) {
      status.textContent = message;
      status.dataset.state = state || '';
      status.hidden = !message;
    }

    function clearResult() {
      if (downloadUrl) URL.revokeObjectURL(downloadUrl);
      downloadUrl = null;
      download.removeAttribute('href');
      download.hidden = true;
      changes.replaceChildren();
      result.hidden = true;
      empty.hidden = false;
    }

    function setFile(next) {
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
    }

    file.addEventListener('change', () => setFile(file.files[0]));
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
      if (!body.get('language')) body.delete('language');
      const attachment = body.get('attachment');
      if (!attachment?.size) body.delete('attachment');
      if (attachment?.size > 10 * 1024 ** 2) {
        show('Choose a reference file up to 10 MB.', 'error');
        return;
      }
      clearResult();
      login.hidden = true;
      const fields = [...form.elements].filter(field => !field.disabled);
      fields.forEach(field => { field.disabled = true; });
      form.setAttribute('aria-busy', 'true');
      show('Applying your instruction…', 'working');
      try {
        const auth = await fetch(session || '/api/v1/auth/me', {
          cache: 'no-store', credentials: 'include', signal: AbortSignal.timeout(15000),
        });
        if (!auth.ok) throw new Error('Your session could not be checked. Try again.');
        const account = await auth.json();
        if (account.auth_enabled && !account.authenticated) {
          login.hidden = false;
          show('Sign in, return to this workspace, then try again. Your file is still selected.', 'error');
          return;
        }
        const headers = {'X-Requested-With': 'fetch'};
        if (account.csrf_token) headers['X-CSRF-Token'] = account.csrf_token;
        const response = await fetch(api || '/api/v1/deck-tools/fix', {
          method: 'POST', body, headers, credentials: 'include', signal: AbortSignal.timeout(90000),
        });
        if (!response.ok) {
          const data = await response.json().catch(() => null);
          if (response.status === 401) login.hidden = false;
          throw new Error(typeof data?.detail === 'string' ? data.detail : 'The deck could not be updated. Try again.');
        }
        const parts = await response.formData();
        const report = JSON.parse(parts.get('comparison'));
        const deck = parts.get('powerpoint');
        if (!(deck instanceof Blob) || !deck.size || !Array.isArray(report?.items)) {
          throw new Error('The server did not send a PowerPoint result.');
        }
        showComparison(report);
        downloadUrl = URL.createObjectURL(deck);
        download.href = downloadUrl;
        download.download = selected.name.replace(/\.pptx$/i, '') + (api ? '-updated.pptx' : '-formatted.pptx');
        empty.hidden = true;
        download.hidden = false;
        result.hidden = false;
        show('Your PowerPoint is ready to review.', 'success');
        if (!workspace.closest('[hidden]')) workspace.querySelector('#comparison-title').focus();
      } catch (error) {
        show(error.name === 'TimeoutError' ? 'The request timed out. Try again.' :
          error instanceof TypeError ? 'The connection was interrupted. Try again.' : error.message, 'error');
      } finally {
        fields.forEach(field => { field.disabled = false; });
        form.removeAttribute('aria-busy');
      }
    });
    return {setFile, show};
  };

  window.NotePresoDeckEditor = {setup};
  const standalone = document.querySelector('.deck-workspace-page [data-deck-workspace]');
  if (standalone) setup(standalone);
})();
