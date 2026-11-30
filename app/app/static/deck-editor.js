(() => {
  const form = document.querySelector('#deck-editor');
  const file = form.elements.file;
  const status = document.querySelector('#deck-editor-status');
  const source = document.querySelector('#deck-source');
  const result = document.querySelector('#deck-editor-result');
  const changes = document.querySelector('#deck-changes');
  const download = document.querySelector('#deck-download');
  const button = form.querySelector('button');
  let transferredFile = null;
  let downloadUrl = null;

  function clearResult() {
    if (downloadUrl) URL.revokeObjectURL(downloadUrl);
    downloadUrl = null;
    download.removeAttribute('href');
    changes.replaceChildren();
    result.hidden = true;
  }

  file.addEventListener('change', () => {
    transferredFile = null;
    file.required = true;
    source.textContent = file.files[0]?.name || 'Choose a PPTX file.';
    clearResult();
  });
  document.addEventListener('notepreso:deck', event => {
    if (button.disabled || file.files.length) return;
    transferredFile = event.detail;
    file.required = false;
    source.textContent = transferredFile.name;
    form.elements.instruction.focus();
  });
  window.addEventListener('pagehide', event => {
    if (!event.persisted) clearResult();
  });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (button.disabled) return;
    const selected = file.files[0] || transferredFile;
    if (!selected) return;
    clearResult();
    button.disabled = true;
    const body = new FormData(form);
    body.set('file', selected);
    if (!body.get('language')) body.delete('language');
    if (!body.get('attachment')?.size) body.delete('attachment');
    const fields = [...form.elements].filter(field => field !== button && !field.disabled);
    fields.forEach(field => { field.disabled = true; });
    status.textContent = 'Applying your instruction…';
    try {
      const auth = await fetch('/api/v1/auth/me', {cache: 'no-store', signal: AbortSignal.timeout(15000)});
      const session = await auth.json();
      if (session.auth_enabled && !session.authenticated) {
        status.textContent = 'Your session expired. Sign in again and retry.';
        return;
      }
      const headers = {'X-Requested-With': 'fetch'};
      if (session.csrf_token) headers['X-CSRF-Token'] = session.csrf_token;
      const response = await fetch(form.action, {method: 'POST', body, headers, signal: AbortSignal.timeout(90000)});
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        throw new Error(typeof data?.detail === 'string' ? data.detail : 'The deck could not be updated. Try again.');
      }
      const parts = await response.formData();
      const report = JSON.parse(parts.get('comparison'));
      const deck = parts.get('powerpoint');
      if (!(deck instanceof Blob) || !deck.size || !Array.isArray(report.items)) {
        throw new Error('The server did not send a PowerPoint result.');
      }
      for (const item of report.items) {
        const row = document.createElement('li');
        const title = document.createElement('strong');
        const columns = document.createElement('div');
        title.textContent = 'Slide ' + item.slide;
        columns.className = 'deck-comparison';
        for (const [label, value] of [['Before', item.before], ['After', item.after]]) {
          const block = document.createElement('div');
          const heading = document.createElement('small');
          const text = document.createElement('p');
          heading.textContent = label;
          text.textContent = value || '—';
          block.append(heading, text);
          columns.append(block);
        }
        row.append(title, columns);
        changes.append(row);
      }
      downloadUrl = URL.createObjectURL(deck);
      download.href = downloadUrl;
      download.download = selected.name.replace(/\.pptx$/i, '') + '-updated.pptx';
      result.hidden = false;
      status.textContent = report.total > report.items.length ?
        'Showing ' + report.items.length + ' of ' + report.total + ' changes.' : 'Your updated PowerPoint is ready.';
    } catch (error) {
      status.textContent = error.name === 'TimeoutError' ? 'This took too long. Try again.' : error.message;
    } finally {
      fields.forEach(field => { field.disabled = false; });
      button.disabled = false;
    }
  });
})();
