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
  let pending;

  function renderRows(jobs, emptyMessage) {
    if (!jobs.length) {
      const cell = document.createElement('td');
      cell.className = 'empty-cell';
      cell.colSpan = kind === 'fix' ? 6 : 5;
      cell.textContent = translate(emptyMessage);
      const row = document.createElement('tr');
      row.append(cell);
      rows.replaceChildren(row);
      return;
    }
    rows.replaceChildren(...jobs.map(job => {
      const row = document.createElement('tr');
      const values = [
        job.id,
        translate(job.interrupted ? 'Interrupted' : labels[job.status]),
        labels[job.model] || job.model || '—',
      ];
      if (kind === 'fix') values.push(translate(labels[job.mode] || '—'));
      values.push(job.progress === null ? '—' : numbers.format(job.progress) + '%', dates.format(job.updated * 1000));
      for (const value of values) {
        const cell = row.insertCell();
        cell.textContent = value;
      }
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
