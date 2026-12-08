(() => {
  const transient = new Set([408, 425, 429, 500, 502, 503, 504]);
  const connectionMessage = 'The connection was interrupted. Try again when it is back.';
  const pricing = '/pricing#topups';

  function errorMessage(error, fallback = connectionMessage) {
    return error?.name === 'TypeError' || error?.name === 'TimeoutError'
      ? fallback : error?.message || fallback;
  }

  function detail(data, fallback) {
    return typeof data?.detail === 'string' ? data.detail : data?.detail?.message || fallback;
  }

  async function read(url, options = {}, {repeatable = false, timeout = 10000} = {}) {
    const retry = /^(GET|HEAD)$/i.test(options.method || 'GET') || repeatable;
    for (let attempt = 0; ; attempt++) {
      const limit = AbortSignal.timeout(timeout);
      const signal = options.signal ? AbortSignal.any([options.signal, limit]) : limit;
      try {
        const response = await fetch(url, {...options, signal});
        if (!retry || attempt === 2 || !transient.has(response.status)) return response;
      } catch (error) {
        if (!retry || attempt === 2 || options.signal?.aborted) throw error;
      }
      await new Promise(resolve => setTimeout(resolve, 350 * 2 ** attempt));
    }
  }

  function creditStatus(required, available) {
    const remaining = available - required;
    if (remaining < 0) {
      return {blocked:true, message:`This needs ${required} AI Credits. You have ${available}. Add ${-remaining} more to continue.`};
    }
    return {blocked:false, message:''};
  }

  function chatCreditWarning(plan) {
    if (plan.plan === 'pro' && plan.credits?.total === 0) {
      return 'Your AI Credits have run out. Add AI Credits to continue.';
    }
    if (plan.remaining?.chat_messages === 0) {
      return 'Your monthly AI chat allowance has been used. Wait for the next period or view your plan.';
    }
    return '';
  }

  window.NotePresoProcessing = {read, detail, errorMessage, creditStatus, chatCreditWarning, pricing, transient};
})();

(() => {
  const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const path = (kind, id) => '/api/v1/deck-tools/' + kind + '/jobs/' + id;
  const key = kind => 'np.deckJob.' + kind;
  const acceptedKey = kind => key(kind) + '.accepted';
  const slot = (kind, scope) => scope ? kind + '.' + scope : kind;
  const storage = scope => scope ? localStorage : sessionStorage;
  function get(kind, scope) {
    try {
      const id = storage(scope).getItem(key(slot(kind, scope)));
      return uuid.test(id || '') ? id : null;
    } catch { return null; }
  }
  function remember(kind, id, scope) {
    try { storage(scope).setItem(key(slot(kind, scope)), id); } catch { /* Storage can be blocked. */ }
  }
  function markAccepted(kind, id, scope) {
    try { storage(scope).setItem(acceptedKey(slot(kind, scope)), id); } catch { /* Optional storage. */ }
  }
  function wasAccepted(kind, id, scope) {
    try { return storage(scope).getItem(acceptedKey(slot(kind, scope))) === id; } catch { return false; }
  }
  function forget(kind, id, scope) {
    try { if (get(kind, scope) === id) storage(scope).removeItem(key(slot(kind, scope))); } catch { /* Optional storage. */ }
  }
  async function readError(response, fallback) {
    const data = await response.json().catch(() => null);
    return typeof data?.detail === 'string' ? data.detail : data?.detail?.message || fallback;
  }
  async function poll(kind, id, onStatus, {missingLimit = 24, scope} = {}) {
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
      if (response.status === 404 && (wasAccepted(kind, id, scope) || ++missing >= missingLimit)) {
        forget(kind, id, scope);
        throw new Error('This job was not received or has expired. Choose your file to start a new job.');
      }
      if (response.ok) {
        const job = await response.json().catch(() => null);
        if (!job || job.id !== id) {
          onStatus('Reconnecting to your job…');
          await wait(3000);
          continue;
        }
        markAccepted(kind, id, scope);
        missing = 0;
        if (job.status === 'completed') return job;
        if (job.status === 'failed') throw new Error(job.error || 'The job could not finish.');
        onStatus(job.message || 'Processing. You can refresh and continue from this job.', job.progress);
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
  async function start(kind, body, headers, onStatus, scope, {uploadProgress, onAccepted} = {}) {
    const id = crypto.randomUUID();
    remember(kind, id, scope);
    onStatus('Sending your request…');
    let response;
    try {
      const options = {method:'POST', body, headers, signal:AbortSignal.timeout(120000)};
      response = uploadProgress && window.NotePresoUpload
        ? await window.NotePresoUpload.request(path(kind, id), options, uploadProgress)
        : await fetch(path(kind, id), options);
    } catch { /* The server can accept a submission even if its response never arrives. */ }
    if (response && !response.ok && response.status !== 409 && response.status < 500) {
      forget(kind, id, scope);
      throw new Error(await readError(response, 'The job could not start.'));
    }
    if (response?.ok) {
      markAccepted(kind, id, scope);
      onAccepted?.();
    }
    return poll(kind, id, onStatus, {scope});
  }
  window.NotePresoDeckJobs = {get, start, poll, path};
})();
