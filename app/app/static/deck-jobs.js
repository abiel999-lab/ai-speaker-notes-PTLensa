(() => {
  const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const path = (kind, id) => '/api/v1/deck-tools/' + kind + '/jobs/' + id;
  const key = kind => 'np.deckJob.' + kind;
  const acceptedKey = kind => key(kind) + '.accepted';
  function get(kind) {
    try {
      const id = sessionStorage.getItem(key(kind));
      return uuid.test(id || '') ? id : null;
    } catch { return null; }
  }
  function remember(kind, id) {
    try { sessionStorage.setItem(key(kind), id); } catch { /* Storage can be blocked. */ }
  }
  function markAccepted(kind, id) {
    try { sessionStorage.setItem(acceptedKey(kind), id); } catch { /* Optional storage. */ }
  }
  function wasAccepted(kind, id) {
    try { return sessionStorage.getItem(acceptedKey(kind)) === id; } catch { return false; }
  }
  function forget(kind, id) {
    try { if (get(kind) === id) sessionStorage.removeItem(key(kind)); } catch { /* Optional storage. */ }
  }
  async function readError(response, fallback) {
    const data = await response.json().catch(() => null);
    return typeof data?.detail === 'string' ? data.detail : fallback;
  }
  async function poll(kind, id, onStatus, {missingLimit = 24} = {}) {
    let missing = 0;
    for (;;) {
      let response;
      try {
        response = await fetch(path(kind, id), {cache:'no-store', signal:AbortSignal.timeout(12000)});
      } catch {
        onStatus('Connection interrupted. Reconnecting to your job…');
        await wait(3000);
        continue;
      }
      if (response.status === 401) throw new Error('Sign in and refresh to continue checking your job.');
      if (response.status === 404 && (wasAccepted(kind, id) || ++missing >= missingLimit)) {
        forget(kind, id);
        throw new Error('This job was not received or has expired. Choose your file to start a new job.');
      }
      if (response.ok) {
        const job = await response.json().catch(() => null);
        if (!job || job.id !== id) {
          onStatus('Reconnecting to your job…');
          await wait(3000);
          continue;
        }
        markAccepted(kind, id);
        missing = 0;
        if (job.status === 'completed') return job;
        if (job.status === 'failed') throw new Error(job.error || 'The job could not finish.');
        onStatus('Processing. You can refresh and continue from this job.');
      } else if (response.status === 404) {
        onStatus('Waiting for the server to confirm the submission…');
      } else if (response.status === 429 || response.status >= 500) {
        onStatus('Reconnecting to your job…');
      } else {
        throw new Error(await readError(response, 'Could not read the job status.'));
      }
      await wait(1250);
    }
  }
  async function start(kind, body, headers, onStatus) {
    const id = crypto.randomUUID();
    remember(kind, id);
    onStatus('Sending your request…');
    let response;
    try {
      response = await fetch(path(kind, id), {
        method:'POST', body, headers, signal:AbortSignal.timeout(120000),
      });
    } catch { /* The server can accept a submission even if its response never arrives. */ }
    if (response && !response.ok && response.status !== 409 && response.status < 500) {
      forget(kind, id);
      throw new Error(await readError(response, 'The job could not start.'));
    }
    if (response?.ok) markAccepted(kind, id);
    return poll(kind, id, onStatus);
  }
  window.NotePresoDeckJobs = {get, start, poll, path};
})();
