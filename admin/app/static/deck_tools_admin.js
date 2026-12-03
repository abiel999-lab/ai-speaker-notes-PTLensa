(() => {
  const panel = document.querySelector('[data-deck-monitor]');
  if (!panel) return;

  const kind = panel.dataset.deckMonitor;
  const rows = panel.querySelector('[data-deck-rows]');
  const filter = panel.querySelector('#deck-status');
  const refresh = panel.querySelector('[data-deck-refresh]');
  const state = panel.querySelector('[data-deck-state]');
  const error = panel.querySelector('[data-deck-error]');
  const retention = panel.querySelector('[data-deck-retention]');
  const locale = window.ADMIN_LOCALE_TAG || 'en-US';
  const translate = window.adminT || (text => text);
  const numbers = new Intl.NumberFormat(locale);
  const dates = new Intl.DateTimeFormat(locale, {dateStyle: 'medium', timeStyle: 'short'});
  const clock = new Intl.DateTimeFormat(locale, {timeStyle: 'short'});
  const labels = {
    processing: 'Processing', completed: 'Completed', failed: 'Failed',
    inspection: 'Inspection report', improve: 'Improve slides', format: 'Format text', repair: 'Recover PowerPoint',
    'gpt-6-luna': 'GPT-6 Luna', 'gpt-6.1-terra': 'GPT-6.1 Terra'
  };
  const stages = {
    setup: 'Setup', read_slides: 'Read slides', prepare_questions: 'Generate questions',
    repair: 'Recover PowerPoint', edit_slides: 'Edit slides', read_references: 'Read references',
    render_preview: 'Render preview',
  };
  const reasons = {
    AI_REQUEST_FAILED: 'The AI request could not finish.',
    AI_REQUEST: 'The AI request could not finish.',
    AI_UNAVAILABLE: 'The AI service was unavailable.',
    NO_SELECTABLE_TEXT: 'The presentation had no selectable slide text or notes.',
    UNREADABLE_POWERPOINT: 'The PowerPoint could not be opened.',
    RECOVERY_FAILED: 'The PowerPoint could not be recovered.',
    INVALID_PPTX: 'The file was not a valid PPTX package.',
    ARCHIVE_UNRECOVERABLE: 'Readable parts of the damaged archive did not form a presentation.',
    SLIDE_RANGE_INVALID: 'The selected range was outside the presentation.',
    NO_SAFE_CHANGES: 'No safe slide changes matched the request.',
    NO_MATCHING_EDITS: 'No slide text matched the requested edit.',
    NO_NEW_SLIDES: 'The update produced no new slides.',
    EDIT_TIMEOUT: 'Slide editing timed out.',
    INTERNAL_ERROR: 'The job stopped because of an internal error.',
    PDF_PASSWORD_REQUIRED: 'The reference PDF requires a password.',
    INVALID_PDF: 'The reference PDF could not be opened.',
    INVALID_DOCX: 'The reference DOCX could not be opened.',
    REFERENCE_NO_SELECTABLE_TEXT: 'The reference had no selectable text.',
    REFERENCE_SIZE_LIMIT: 'The reference exceeded the size limit.',
    REFERENCE_READ: 'The reference could not be read.',
    SLIDE_EDIT: 'The slide operation could not finish.',
    HTTP_ERROR: 'The job request failed.',
    JOB_INTERRUPTED: 'The job stopped reporting progress before it finished.',
    JOB_FAILED: 'The job failed. No detailed diagnostic was recorded.',
  };
  let pending;
  let shown;

  function appendFailure(cell, job, open) {
    if (!job.failure) {
      cell.textContent = '—';
      return;
    }
    const details = document.createElement('details');
    details.className = 'deck-monitor-log';
    details.dataset.jobId = job.id;
    details.open = open;
    const summary = document.createElement('summary');
    summary.textContent = translate('View failure log');
    const code = document.createElement('code');
    code.textContent = job.failure.code;
    const message = document.createElement('p');
    message.textContent = translate(reasons[job.failure.code] || reasons.JOB_FAILED);
    details.append(summary, code, message);
    const context = [
      job.failure.stage ? translate(stages[job.failure.stage]) : null,
      job.failure.http_status ? 'HTTP ' + job.failure.http_status : null,
    ].filter(Boolean);
    if (context.length) {
      const metadata = document.createElement('p');
      metadata.textContent = context.join(' · ');
      details.append(metadata);
    }
    cell.append(details);
  }

  function renderRows(jobs, emptyMessage) {
    const next = JSON.stringify([jobs, emptyMessage]);
    if (next === shown) return;
    shown = next;
    const opened = new Set([...rows.querySelectorAll('details[open]')].map(item => item.dataset.jobId));
    if (!jobs.length) {
      const cell = document.createElement('td');
      cell.className = 'empty-cell';
      cell.colSpan = kind === 'fix' ? 8 : 7;
      cell.textContent = translate(emptyMessage);
      const row = document.createElement('tr');
      row.append(cell);
      rows.replaceChildren(row);
      return;
    }
    rows.replaceChildren(...jobs.map(job => {
      const row = document.createElement('tr');
      const source = row.insertCell();
      source.className = 'deck-monitor-source';
      source.textContent = job.filename || '—';
      const id = document.createElement('span');
      id.className = 'deck-monitor-job-id';
      id.textContent = job.id;
      source.append(id);
      const values = [
        job.account || [translate('Account unavailable'), job.account_ref].filter(Boolean).join(' · '),
        translate(job.interrupted ? 'Interrupted' : labels[job.status]),
        labels[job.model] || job.model || '—',
      ];
      if (kind === 'fix') values.push(translate(labels[job.mode] || '—'));
      values.push(job.progress === null ? '—' : numbers.format(job.progress) + '%', dates.format(job.updated * 1000));
      for (const value of values) {
        const cell = row.insertCell();
        cell.textContent = value;
      }
      appendFailure(row.insertCell(), job, opened.has(job.id));
      return row;
    }));
  }

  async function load() {
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    refresh.disabled = true;
    const timer = setTimeout(() => controller.abort(), 12000);
    try {
      const query = filter.value ? '?' + new URLSearchParams({status: filter.value}) : '';
      const response = await fetch('/api/v1/admin/deck-tools/' + kind + query, {
        headers: {Accept: 'application/json'}, cache: 'no-store', signal: controller.signal
      });
      if (!response.ok) throw new Error('Activity unavailable');
      const data = await response.json();
      if (pending !== controller) return;

      const counts = {...data.counts, total: data.total, accounts: data.accounts};
      for (const element of panel.querySelectorAll('[data-deck-count]')) {
        element.textContent = numbers.format(counts[element.dataset.deckCount]);
      }
      renderRows(data.jobs, 'No matching jobs.');
      retention.textContent = translate('Retention window').concat(' · ', numbers.format(data.retention_days), ' ', translate('days'));
      state.textContent = translate('Last refreshed').concat(' · ', clock.format(new Date()));
      error.classList.add('hidden');
    } catch {
      if (pending !== controller) return;
      error.classList.remove('hidden');
      state.textContent = translate('Refresh failed');
      renderRows([], 'Job activity is temporarily unavailable.');
      for (const element of panel.querySelectorAll('[data-deck-count]')) element.textContent = '—';
    } finally {
      clearTimeout(timer);
      if (pending === controller) {
        pending = null;
        refresh.disabled = false;
      }
    }
  }

  refresh.addEventListener('click', load);
  filter.addEventListener('change', load);
  load();
  setInterval(() => {
    if (!document.hidden && !pending) load();
  }, 30000);
})();
