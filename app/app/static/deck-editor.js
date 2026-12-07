(() => {
  const processing = window.NotePresoProcessing;
  const account = document.querySelector('[data-deck-account]');
  if (account) {
    const balance = account.querySelector('[data-deck-balance]');
    const detail = account.querySelector('[data-deck-credit-detail]');
    const refresh = account.querySelector('[data-deck-refresh]');
    const numbers = new Intl.NumberFormat();
    async function loadCredits() {
      refresh.disabled = true;
      try {
        const response = await processing.read('/api/v1/account/plan', {cache:'no-store'});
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
    const buttons = [...form.elements].filter(control => control.type === 'submit');
    const button = buttons[0];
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
    let references = [];
    let selected = null;
    const isFix = kind === 'fix';
    const mode = form.elements.fix_mode;
    const progress = workspace.querySelector('.deck-fix-progress');
    const uploads = workspace.querySelector('[data-update-upload]');
    const warnings = workspace.querySelector('[data-deck-warnings]');
    const viewer = workspace.querySelector('[data-fix-viewer]');
    const slideSelect = workspace.querySelector('[data-fix-slide]');
    const before = workspace.querySelector('[data-fix-before]');
    const after = workspace.querySelector('[data-fix-after]');
    const missingBefore = workspace.querySelector('[data-fix-no-before]');
    const historyList = workspace.querySelector('[data-fix-history-list]');
    const historyStatus = workspace.querySelector('[data-fix-history-status]');
    const historyMore = workspace.querySelector('[data-fix-history-more]');
    const fixModes = {improve: 'Improve slides', format: 'Apply formatting', repair: 'Recover PowerPoint',
      inspection: 'Inspection report only'};
    let historyVersion = 0;
    let historyOffset = 0;
    let previewJob = null;

    const quotePanel = workspace.querySelector('[data-deck-credits]');
    const quoteMessage = workspace.querySelector('[data-deck-quote]');
    const checkCredits = workspace.querySelector('[data-deck-check]');
    const topup = workspace.querySelector('[data-deck-topup]');
    const range = workspace.querySelector('[data-fix-slides] input');
    const model = form.elements.model;
    const maxSlides = form.elements.max_new_slides;
    let working = false;
    let checking = false;
    let fileQuote = null;
    let quote = null;
    let quoteError = '';
    let revision = 0;
    const usesCredits = () => !isFix || mode.value === 'improve';

    function selectedCount(total) {
      if (!range.value.trim()) return total;
      const selectedSlides = new Set();
      for (const part of range.value.split(',')) {
        const match = part.match(/^\s*(\d{1,3})(?:\s*-\s*(\d{1,3}))?\s*$/);
        const first = Number(match?.[1]);
        const end = Number(match?.[2] || first);
        if (!match || first < 1 || end < first || end > Math.min(250,total)) {
          throw Error('Enter slide numbers or ranges within your PowerPoint, for example 1, 3-5.');
        }
        for (let number=first;number<=end;number++) selectedSlides.add(number);
      }
      return selectedSlides.size;
    }

    function renderQuote() {
      let result;
      let message = quoteError || (selected ? 'Check your file and credits to continue.' : 'Choose a PowerPoint first.');
      if (checking) message = 'Checking the slide count and your AI Credit balance…';
      if (!checking && quote && usesCredits()) {
        try {
          const slides = isFix ? selectedCount(quote.slides) : quote.slides;
          const required = isFix ? slides * quote.rates[model.value] : quote.required_credits;
          result = processing.creditStatus(required,quote.available_credits);
          message = (isFix?'':'Up to ')+slides+' slides · '+required+' AI Credits · '+quote.available_credits+' available';
          if (result.message) message += '. '+result.message;
        } catch (error) {message=error.message;}
      }
      quotePanel.hidden = !usesCredits();
      quoteMessage.textContent = message;
      quoteMessage.setAttribute('role',result?.blocked||quoteError?'alert':'status');
      checkCredits.textContent = quote ? 'Refresh balance' : 'Check file and credits';
      checkCredits.disabled = working || checking || !selected;
      topup.hidden = !result?.blocked;
      const blocked = usesCredits() && (!selected || checking || !result || result.blocked);
      buttons.forEach(control=>{control.disabled=working||blocked;});
      return !blocked;
    }

    async function refreshQuote() {
      if (!selected || !usesCredits()) return renderQuote();
      if (working || checking) return false;
      const current = ++revision;
      const input = selected;
      const choice = model.value;
      const limit = maxSlides?.value;
      if (!isFix && !maxSlides.validity.valid) {
        quote = null;
        quoteError = 'Choose a maximum between 1 and 249 new slides.';
        return renderQuote();
      }
      checking = true;
      quoteError = '';
      renderQuote();
      try {
        let next;
        if (isFix) {
          if (!fileQuote) {
            const response = await processing.read('/api/v1/auth/me',{cache:'no-store'});
            const identity = response.ok && await response.json();
            if (!identity || (identity.auth_enabled&&!identity.authenticated)) {
              login.hidden=false;
              throw Error('Sign in to check your file and AI Credits.');
            }
            const body=new FormData();
            body.append('file',input);
            const upload=await window.NotePresoUpload.request('/api/v1/deck-tools/fix/preflight',{
              body, headers:{'X-CSRF-Token':identity.csrf_token||'','X-Requested-With':'fetch'}, timeout:180000,
            },progress=>{if(revision===current)quoteMessage.textContent=window.NotePresoUpload.describe(progress);});
            const data=await upload.json().catch(()=>null);
            if (!upload.ok || !data?.rates) throw Error(processing.detail(data,'Could not check this PowerPoint.'));
            if (revision!==current) return false;
            fileQuote=data;
            next=data;
          } else {
            const response=await processing.read('/api/v1/account/plan',{cache:'no-store'});
            const account=response.ok && await response.json();
            if (typeof account?.credits?.total !== 'number') throw Error('Your balance could not be confirmed.');
            next={...fileQuote,available_credits:account.credits.total};
          }
        } else {
          const params=new URLSearchParams({model:choice,max_new_slides:limit});
          const response=await processing.read('/api/v1/deck-tools/update/credits?'+params,{cache:'no-store'});
          const data=await response.json().catch(()=>null);
          if (!response.ok || typeof data?.required_credits !== 'number') throw Error(processing.detail(data,'Your balance could not be confirmed.'));
          next=data;
        }
        if (current===revision) quote=next;
      } catch (error) {
        if (current===revision) {
          quote=null;
          quoteError=processing.errorMessage(error,'Connection interrupted while checking credits. Try the check again.');
        }
      } finally {
        if (current===revision) checking=false;
      }
      return renderQuote();
    }

    function invalidateQuote({resetFile=false}={}) {
      revision++;
      checking=false;
      quote=null;
      quoteError='';
      if (resetFile) fileQuote=null;
      renderQuote();
    }

    checkCredits.addEventListener('click',()=>void refreshQuote());
    window.addEventListener('online',()=>{if(selected&&!working&&usesCredits())void refreshQuote();});
    if (isFix) {
      range.addEventListener('input',renderQuote);
      model.addEventListener('change',renderQuote);
    } else {
      const changeQuote = () => {invalidateQuote(); void refreshQuote();};
      model.addEventListener('change',changeQuote);
      maxSlides.addEventListener('input',invalidateQuote);
      maxSlides.addEventListener('change',changeQuote);
    }

    function validFile(next) {
      const extension = isFix && mode.value === 'repair' ? /\.pptx?$/i : /\.pptx$/i;
      return extension.test(next.name) && next.size && next.size <= Number(file.dataset.maxMb) * 1024 ** 2;
    }

    function syncFixMode() {
      const improve = mode.value === 'improve';
      const format = mode.value === 'format';
      const repair = mode.value === 'repair';
      for (const [key, visible] of [['model', improve], ['slides', improve], ['format', format],
        ['instruction', improve], ['examples', improve]]) {
        const group = workspace.querySelector('[data-fix-' + key + ']');
        group.hidden = !visible;
        group.querySelectorAll('input, textarea, select, button').forEach(control => { control.disabled = !visible; });
        if (key === 'format') group.disabled = !visible;
      }
      file.accept = repair ? '.ppt,.pptx' : '.pptx';
      workspace.querySelector('[data-deck-file-types]').textContent =
        (repair ? 'PPT or PPTX' : 'PPTX') + ' · up to ' + file.dataset.maxMb + ' MB';
      workspace.querySelector('[data-fix-cost]').textContent = improve
        ? 'Uses AI Credits for each selected slide. Your original stays in place.'
        : repair ? 'No AI Credits used. Recovery depends on which parts of the file are readable.'
          : 'No AI Credits used. Your original stays in place.';
      button.textContent = fixModes[mode.value];
      if (selected && !validFile(selected)) setFile(null);
      else renderQuote();
    }

    function showSlide() {
      const frame = previewJob.preview.find(item => String(item.slide) === slideSelect.value);
      const base = jobs.path(kind, previewJob.id) + '/preview/';
      before.hidden = !frame.before;
      missingBefore.hidden = frame.before;
      if (frame.before) before.src = base + 'before/' + frame.slide;
      else before.removeAttribute('src');
      after.src = base + 'after/' + frame.slide;
    }

    async function loadFixHistory(append = false) {
      const version = ++historyVersion;
      const offset = append ? historyOffset : 0;
      historyMore.disabled = true;
      if (!historyList.childElementCount) historyStatus.textContent = 'Loading jobs…';
      try {
        const response = await fetch('/api/v1/deck-tools/fix/jobs?offset=' + offset,
          {cache:'no-store', signal:AbortSignal.timeout(12000)});
        if (!response.ok) throw Error();
        const page = await response.json();
        if (version !== historyVersion) return;
        if (!append) historyList.replaceChildren();
        for (const job of page.jobs) {
          const row = document.createElement('article');
          row.className = 'deck-fix-job';
          const details = document.createElement('div');
          const title = document.createElement('strong');
          title.textContent = job.filename;
          const meta = document.createElement('small');
          const state = {processing:'Processing', completed:job.mode === 'inspection' ? 'Report ready' : 'Completed', failed:'Failed'}[job.status];
          meta.textContent = [state, fixModes[job.mode], new Date(job.updated * 1000).toLocaleString(),
            job.artifacts_expired ? 'Download expired' : null].filter(Boolean).join(' · ');
          details.append(title, meta);
          const actions = document.createElement('div');
          const open = document.createElement('button');
          open.type = 'button';
          open.className = 'deck-secondary';
          open.textContent = {processing:'Track job', completed:'Open result', failed:'View error'}[job.status];
          open.addEventListener('click', () => {
            if (!button.disabled) void work(onStatus => jobs.poll(kind, job.id, onStatus, {missingLimit:1}));
          });
          actions.append(open);
          if (job.status === 'completed' && !job.artifacts_expired) {
            const link = document.createElement('a');
            link.className = 'deck-secondary';
            link.href = jobs.path(kind, job.id) + '/download';
            link.textContent = job.mode === 'inspection' ? 'Download inspection PPTX' : 'Download PPTX';
            actions.append(link);
          }
          row.append(details, actions);
          historyList.append(row);
        }
        historyOffset = offset + page.jobs.length;
        historyMore.hidden = !page.has_more;
        historyStatus.textContent = historyOffset ? '' : 'No Fixer jobs yet.';
      } catch {
        if (version === historyVersion) historyStatus.textContent = 'Could not load Fixer jobs. Refresh to try again.';
      } finally {
        if (version === historyVersion) historyMore.disabled = false;
      }
    }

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
      saveDraft('fields', {instruction:form.elements.instruction.value, language:form.elements.language.value,
        model:form.elements.model.value, generateImages:form.elements.generate_images.checked});
    }

    function setReference(next, restored = false) {
      references = Array.isArray(next) ? next : next ? [next] : [];
      referenceLabel.hidden = !references.length;
      referenceLabel.textContent = references.map(file => file.name).join(', ');
      removeReference.hidden = !references.length;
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
      warnings.hidden = true;
      if (viewer) {
        viewer.hidden = true;
        before.removeAttribute('src');
        after.removeAttribute('src');
        previewJob = null;
      }
    }

    function setFile(next, persist = true) {
      clearResult();
      selected = next || null;
      if (selected && !validFile(selected)) {
        selected = null;
        file.value = '';
        show('Choose a supported PowerPoint within the upload limit.', 'error');
      } else {
        show('');
      }
      drop.toggleAttribute('data-selected', Boolean(selected));
      source.textContent = selected?.name || 'Choose or drop a PowerPoint';
      browse.textContent = selected ? 'Replace' : 'Browse';
      invalidateQuote({resetFile:true});
      if (selected && !isFix) void refreshQuote();
      if (persist) saveDraft('powerpoint', selected);
    }

    file.addEventListener('change', () => setFile(file.files[0]));
    document.addEventListener('notepreso:deck', event => {
      if (loadingDraft) pendingHandoff = event.detail;
      else if (!working && !selected) setFile(event.detail);
    });
    drop.addEventListener('dragover', event => {
      event.preventDefault();
      if (!working) drop.setAttribute('data-drag', '');
    });
    drop.addEventListener('dragleave', () => drop.removeAttribute('data-drag'));
    drop.addEventListener('drop', event => {
      event.preventDefault();
      drop.removeAttribute('data-drag');
      if (!working && event.dataTransfer.files.length) {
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
      download.textContent = job.mode === 'inspection' ? 'Download inspection PPTX' : 'Download PPTX';
      empty.hidden = true;
      download.hidden = Boolean(job.artifacts_expired);
      result.hidden = false;
      if (viewer) {
        if (job.mode === 'repair') summary.textContent = 'Recovered as a new PPTX. Review the slides before sharing.';
        if (job.mode === 'inspection') summary.textContent = 'Inspection report only. No original slides were recovered.';
        if (job.artifacts_expired) summary.textContent += ' The downloadable file and previews have expired.';
        else if (job.preview?.length) {
          previewJob = job;
          slideSelect.replaceChildren(...job.preview.map(item => new Option('Slide ' + item.slide, item.slide)));
          workspace.querySelector('[data-fix-preview-caption]').textContent = job.preview.length < job.preview_total
            ? `Showing previews for ${job.preview.length} of ${job.preview_total} slides. The download includes the complete presentation.`
            : 'Static previews. Open the downloaded PPTX to play animations.';
          showSlide();
          viewer.hidden = false;
        } else if (job.mode || job.model) {
          summary.textContent += ' Slide previews are unavailable for this file.';
        }
      }
      warnings.textContent = (job.warnings || []).join(' ');
      warnings.hidden = !warnings.textContent;
      show(job.artifacts_expired ? 'Saved change summary opened.' : job.mode === 'inspection' ? 'Inspection report ready.' :
        (job.filename || 'Your PowerPoint') + ' is ready to review.', 'success');
      workspace.querySelector('#comparison-title').focus();
    }

    async function work(run) {
      clearResult();
      login.hidden = true;
      const controls = [...form.elements].filter(control => !control.disabled);
      working=true;
      controls.forEach(control => { control.disabled = true; });
      renderQuote();
      if (progress) {
        progress.removeAttribute('value');
        progress.hidden = false;
      } else form.setAttribute('aria-busy', 'true');
      try {
        ready(await run((message, percent) => {
          show(message, 'working');
          if (!progress) return;
          if (Number.isFinite(percent)) progress.value = percent;
          else progress.removeAttribute('value');
        }));
      } catch (error) {
        show(processing.errorMessage(error), 'error');
      } finally {
        working=false;
        controls.forEach(control => { control.disabled = false; });
        form.removeAttribute('aria-busy');
        if (selected && usesCredits()) void refreshQuote();
        else renderQuote();
        if (progress) {
          progress.hidden = true;
          if (isFix) void loadFixHistory();
        }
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
      if (scope) body.set('draft', workspace.dataset.draft);
      body.set('file', selected);
      if (scope) {
        body.delete('attachment');
        references.forEach(reference => body.append('attachment', reference));
      }
      for (const field of ['language', 'font', 'size', 'alignment']) {
        if (!body.get(field)) body.delete(field);
      }
      if (isFix && mode.value === 'format' && !body.has('font') && !body.has('size')) {
        show('Choose a font or text size to apply.', 'error');
        return;
      }
      const attachments = body.getAll('attachment').filter(file => file.size);
      body.delete('attachment');
      attachments.forEach(file => body.append('attachment', file));
      if (attachments.length > 5 || attachments.reduce((total, file) => total + file.size, 0) > 50 * 1024 ** 2) {
        show('Choose up to five reference files totaling at most 50 MB.', 'error');
        return;
      }
      if (usesCredits()) {
        const expected = revision + 1;
        if (!await refreshQuote() || revision !== expected ||
            body.get('file') !== selected || body.get('model') !== model.value ||
            (isFix ? body.get('slides') !== range.value : body.get('max_new_slides') !== maxSlides.value)) return;
      }
      await work(async onStatus => {
        onStatus('Checking your session…');
        const response = await processing.read('/api/v1/auth/me', {cache:'no-store'});
        if (!response.ok) throw new Error('Your session could not be checked. Try again.');
        const account = await response.json();
        if (account.auth_enabled && !account.authenticated) {
          login.hidden = false;
          throw new Error('Sign in, return to this workspace, then try again. Your file is still selected.');
        }
        const headers = {'X-Requested-With':'fetch'};
        if (account.csrf_token) headers['X-CSRF-Token'] = account.csrf_token;
        const options = {
          uploadProgress: update => onStatus(window.NotePresoUpload.describe(update, 'Upload complete. Starting your job…'), update.percent),
          onAccepted: isFix ? () => void loadFixHistory() : undefined,
        };
        let packet = body;
        if (uploads) {
          const multipart = window.NotePresoUpload.multipart(body);
          packet = multipart.body;
          headers['Content-Type'] = multipart.contentType;
          uploads.replaceChildren();
          const bars = multipart.files.map(file => {
            const row = document.createElement('li');
            const label = document.createElement('span');
            label.textContent = file.name;
            const bar = document.createElement('progress');
            bar.max = file.size;
            bar.value = 0;
            bar.setAttribute('aria-label', 'Upload ' + file.name);
            const percent = document.createElement('small');
            percent.textContent = '0%';
            row.append(label, bar, percent);
            uploads.append(row);
            return {file, bar, percent};
          });
          uploads.hidden = false;
          const url = new URL(location.href);
          url.searchParams.delete('update_job');
          history.replaceState(history.state, '', url);
          options.uploadProgress = state => {
            for (const {file, bar, percent} of bars) {
              const loaded = state.phase === 'upload' ? Math.min(file.size, Math.max(0, (state.loaded || 0) - file.start)) : file.size;
              bar.value = loaded;
              percent.textContent = Math.floor(100 * loaded / file.size) + '%';
            }
            onStatus(window.NotePresoUpload.describe(state, 'Uploads complete. Starting your PowerPoint update…'), state.percent);
          };
        }
        return jobs.start(kind, packet, headers, onStatus, scope, options);
      });
    });
    renderQuote();
    function resumeJob() {
      const requested = isFix ? null : new URLSearchParams(location.search).get('update_job');
      const direct = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(requested || '');
      const job = direct ? requested : jobs.get(kind, scope);
      if (job) {
        show('Checking your saved job…', 'working');
        void work(onStatus => jobs.poll(kind, job, onStatus, {scope, missingLimit:direct ? 1 : undefined}));
      }
    }

    slideSelect?.addEventListener('change', showSlide);
    if (isFix) {
      mode.addEventListener('change', syncFixMode);
      historyMore.addEventListener('click', () => void loadFixHistory(true));
      syncFixMode();
      void loadFixHistory();
    }

    if (scope) {
      form.elements.instruction.addEventListener('input', saveFields);
      form.elements.language.addEventListener('change', saveFields);
      form.elements.model.addEventListener('change', saveFields);
      form.elements.generate_images.addEventListener('change', saveFields);
      form.elements.attachment.addEventListener('change', () => {
        setReference([...form.elements.attachment.files]);
        if (references.length <= 5 && references.reduce((total, file) => total + file.size, 0) <= 50 * 1024 ** 2) {
          saveDraft('reference', references);
        }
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
            if (fields.model && [...form.elements.model.options].some(option => option.value === fields.model)) {
              form.elements.model.value = fields.model;
            }
            if (typeof fields.generateImages === 'boolean') form.elements.generate_images.checked = fields.generateImages;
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
